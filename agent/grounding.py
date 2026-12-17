"""Сверка плана с явными датами, названиями и разрезами из вопроса пользователя."""
import re
from datetime import date

from tools import BackendError
from tools._sales_terms import QUOTED_NAME, metric_choice
from .calendar import DateClarification, resolve_period, window


TOP = "get_top_counterparties"
SALES = "get_sales_turnovers"
RECEIPTS = "get_cash_receipts_by_direction"
SALES_RECEIPTS = {SALES, TOP, RECEIPTS}
TOPIC = {"organization": "организацию", "direction": "направление деятельности", "counterparty": "контрагента"}
LEGAL = re.compile(r"^(?:ооо|ао|пао|ип) ")
UUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.I)
MONTHLY = re.compile(r"\b(?:по\s+(?:каждому\s+)?месяц|помесяч)", re.I)
_DATE = re.compile(
    r"\b(?:20\d\d|\d{1,2}\.\d{1,2}|q[1-4]\b|сегодня|вчера|позавчера|завтра|январ|феврал|март|апрел|"
    r"ма[йяе]\b|июн|июл|август|сентябр|октябр|ноябр|декабр|квартал|месяц|недел|последн|недавн)", re.I)
_LEGACY_INTERVAL = re.compile(r"\bс\s+(\d{4}-\d{2}-\d{2})\s+до\s+(\d{4}-\d{2}-\d{2})\b", re.I)


def normalized(text):
    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def period_context(clauses, today, *, legacy=False):
    """Новое направление сохраняет период, явное исправление даты заменяет предыдущую дату."""
    for clause in reversed(clauses):
        plain = UUID.sub(" ", QUOTED_NAME.sub(" ", clause.text))
        if legacy and _LEGACY_INTERVAL.search(plain) and not _DATE.search(_LEGACY_INTERVAL.sub(" ", plain)):
            # В режиме tools поддержаны полные ISO-интервалы и за пределами 2000–2099.
            if not re.search(r"включительно", plain, re.I):
                try:
                    return [window(date.fromisoformat(left), date.fromisoformat(right))
                            for left, right in _LEGACY_INTERVAL.findall(plain)]
                except ValueError:
                    raise DateClarification("Уточните даты начала и окончания периода.") from None
        if _DATE.search(MONTHLY.sub(" ", plain)):
            periods = resolve_period(plain, today)
            years = set(re.findall(r"\b20\d\d\b", plain))
            parsed = {point[:4] for period in periods for point in period.values()}
            omitted_unit = re.search(r"\b20\d\d\s+и\s+20\d\d\b", plain, re.I)
            if (not years <= parsed or len(re.findall(r"\bq[1-4]\b", plain, re.I)) > len(periods)
                    or (omitted_unit and _DATE.search(re.sub(r"\b20\d\d\b", " ", plain)))):
                raise DateClarification("Уточните оба периода сравнения с указанием года.")
            return periods
    return None


def _word_form(token, word):
    # Допускаем только падежные окончания целого слова. Сокращения остаются буквальными.
    if token == word:
        return True
    if len(word) >= 5:
        for ending, variants in (("ая", ("ой", "ую", "ою")), ("ие", ("ию", "ии", "ия", "ием")),
                                 ("а", ("е", "у", "ой", "и", "ы"))):
            if word.endswith(ending):
                return token in {word[:-len(ending)] + suffix for suffix in variants}
        if word[-1] in "бвгджзклмнпрстфхцчшщ":
            return token in (word + "а", word + "у", word + "ом", word + "е")
    return False


def name_matches(kind, text, row):
    if text.casefold() == row["id"].casefold():
        return True
    query = normalized(text)
    for label in [row["name"], *row.get("synonyms", [])]:
        name = normalized(label)
        if kind != "direction" and not LEGAL.match(query):
            name = LEGAL.sub("", name)
        if query and query == name:
            return True
        if kind == "direction" and name and len(query.split()) == len(name.split()) and all(
                _word_form(token, word) for token, word in zip(query.split(), name.split())):
            return True
    return False


def dimension_candidates(result, kind):
    if result.get("complete") is not True:
        raise DateClarification(f"Поиск по справочнику неполный. Уточните {TOPIC[kind]} или укажите UUID.")
    candidates = result["data"]
    if not isinstance(candidates, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("name"), str) or not isinstance(row.get("id"), str)
        or not isinstance(row.get("synonyms", []), list)
        or not all(isinstance(s, str) for s in row.get("synonyms", [])) for row in candidates
    ):
        raise BackendError("INVALID_API_RESPONSE", "Некорректный ответ справочника.")
    return candidates


async def lookup(kind, span, invoke):
    """Короткий ключ только извлекает кандидатов. В расчёт попадает единственное полное совпадение."""
    async def find(query):
        result = await invoke("resolve_dimension", {"dimension": kind, "query": query})
        return dimension_candidates(result, kind)

    if not normalized(span) or len(span) > 200:
        raise DateClarification(f"Уточните {TOPIC[kind]} или укажите UUID.")
    quoted = QUOTED_NAME.fullmatch(span.strip())
    if quoted and not quoted[1]:
        span = quoted[2].strip()
    rows = await find(span)
    if not rows and not UUID.fullmatch(span):
        words = [word for word in normalized(span).split() if word not in {"организация", "направление"}]
        longest = max(words, key=len, default="")
        if len(longest) >= 4:
            rows = await find(longest[:4])
    matches = [row for row in rows if name_matches(kind, span, row)]
    if len(matches) != 1:
        reason = "найдено несколько вариантов" if len(matches) > 1 else "нет точного совпадения"
        raise DateClarification(f"Уточните {TOPIC[kind]} или укажите UUID. В справочнике {reason}.")
    return matches[0]


_NUMBERS = {
    "один": 1, "одного": 1, "два": 2, "двух": 2, "три": 3, "трех": 3, "тройка": 3, "тройку": 3,
    "четыре": 4, "четырех": 4, "пять": 5, "пяти": 5, "пятерка": 5, "пятерку": 5, "шесть": 6,
    "семь": 7, "восемь": 8, "девять": 9, "десять": 10, "десяти": 10, "десятка": 10, "десятку": 10,
    "пятнадцать": 15, "двадцать": 20,
}
_NUMBER = r"(?:\d+|" + "|".join(_NUMBERS) + r")\b"
_RANK = re.compile(
    rf"\b(?:топ|top|рейтинг\w*|лидер\w*)\b[ ‑–—-]*({_NUMBER})?|\b({_NUMBER})\s+"
    r"(?:крупнейш|лучш|лидер|основн|ведущ|перв|контрагент|клиент|покупател)"
    rf"|\b(?:перв(?:ые|ых)|крупнейш\w*|лучш\w*)\s+({_NUMBER})|\b((?:тройк|пятерк|десятк)[ау])\b")
_GROUPS = {
    "direction_id": re.compile(r"\b(?:по\s+(?:каждому\s+направлению|направлениям)|в разрезе направлений|и направлений)\b"),
    "counterparty_id": re.compile(r"\b(?:по\s+(?:каждому\s+(?:контрагенту|клиенту|покупателю)|контрагентам|клиентам|покупателям)|"
                                   r"(?:в разрезе|и) (?:контрагентов|клиентов|покупателей))\b"),
}


def sales_shape(clauses):
    """Вернуть ожидаемый размер рейтинга и явно названные разрезы в текущей теме."""
    for clause in reversed(clauses):
        text = QUOTED_NAME.sub(" ", clause.text.casefold().replace("ё", "е"))
        groups = {field for field, regex in _GROUPS.items() if regex.search(text)}
        rank = _RANK.search(text)
        if rank:
            size = next((token for token in rank.groups() if token), None)
            if size and size.isdigit() and len(size) > 3:
                raise DateClarification("Сколько контрагентов показать в рейтинге? Укажите число от 1 до 100.")
            limit = int(size) if size and size.isdecimal() else _NUMBERS.get(size, 5)
            if not 1 <= limit <= 100 or re.search(r"\b(?:направлений|товар\w*|поставщик\w*|менеджер\w*)\b", text):
                raise DateClarification("Рейтинг доступен по контрагентам за период. Уточните размер от 1 до 100.")
            return limit, groups
        if groups or metric_choice([text]).requested or re.search(r"общий итог|без разбивки", text):
            return None, groups
    return None, set()


# До проверки имён разделяем явно подписанные отборы и имена без роли («по Альфе»).
_ROLE = re.compile(
    r"\b(?:(?P<direction>направлени[еюяи](?:\s+деятельности)?)|(?P<organization>(?:организаци|компани)[яию])|"
    r"(?P<counterparty>(?:контрагент|клиент)(?:а|у|ом)?|покупател[ьяю]))\b\s*[:=]?\s*(?:с\s+uuid\s+)?", re.I)
_STOP = re.compile(
    r"\s+(?:за|с|от|в|на|для|по\s+(?:направлен|контрагент|организац|месяц|каждому)\w*|направлени[ею]|"
    r"покажи|посчитай|построй|поступ\w*|сегодня|вчера|продаж[иу]|и\s+по)\b|[,.!?;/\n]", re.I)


def slash_direction(text):
    """Распознать сокращённую запись «поступления / направление / период»."""
    parts = [part.strip() for part in text.split("/")]
    if (len(parts) == 3 and metric_choice(parts[:1]).requested == {"cash_receipts_by_direction"}
            and _DATE.search(parts[2]) and parts[1]):
        return parts[1]
    return None


def mentions(clause, receipts):
    """Извлекать имя целиком, не полагаясь на длину фрагмента, выбранного моделью."""
    text = clause.text
    if receipts and (direction := slash_direction(text)):
        return [("direction", direction)]
    plain = list(text)
    found = []
    for name in QUOTED_NAME.finditer(text):
        before = text[:name.start()]
        role = next((m.lastgroup for m in _ROLE.finditer(before) if m.end() == len(before)), None)
        if not role and receipts:
            role = "organization" if name[1] else "direction"
        found.append((role, name[0] if name[1] else name[2]))
        plain[name.start():name.end()] = "#" * len(name[0])
    plain = "".join(plain)
    for role in _ROLE.finditer(plain):
        tail = plain[role.end():]
        if not tail or tail.startswith("#") or re.match(r"(?:за|на|по|в|с|для|целом|всего|и)\b", tail, re.I):
            continue
        name = _STOP.split(tail, 1)[0].strip()
        if name and not _DATE.match(name):
            found.append((role.lastgroup, name))
    if not found:
        bare = re.search(r"(?:\bпо\s+|^(?:а\s+)?теперь\s+)(?!по\b|оборот|сумме\s+(?:продаж|оборот)|продаж|состоянию|каждому|месяц|организаци|направлени|"
                         r"контрагент|клиент|покупател|все[йм]|\d|#)(.+)", plain, re.I)
        if bare or (clause.correction and not metric_choice([plain]).requested):
            tail = bare[1] if bare else plain
            name = _STOP.split(tail, 1)[0].strip()
            if _RANK.search(name.casefold().replace("ё", "е")):
                return found
            if name and not _DATE.match(name) and not re.match(r"(?:за|с|на|в|от)\b", name, re.I):
                found.append(("direction" if receipts else None, name))
    return found


def active_clauses(clauses, operation):
    """Отбор одного показателя не должен перейти в расчёт по другой теме."""
    expected = "cash_receipts_by_direction" if operation == RECEIPTS else "sales_turnovers"
    current = []
    for clause in reversed(clauses):
        choice = metric_choice([clause.text])
        if (choice.requested and expected not in choice.requested) or choice.other_topic:
            break
        current.append(clause)
    return list(reversed(current))


async def check_selections(clauses, arguments, receipts, selected, invoke, resolved):
    """Сверить все ID с полными названиями из последних пользовательских отборов."""
    values = {}
    for kind in TOPIC:
        field = kind + "_id"
        keys = [args.get(field) or args.get("filters", {}).get(field) for args in arguments]
        values[kind] = list(dict.fromkeys(keys))
    if selected and values["organization"] != [selected]:
        raise DateClarification("Уточните выбранную организацию.")
    expected = {}
    relevant = []
    for clause in reversed(clauses):
        relevant.append(clause)
        named = {}
        for role, name in mentions(clause, receipts):
            if role is None:
                # Продажи «Альфа» могут относиться к организации, направлению или контрагенту.
                roles = {kind for (kind, _), row in resolved.items() if name_matches(kind, name, row)}
                if not roles:
                    roles = {kind for kind in ("direction", "counterparty") if any(values[kind])}
                if len(roles) != 1:
                    raise DateClarification("Уточните, что обозначает название. Это организация, контрагент или направление?")
                role = roles.pop()
            named.setdefault(role, []).append(name)
        for kind, names in named.items():
            total = re.search(r"\b(?:по всей организации|по организации в целом|общий итог)\b", clause.text, re.I)
            if total and kind == "direction" and not receipts and re.search(r"сравн|отдельно|разниц", clause.text, re.I):
                # Позиция общего итога важна для знака разницы.
                names.insert(0 if total.start() < clause.text.find(names[0]) else len(names), None)
            expected.setdefault(kind, names)
        if re.search(r"\b(?:по всем|по всей организации|общий итог|без (?:отбора|фильтра))\b", clause.text, re.I):
            break

    for kind, keys in values.items():
        names = expected.get(kind, [])
        if not names:
            if (kind == "organization" and selected) or not any(keys):
                continue
            # Неподписанные названия, например «поступления / Поддержка / январь 2025».
            if keys and all(any(k == kind and row["id"] == key and any(
                    f" {normalized(span)} " in f" {normalized(c.text)} " for c in relevant)
                    for (k, span), row in resolved.items()) for key in keys):
                continue
            raise DateClarification(f"Уточните {TOPIC[kind]} для расчёта.")
        identifiers = []
        for name in names:
            if name is None:
                identifiers.append(None)
                continue
            candidates = {row["id"] for (k, _), row in resolved.items()
                          if kind == k and name_matches(kind, name, row)}
            if kind == "counterparty" and not candidates and not LEGAL.match(normalized(name)):
                candidates = {row["id"] for (k, _), row in resolved.items()
                              if k == kind and normalized(row["name"]) == "контрагент " + normalized(name)}
            if len(candidates) == 1:
                identifiers.append(candidates.pop())
            elif not resolved or kind == "organization" and selected:
                identifiers.append((await lookup(kind, name, invoke))["id"])
            else:
                raise DateClarification(f"Уточните {TOPIC[kind]}. Название не соответствует выбранному отбору.")
        if list(dict.fromkeys(identifiers)) != keys:
            raise DateClarification(f"Уточните {TOPIC[kind]}. План не соответствует отбору в вопросе.")


def named_organization(question):
    """Отделить организацию от явно подписанных контрагентов, даже если модель опустила имя."""
    if re.search(r"\b(?:ооо|ао|пао|ип)\s+\w", QUOTED_NAME.sub(" ", question), re.I):
        raise DateClarification("Уточните роль компании и укажите полное название в кавычках.")
    names = []
    # Без кавычек роль имени определяет предлог. В «по всей компании за ...» имени нет.
    masked = QUOTED_NAME.sub("#", question)
    for marker in re.finditer(r"\b(?:по|в|у|для)\s+(?:компани|организаци)[ию]\s+(?:с\s+uuid\s+)?", masked, re.I):
        tail = masked[marker.end():]
        if tail.startswith("#") or re.match(r"(?:за|на|по|в|с|для|целиком|целом|всего|и|без|покажи)\b", tail, re.I):
            continue
        span = _STOP.split(tail, 1)[0].strip()
        if span and not _DATE.match(span):
            names.append(span)
    for name in QUOTED_NAME.finditer(question):
        prefix = question[:name.start()].rstrip()
        if re.search(r"\b(?:контрагент\w*|клиент\w*|покупател\w*|поставщик\w*|направлени\w*)$", prefix, re.I):
            continue
        if re.search(r"\b(?:организаци\w*|компани\w*)$", prefix, re.I) or (
                name[1] and re.search(r"\b(?:по|у|в|для)$", prefix, re.I)):
            names.append(name[0] if name[1] else name[2])
    if len(set(names)) > 1:
        raise DateClarification("Уточните одну организацию для расчёта.")
    return names[0] if names else None
