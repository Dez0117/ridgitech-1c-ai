"""Проверка фрагментов вопроса, поиск идентификаторов в справочниках и сборка плана с ограничениями."""
import re
from datetime import datetime, timedelta
from typing import Literal, NamedTuple
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from tools import BackendError
from tools._models import BALANCE_TOOLS, BusinessTool
from tools._sales_terms import CORRECTION as _CORRECTION, QUOTED_NAME as _QUOTED_NAME, matches_phrase, metric_choice
from .calendar import MONTH, RANGE_BOUND, DateClarification, monthly, resolve_period
from .grounding import (MONTHLY as _MONTHLY, RECEIPTS, SALES, SALES_RECEIPTS, TOP, TOPIC, active_clauses,
                        check_selections, dimension_candidates, lookup, name_matches, normalized, period_context,
                        sales_shape, slash_direction)
from .policy import currencies


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_text: str | None
    direction_text: str | None
    counterparty_text: str | None
    period_text: str | None
    as_of_text: str | None


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["query", "needs_clarification", "unsupported"]
    message: str
    metric_id: str | None
    operation: BusinessTool | None
    requests: list[Request] = Field(max_length=8)
    group_by: list[str] = Field(max_length=3)
    limit: int | None
    time_grain: Literal["none", "month"]
    chart: Literal["bar", "line"] | None
    currency: str | None


def user_turns(history):
    """Сохранить границы реплик пользователя и исключить подсказки ассистента."""
    lines = history.splitlines()
    turns, labelled, user_turn = [], False, False
    for line in lines:
        marker = re.match(r"^(user|assistant|пользователь|ассистент):\s*(.*)", line.strip(), re.I)
        if marker:
            labelled = True
            user_turn = marker[1].casefold() in {"user", "пользователь"}
            if user_turn:
                turns.append([marker[2]])
        elif user_turn:
            turns[-1].append(line)
    return ["\n".join(turn) for turn in turns] if labelled else lines


def terminal(message, status="needs_clarification"):
    return {"terminal": {"status": status, "message": message}}


_SUBTRACTION = re.compile(r"\b(?:вычесть|вычти|отнять|отними)\b")
_SAME_PERIOD = re.compile(r"\b(?:тот же|этот же|один и тот же)\s+(месяц|период|квартал|год|день)\b")


def same_period_refers_to(text, period):
    """Например, «за тот же месяц» не может ссылаться на целый квартал."""
    ref = _SAME_PERIOD.search(text)
    if not ref or ref[1] == "период":
        return True
    first = datetime.fromisoformat(period["start"])
    last = datetime.fromisoformat(period["end_exclusive"]) - timedelta(days=1)
    if ref[1] == "день":
        return first == last
    if ref[1] == "месяц":
        return (first.year, first.month) == (last.year, last.month)
    if ref[1] == "квартал":
        return first.year == last.year and (first.month - 1) // 3 == (last.month - 1) // 3
    return first.year == last.year


def movement_choice(turns):
    """Распознать явно заданную разность в нужном порядке, сохранив отборы для отдельной сверки."""
    choice = metric_choice(turns)
    if (choice.requested == {"cash_outflows", "cash_receipts_by_direction"}
            and not choice.excluded and not choice.other_topic
            and re.search(r"\bиз\s+(?:суммы\s+)?поступлений\b[^.!?]{0,250}\b"
                          r"(?:вычесть|вычти|отнять|отними)\s+(?:сумму\s+)?(?:выбыти|расход|выплат)", choice.text)):
        return choice._replace(requested=frozenset({"net_cash_flow"}))
    return choice


def demo_metric_issue(turns, operation, available):
    """Сверить явный выбор пользователя с операцией, в том числе при отключении показателя."""
    choice = movement_choice(turns)
    if choice.ambiguous:
        return terminal("Уточните, какой один показатель нужно рассчитать.")
    if not choice.requested:
        return None
    requested = next(iter(choice.requested))
    if requested == "revenue":
        return terminal("Методика расчёта выручки пока не согласована.", "unsupported")
    planned = "sales_turnovers" if operation == "get_top_counterparties" else operation.removeprefix("get_")
    if requested == planned:
        return None
    if requested not in available:
        return terminal("Запрошенный показатель сейчас недоступен для этой базы.", "unsupported")
    return terminal("Выбранный способ расчёта не совпадает с вопросом. Уточните показатель.")


_OUR_RECIPIENT = r"(?:нам|нашей\s+(?:организации|компании|фирме)|нашему\s+предприятию)\b"
_WE_AS_DEBTOR = r"(?:мы|наша\s+(?:организация|компания|фирма)|наше\s+предприятие)\b"
_OWES = r"(?:должен|должн[аоы]|задолжал[аио]?)\b"
_BALANCE_SIDES = {
    "get_customer_balances": re.compile(
        rf"\b(?:дебитор|покупател|клиент|{_OUR_RECIPIENT}\s+{_OWES}|{_OWES}\s+{_OUR_RECIPIENT}"
        r"|перед\s+(?:нами|нашей\s+(?:организацией|компанией|фирмой)|нашим\s+предприятием)\b)", re.I),
    "get_supplier_balances": re.compile(
        rf"\b(?:кредитор|поставщик|{_WE_AS_DEBTOR}\s+{_OWES}|{_OWES}\s+{_WE_AS_DEBTOR}"
        r"|кому\s+должны|перед\s+(?:покупател|клиент))", re.I),
}
_SIDE_PROMPT = "Уточните, нужны долги покупателей перед нами или наши долги перед поставщиками?"
_GENERAL_TOTAL = re.compile(r"\b(?:общий\s+итог|общ(?:ая|ую)\s+сумм[ау]|итог\s+в\s+целом)\b", re.I)


class BalanceClause(NamedTuple):
    turn: int
    correction: bool
    text: str


def balance_clauses(turns):
    """Разобрать поправки как последовательные уточнения, сохранив остальные параметры вопроса."""
    clauses = []
    for index, turn in enumerate(turns):
        # Слова внутри названий не меняют смысл запроса. Для разрезания нужны исходные позиции.
        plain = _QUOTED_NAME.sub(lambda match: " " * len(match[0]), turn)
        start = 0
        for marker in _CORRECTION.finditer(plain):
            clauses.append(BalanceClause(index, start > 0, turn[start:marker.start()].strip(" ,:")))
            start = marker.end()
        clauses.append(BalanceClause(index, start > 0, turn[start:].strip(" ,:")))
    return [clause for clause in clauses if clause.text]


def balance_sides(text):
    """Определить сторону расчётов по реплике без названий из справочника."""
    return {operation for operation, pattern in _BALANCE_SIDES.items() if pattern.search(text)}


def balance_metric_issue(turns, *, grouped, operation):
    """Сверить направление долга с последним указанием пользователя до чтения регистра."""
    side_known = debt_requested = total_requested = False
    for clause in reversed(balance_clauses(turns)):
        text = _QUOTED_NAME.sub(" ", clause.text.casefold().replace("ё", "е"))
        text = re.sub(r"\bбез\s+(?:зачета|учета)\s+авансов\b", " ", text)
        if re.search(r"\b(?:просроч|аванс|предоплат|денежн|склад|товар|выручк|продаж|закупк)"
                     r"|\b(?:остат\w*\s+денег|на\s+(?:расчетн\w*\s+)?счет\w*)\b", text):
            return terminal("Этот расчёт доступен только для задолженности по договорам.", "unsupported")
        if re.search(r"\b(?:направлени|топ\b|рейтинг|помесяч|по\s+(?:каждому\s+)?месяц|по\s+договорам\b)", text):
            return terminal("Доступны общий долг и разбивка по контрагентам.", "unsupported")
        sides = balance_sides(text)
        if sides and not side_known:
            if len(sides) > 1:
                return terminal(_SIDE_PROMPT)
            if operation not in sides:
                return terminal("Выбранный регистр относится к другой стороне взаиморасчётов.", "unsupported")
            side_known = True
        if _GENERAL_TOTAL.search(text):
            total_requested = True
        if not grouped and not total_requested and re.search(r"\bпо\s+(?:контрагентам|покупателям|клиентам|поставщикам)\b", text):
            return terminal("Уточните, нужна ли разбивка задолженности по контрагентам.")
        if re.search(r"\b(?:дебитор|кредитор|задолж|долг|долж)", text):
            debt_requested = True
        if side_known and debt_requested:
            return None
    if side_known:
        return terminal("Уточните, нужна ли задолженность по договорам на дату.")
    return terminal(_SIDE_PROMPT)


_BALANCE_TIME = re.compile(
    r"\d{1,2}\s*:\s*\d{2}|\b\d{1,2}\s*ч(?:ас\w*\b|\b|(?=\d))"
    r"|\b(?:полдень|полудню|сейчас)\b"
)
_BALANCE_DATE = re.compile(
    r"\b20\d{2}\b|\d{1,2}\.\d{1,2}|сегодня|вчера|завтра|месяц|недел|последн|квартал|январ|феврал|"
    r"март|апрел|\bма[йяе]\b|июн|июл|август|сентябр|октябр|ноябр|декабр", re.I
)


def balance_date_and_boundary(turns):
    """Исправление даты сохраняет границу той же реплики. Новая дата в другой реплике её сбрасывает."""
    boundary = date_text = date_turn = None
    for clause in reversed(balance_clauses(turns)):
        if date_turn is not None and date_turn != clause.turn:
            break
        text = _QUOTED_NAME.sub(" ", clause.text.casefold())
        text = _PARTY_UUID.sub("", text)
        if boundary is None:
            if _BALANCE_TIME.search(text):
                raise DateClarification("Срез возможен на начало или конец дня по Москве. Уточните дату.")
            start = re.search(r"\bначал[оауе]\b", text)
            end = re.search(r"\b(?:конец|конц[аеу]|концом)\b", text)
            if start and end:
                raise DateClarification("Уточните одну дату и границу дня для остатка.")
            if start or end:
                boundary = "end" if end else "start"
        if date_text is None and _BALANCE_DATE.search(text):
            date_text, date_turn = text, clause.turn
        if date_text and boundary:
            break
    if not date_text:
        raise DateClarification("На какую дату нужен срез?")
    return date_text, boundary


def balance_cutoffs(turns, today):
    """Выбрать срезы на границе дня или полного календарного месяца."""
    text, boundary = balance_date_and_boundary(turns)
    periods = resolve_period(text, today, full_current_month=True)
    if boundary and len(periods) > 1:
        raise DateClarification("Уточните одну дату и границу дня для остатка.")
    points = []
    for period in periods:
        left = datetime.fromisoformat(period["start"])
        right = datetime.fromisoformat(period["end_exclusive"])
        if right - left != timedelta(days=1):
            whole_month = left.day == right.day == 1 and 28 <= (right - left).days <= 31
            if not (whole_month and boundary) or re.search(r"\b(?:с|от)\s+\d", text):
                raise DateClarification("Уточните дату среза либо начало или конец конкретного месяца.")
        point = (right if boundary == "end" else left).replace(tzinfo=ZoneInfo("Europe/Moscow"))
        points.append(point.isoformat())
    return points


_PARTY_ROLE = re.compile(r"\b(?:покупател(?:ь|я|ю|ем|е)|(?:контрагент|клиент|поставщик)(?:а|у|ом|е)?)\b", re.I)
_PARTY_UUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.I)
_ORGANIZATION = re.compile(
    r'\b(?:организаци[яию]\s+(?:с\s+uuid\s+)?|(?:по|для|у|в)\s+(?=(?:ооо|ао|пао|ип)\b))'
    rf'(?:{_QUOTED_NAME.pattern}|{_PARTY_UUID.pattern})', re.I)
_ALL_PARTIES = re.compile(
    r"\b(?:(?:по всем|для всех)$"
    r"|(?:всем|всех)\s+(?:покупател|контрагент|клиент|поставщик)\w*|без (?:отбора|фильтра)|по организации в целом)\b", re.I)
_PARTY_PROMPT = "Уточните одного контрагента по полному названию или UUID либо запросите общий итог."


def balance_counterparty_text(turns):
    """Найти отбор в словах пользователя независимо от текста и UUID, выбранных моделью."""
    # При смене стороны долга сбрасываем и те отборы, которые уточняли отдельной репликой.
    relevant, previous = [], set()
    for clause in balance_clauses(turns):
        sides = balance_sides(_QUOTED_NAME.sub(" ", clause.text))
        if sides:
            if previous and sides != previous:
                relevant.clear()
            previous = sides
        relevant.append(clause)
    for clause in reversed(relevant):
        # Название или UUID организации могут находиться в той же реплике, что и контрагент.
        text = _ORGANIZATION.sub(" ", clause.text)
        names = list(_QUOTED_NAME.finditer(text))
        plain = _QUOTED_NAME.sub(" ", text)
        roles = list(_PARTY_ROLE.finditer(plain))
        ids = _PARTY_UUID.findall(plain)
        if _ALL_PARTIES.search(plain.rstrip(" .?!")):
            if roles or ids or names:
                raise DateClarification(_PARTY_PROMPT)
            return None
        if len(roles) > 1 or len(ids) + len(names) > 1:
            raise DateClarification(_PARTY_PROMPT)
        if ids:
            return ids[0].lower()
        if names:
            name = names[0]
            return name[0] if name[1] else name[2].strip()
        if roles:
            tail = plain[roles[0].end():]
        else:
            total = _GENERAL_TOTAL.search(plain)
            if total:
                # В «общий итог по Альфа» имя уточняет, по кому нужен итог.
                plain = plain[total.end():].lstrip(" ,:")
            # Ответы «А теперь по Бета?» и «Сколько нам должна Альфа?» без явной роли.
            marker = re.search(r"\b(?:нам долж(?:ен|на|но)|долж(?:ен|на|но) нам)\s+"
                               r"|\bмы\s+должны\s+(?!поставщикам\b|контрагентам\b|на\b|за\b|"
                               r"сегодня\b|вчера\b|без\b|всего\b|по\b|перед\b|всем\b)"
                               r"|^(?:а\s+)?(?:теперь\s+)?(?:по|для)\s+(?!всем\b|покупателям\b|"
                               r"контрагентам\b|клиентам\b|поставщикам\b|состоянию\b|организаци\w*\b)"
                               r"|^(?:а\s+)?теперь\s+(?!на\b|за\b|сегодня\b|вчера\b|покажи\b|по\b|без\b|"
                               r"перед\b|поставщик|покупател|долг|задолж|кредитор|дебитор)", plain, re.I)
            if marker:
                tail = plain[marker.end():]
            elif total:
                return None
            elif clause.correction and not balance_sides(plain) and not re.match(
                r"(?:на|за|к|в|без|с|перед|конец|начало|долг\w*|задолж\w*)\b", plain, re.I
            ) and not _BALANCE_DATE.match(plain):
                # Короткая поправка «точнее Бета» требует новой проверки по справочнику.
                tail = plain
            else:
                continue
        name = re.split(r"\b(?:на|за|по состоянию|сегодня|вчера|без|с разбивкой|построй|покажи|"
                        r"должен|должна|должно)\b|[,?!;\n]", tail, maxsplit=1, flags=re.I)[0].strip(" .:—")
        if not name or not normalized(name):
            raise DateClarification(_PARTY_PROMPT)
        return name
    return None


def counterparty_name(text):
    return normalized(text).removeprefix("ооо ")


async def balance_counterparty(turns, filters, invoke):
    """Разрешить последний явный отбор через справочник до любого чтения остатков."""
    text = balance_counterparty_text(turns)
    if text is None:
        if any(filters):
            raise DateClarification(_PARTY_PROMPT)
        return None
    if not filters or not all(filters) or not text or len(text) > 200:
        raise DateClarification(_PARTY_PROMPT)
    identifier = _PARTY_UUID.fullmatch(text)
    quoted = _QUOTED_NAME.fullmatch(text)
    query = quoted[2] if quoted else text
    result = await invoke("resolve_dimension", {"dimension": "counterparty", "query": query})
    candidates = dimension_candidates(result, "counterparty")
    if not candidates and not identifier:
        word = max(counterparty_name(text).split(), key=len, default="")
        if len(word) >= 4:
            result = await invoke("resolve_dimension", {"dimension": "counterparty", "query": word[:4]})
            candidates = dimension_candidates(result, "counterparty")
    if any(not isinstance(row, dict) or not isinstance(row.get("name"), str)
           or not isinstance(row.get("id"), str) for row in candidates):
        raise BackendError("INVALID_API_RESPONSE", "Не удалось проверить контрагента в справочнике.")
    if identifier:
        matches = [row for row in candidates if row["id"] == text.lower()]
    else:
        matches = [row for row in candidates if counterparty_name(row["name"]) == counterparty_name(text)]
    if len(matches) != 1:
        raise DateClarification(_PARTY_PROMPT)
    return matches[0]


async def balance_plan_issue(turns, arguments, today, invoke, *, operation="get_customer_balances"):
    """Сверить даты и отборы готового плана с репликами пользователя до чтения остатков."""
    issue = balance_metric_issue(turns, grouped=all(a.get("group_by") for a in arguments), operation=operation)
    if issue:
        return issue
    try:
        points = balance_cutoffs(turns, today)
        filters = [args.get("counterparty_ids", []) for args in arguments]
        party = await balance_counterparty(turns, filters, invoke)
        if party and any(keys != [party["id"]] for keys in filters):
            return terminal(_PARTY_PROMPT)
    except DateClarification as exc:
        return terminal(str(exc))
    if list(dict.fromkeys(args.get("as_of") for args in arguments)) != points:
        return terminal("Уточните дату среза. Дата в плане не соответствует вопросу.")
    return None


def grounded(span, evidence):
    return bool(span and len(span) <= 500 and normalized(span)
                and f" {normalized(span)} " in f" {normalized(evidence)} ")


_CASH_TOPICS = {"get_cash_outflows", "get_net_cash_flow", "get_cash_balance"}
_CASH_BALANCE = "get_cash_balance"
_FLOW_TOOLS = {"get_cash_outflows", "get_net_cash_flow", "get_cash_receipts_by_direction"}
_ACCRUAL = re.compile(r"\b(?:начисл|бухгалтерск|бухучет|бух\.\s*учет|метод\w*\s+начисл)")
_DIRECTION_PROMPT = "Уточните одно направление деятельности по полному названию или UUID либо запросите общий итог."
_CASH_TOTAL = re.compile(
    r"\b(?:по всем направлениям|без\s+(?:отбора|фильтра|направления)|по всей организации"
    r"|по организации (?:в целом|целиком)|(?:все|общие) (?:денежные )?(?:расходы|выбытия|списания|выплаты) организации)\b", re.I
)
_RESET_TAIL = re.compile(r"^(?:за|с|со|от|на|для|сегодня|вчера|вчерашн\w*|по состоянию|по организации|построй|покажи)\b", re.I)
_ACCOUNT_TOTAL = re.compile(
    r"\b(?:на\s+(?:всех\s+)?(?:банковских\s+)?счетах|по\s+всем\s+(?:банковским\s+)?счетам)\b"
    r"(?=\s*(?:$|[?.!,]|(?:на|по состоянию|сегодня|вчера|позавчера|организации|у организации|в целом)\b))"
)
_ACCOUNT_FILTER = re.compile(r"\b(?:счет|банк|в\s+(?!(?:целом|организации|виде)\b))")
_CASH_PURPOSE = re.compile(
    rf"\bна\s+(?!{RANGE_BOUND}|(?:направление|начало|конец|дату|графике|диаграмме)\b)"
)
_CASH_ORG = re.compile(r'\b(?:ооо|ао|пао|ип)\s*[«„“"][^»“”"]+[»“”"]'
                       rf"|\bорганизаци[яию]\s+(?:с\s+uuid\s+)?(?P<key>{_PARTY_UUID.pattern})", re.I)
_CASH_UNSUPPORTED = re.compile(
    r"\b(?:контрагент|поставщик|покупател|клиент|договор|стать[еяию]|касс|наличн|склад|товар|счет|топ\b|рейтинг"
    r"|разбивк|по направлениям|рубл|доллар|евро|валютн|зарплат|заработн|реклам|аренд|налог|комисси|ндс\b"
    r"|кроме\b|исключ|не\b(?!\s+включ)|за вычетом|без\s+(?!(?:отбора|фильтра|направления)\b)"
    r"|(?:usd|eur|rub|rur|cny|gbp|в\s+[a-z]{3})\b)|[€$₽]"
)


class CashSelection(NamedTuple):
    windows: list[dict]
    direction: str | None
    organization: str | None


def cash_direction(text, correction):
    """Выделить направление из вопроса до обращения к справочнику. Пустая строка сбрасывает отбор."""
    names = [name[2].strip() for name in _QUOTED_NAME.finditer(text)]
    plain = _QUOTED_NAME.sub(" ", text)
    names += _PARTY_UUID.findall(plain)
    reset = _CASH_TOTAL.search(plain)
    if len(names) > 1 or (names and reset):
        raise DateClarification(_DIRECTION_PROMPT)
    if names:
        # Сочетания вроде «Альфа» и Бета нельзя сокращать до единственного имени в кавычках.
        masked = _PARTY_UUID.sub("объект", _QUOTED_NAME.sub("объект", text))
        if re.search(r"\b(?:и|или)\s+объект\b|\bобъект\s*(?:и\b|или\b|/|,)\s*(?!\b(?:за|построй|с|на|по)\b)\w",
                     masked, re.I):
            raise DateClarification(_DIRECTION_PROMPT)
        return names[0]
    if reset:
        # «Без направления» снимает отбор, «без направления Обучение» исключает часть движений.
        tail = plain[reset.end():].strip(" ,:;?!.\n")
        if tail and not _RESET_TAIL.match(tail) and not _BALANCE_DATE.match(tail):
            raise DateClarification("Исключение отдельного направления недоступно. Уточните отбор.")
        return ""
    if re.search(r"\b(?:по тому же|по прежнему|по этому же|по этому) направлению\b", plain, re.I):
        # Ссылка на отбор из предыдущей реплики сама по себе не задаёт новое имя.
        return None
    # В «с января по март» предлог вводит границу периода, а не название направления.
    plain = re.sub(rf"\bпо\s+(?={RANGE_BOUND})", "", plain, flags=re.I)
    marker = re.search(r"\bнаправлени[еюяи]\b(?:\s+деятельности)?"
                       r"|\bпо\s+(?!состоянию|месяц|каждому|организаци|счет|всем|направлени|\d)", plain, re.I)
    if marker:
        tail = plain[marker.end():].lstrip(" :")
        name = re.split(r"\b(?:за|с|от|на|для|сегодня|вчера|в|построй|покажи)\b|[?!.\n]", tail, flags=re.I)[0].strip(" ,")
        if not name or _BALANCE_DATE.match(name):
            raise DateClarification(_DIRECTION_PROMPT)
        return name
    if _GENERAL_TOTAL.search(plain):
        return ""
    if correction and not _BALANCE_DATE.search(plain) and not re.search(
        r"\b(?:начал|конец|конц|организаци|по всем|все направления)", plain, re.I
    ) and not metric_choice([plain]).requested:
        return plain.strip(" .?!")
    return None


def cash_points(text, turns, today):
    """Разобрать две явно названные границы независимо, включая «на начало и конец января»."""
    parts = re.split(r"\s+(?:и|против)\s+(?=(?:на\s+)?(?:начало|конец)\b)", text)
    if len(parts) == 2 and re.search(r"\b(?:начало|конец)\b", parts[0]):
        first, second = parts
        if not _BALANCE_DATE.search(first):
            first += re.sub(r"^(?:на\s+)?(?:начало|конец)\b", "", second)
        years = set(re.findall(r"\b20\d{2}\b", text))
        if len(years) == 1 and not re.search(r"\b20\d{2}\b", first):
            first += " " + next(iter(years))
        left, right = balance_cutoffs([first], today), balance_cutoffs([second], today)
        if len(left) != 1 or len(right) != 1 or left == right:
            raise DateClarification("Уточните две разные даты для сравнения остатков.")
        return left + right
    return balance_cutoffs(turns, today)


def cash_windows(clauses, turns, operation, today):
    """Границы срезов и последовательность периодов определяются по вопросу, независимо от плана модели."""
    if operation == _CASH_BALANCE:
        points = cash_points(clauses[0], turns, today)
        return [{"as_of": point} for point in points]
    for text in clauses:
        if _BALANCE_DATE.search(text):
            periods = resolve_period(text, today)
            if any(_MONTHLY.search(clause) for clause in clauses):
                periods = [piece for period in periods for piece in monthly(period)]
            return [{"period": period} for period in periods]
    raise DateClarification("За какой период нужны движения денежных средств?")


def cash_topics(clause):
    """Определить показатель независимо от периода и названий из справочника."""
    choice = movement_choice([clause.text])
    topics = set()
    for metric_id in choice.requested:
        tool = "get_" + metric_id
        topics.add(tool if tool in _CASH_TOPICS or tool in _FLOW_TOOLS else "other")
    if _ACCRUAL.search(choice.text):
        topics.add("accrual")
    if choice.other_topic or choice.ambiguous:
        topics.add("other")
    return topics


def cash_context(turns, operation, synonyms):
    """Сохранить отборы совместимых денежных метрик до последней смены темы."""
    clauses, topics = [], set()
    for clause in balance_clauses(turns):
        current = cash_topics(clause)
        if not current and operation in _CASH_TOPICS and matches_phrase(metric_choice([clause.text]).text, synonyms):
            current = {operation}
        if current:
            # При повторе показателя или смене вида движения прежнее направление по-прежнему применимо.
            compatible = len(current) == len(topics) == 1 and (current == topics or current | topics <= _FLOW_TOOLS)
            if not compatible:
                clauses.clear()
            topics = current
        clauses.append(clause)
    if operation not in _CASH_TOPICS and not topics.intersection(_CASH_TOPICS):
        return []
    if "accrual" in topics:
        raise DateClarification("По движениям денег нельзя определить начисленные расходы. Нужны фактические списания?")
    if topics != {operation}:
        raise DateClarification("Уточните показатель. Нужны расходы денежных средств, чистый денежный поток или остаток денег?")
    return list(reversed(clauses))


def cash_selection(turns, operation, today, synonyms=()):
    """Извлечь последние явные параметры из реплик о выбранном показателе."""
    clauses = cash_context(turns, operation, synonyms)
    if not clauses:
        return None
    direction = organization = None
    dates = []
    for clause in clauses:
        organizations = list(_CASH_ORG.finditer(clause.text))
        if len(organizations) > 1:
            raise DateClarification("Уточните одну организацию для расчёта.")
        if organizations and organization is None:
            organization = organizations[0]["key"] or organizations[0][0]
        text = _CASH_ORG.sub("организация", clause.text)
        plain = _PARTY_UUID.sub(" ", _QUOTED_NAME.sub(" ", text.casefold().replace("ё", "е")))
        if re.search(r"\b(?:ооо|ао|пао|ип)\b", plain):
            raise DateClarification("Укажите полное название организации в кавычках или её UUID.")
        if operation == _CASH_BALANCE:
            plain = _ACCOUNT_TOTAL.sub(" ", plain)
            # «В марте» относится к календарю. «В банке» остаётся неподдерживаемым отбором.
            plain = re.sub(rf"\bв\s+(?={MONTH})", "", plain)
            if _ACCOUNT_FILTER.search(plain):
                raise DateClarification("Доступен остаток по всем банковским счетам без отбора по банку, счёту или валюте. Показать его?")
        elif _CASH_PURPOSE.search(plain):
            raise DateClarification("Отбор по назначению расходов недоступен. Уточните направление или запросите общий итог.")
        if _CASH_UNSUPPORTED.search(plain) or _BALANCE_TIME.search(plain):
            raise DateClarification("Уточните запрос. Доступны итог по организации и отбор по направлению для движений денег.")
        if direction is None:
            direction = cash_direction(text, clause.correction)
        dates.append(plain)
    if not direction and any(re.search(r"\bпо (?:тому же|этому же|прежнему|этому) направлению\b", s) for s in dates):
        raise DateClarification(_DIRECTION_PROMPT)
    if operation == _CASH_BALANCE and (direction or any(_MONTHLY.search(text) for text in dates)):
        raise DateClarification("Остаток денег доступен на дату по всем банковским счетам организации без отбора по направлению.")
    relevant_turns = turns[clauses[-1].turn:]
    windows = cash_windows(dates, relevant_turns, operation, today)
    if operation == "get_net_cash_flow":
        for text in dates:
            parts = _SUBTRACTION.split(text)
            if len(parts) == 1:
                continue
            # Календарь может приоритизировать одну дату, если другая задана с иной точностью.
            if (len(parts) != 2 or len(windows) != 1 or not same_period_refers_to(parts[1], windows[0]["period"])
                    or (_BALANCE_DATE.search(parts[0]) and _BALANCE_DATE.search(_SAME_PERIOD.sub(" ", parts[1])))):
                raise DateClarification("Чистый поток требует одного периода для поступлений и выбытий. Уточните период.")
            if re.search(r"\b(?:процент|дол[яию]|половин|удво|умнож|раздел|средн)|%", text):
                raise DateClarification("Доступна разность поступлений и выбытий. Показать её за один период?")
            if re.search(r"\bпо\s+(?!этому же направлению|этому направлению|тому же направлению)", parts[1]):
                raise DateClarification(_DIRECTION_PROMPT)
    return CashSelection(windows, direction or None, organization)


def explicit_net_flow(question, selection, today):
    """Восстановить только явную формулу с повторной ссылкой на тот же период и отбор."""
    if not selection.direction or len(selection.windows) != 1:
        return None
    names = list(_QUOTED_NAME.finditer(question))
    if len(names) != 1 or names[0][1] or names[0][2].strip() != selection.direction:
        return None
    text = " ".join(_QUOTED_NAME.sub("#", question).casefold().replace("ё", "е").split()).rstrip(" .!?")
    if movement_choice([question]).requested != {"net_cash_flow"} or not _SUBTRACTION.search(text):
        return None
    left, right = _SUBTRACTION.split(text, 1)
    if not re.fullmatch(r"\s*(?:сумму )?(?:выбытия|выбытий|расходы|расходов|выплаты|выплат) за "
                        + _SAME_PERIOD.pattern + r" по (?:этому|этому же|тому же) направлению", right):
        return None
    if not re.search(r"\bпо (?:направлению )?#", left) or not _BALANCE_DATE.search(left):
        return None
    if resolve_period(left, today) != [selection.windows[0]["period"]]:
        return None
    return Intent(status="query", message="", metric_id="net_cash_flow", operation="get_net_cash_flow",
                  requests=[Request(organization_text=selection.organization, direction_text=selection.direction,
                                    counterparty_text=None, period_text=None, as_of_text=None)],
                  group_by=[], limit=None, time_grain="none", chart=None, currency=None)


def review_cash_terminal(intent, turns, catalog, today, selected) -> Intent | str | None:
    """Отличить неизвестную метрику от неподдерживаемого отбора и распознанных границ."""
    choice = movement_choice(turns)
    if choice.ambiguous or len(choice.requested) != 1:
        return None
    metric = next(iter(choice.requested))
    if metric not in catalog or "get_" + metric not in _CASH_TOPICS:
        return None
    selection = cash_selection(turns, "get_" + metric, today)
    if (selection and selected and metric == "net_cash_flow"
            and "get_net_cash_flow" in catalog[metric].get("supported_tools", [])):
        if recovered := explicit_net_flow(turns[-1], selection, today):
            return recovered
    if selection and len(selection.windows) > 1 and selected and intent.status == "needs_clarification":
        return ("Календарь распознал несколько явных границ. Для сравнения сохрани формулировки начала "
                "и конца периода из вопроса. Даты вычислит код. Если не хватает других параметров, уточни их.")
    return None


async def check_cash_steps(selection, steps, selected_organization_id, invoke, labels):
    """Проверить даты и отборы до чтения денежных регистров, включая пропущенные и устаревшие UUID."""
    arguments = [step["arguments"] for step in steps]
    if [{key: row[key] for key in ("period", "as_of") if key in row} for row in arguments] != selection.windows:
        raise DateClarification("Даты или порядок шагов в плане не совпадают с вопросом. Уточните даты.")
    for kind, name in (("organization", selection.organization), ("direction", selection.direction)):
        prompt = _DIRECTION_PROMPT if kind == "direction" else "Уточните организацию для расчёта."
        expected = selected_organization_id if kind == "organization" else None
        if name:
            row = await lookup(kind, name, invoke)
            if expected and row["id"] != expected:
                raise DateClarification(prompt)
            expected = row["id"]
            labels.setdefault(kind, {})[expected] = row["name"]
        if (kind == "organization" and not expected) or any(row.get(kind + "_id") != expected for row in arguments):
            raise DateClarification(prompt)


async def distinguish_organization(intent, turns, selected, invoke):
    """Исправить смешение ролей только для явно выбранной и проверенной организации."""
    if not any(request.counterparty_text for request in intent.requests):
        return intent
    for turn in reversed(turns):
        names = list(_ORGANIZATION.finditer(turn))
        if not names:
            continue
        if len(names) != 1 or _PARTY_ROLE.search(_ORGANIZATION.sub(" ", turn)):
            return intent
        organization = _QUOTED_NAME.search(names[0][0]) or _PARTY_UUID.search(names[0][0])
        if organization is None:
            return intent
        text = organization[0]
        if not all(name_matches("organization", r.counterparty_text or "", {"name": text, "id": selected})
                   for r in intent.requests):
            return intent
        row = await lookup("organization", text, invoke)
        if row["id"] != selected:
            raise DateClarification("Организация в вопросе отличается от выбранной. Уточните организацию.")
        return intent.model_copy(update={"requests": [r.model_copy(update={"counterparty_text": None})
                                                    for r in intent.requests]})
    return intent


async def sales_receipts_issue(turns, steps, selected_organization_id, today, invoke, *, resolved=None):
    """Общая проверка обеих схем планирования до вызова расчётного инструмента."""
    operation = steps[0]["tool"]
    if any(step["tool"] != operation for step in steps):
        return terminal("Уточните один вид расчёта для всех шагов сравнения.")
    clauses = active_clauses(balance_clauses(turns), operation)
    args = [step["arguments"] for step in steps]
    try:
        if not clauses:
            return terminal("Уточните, какой показатель нужно рассчитать.")
        text = _QUOTED_NAME.sub(" ", clauses[-1].text)
        if re.search(r"\b(?:кроме|исключ\w*|без\s+(?:ндс|направления\s+\w+)|за вычетом|"
                     r"поквартально|по (?:товар|склад|менеджер|договор|дн|недел|квартал|регион|подразделени|организациям))", text, re.I):
            return terminal("Запрошенный отбор или разрез недоступен. Уточните параметры расчёта.")
        limit, groups = sales_shape(clauses)
        if operation == TOP:
            if limit is None or any(row["limit"] != limit for row in args) or "direction_id" in groups:
                return terminal("Уточните размер топа контрагентов и параметры рейтинга.")
        elif limit is not None or any(set(row.get("group_by", [])) != groups for row in args):
            return terminal("Уточните, нужен общий итог, разбивка по направлениям или контрагентам либо рейтинг.")
        periods = period_context(clauses, today, legacy=resolved is None)
        if not periods:
            return terminal("За какой период нужно выполнить расчёт?")
        if any(_MONTHLY.search(clause.text) for clause in clauses):
            periods = [piece for period in periods for piece in monthly(period)]
        keys = [(row["period"]["start"], row["period"]["end_exclusive"]) for row in args]
        if list(dict.fromkeys(keys)) != [(p["start"], p["end_exclusive"]) for p in periods]:
            return terminal("Даты или порядок периодов в плане не совпадают с вопросом. Уточните периоды сравнения.")
        await check_selections(clauses, args, operation == RECEIPTS, selected_organization_id, invoke, resolved or {})
    except DateClarification as exc:
        return terminal(str(exc))
    return None


async def assemble(intent, *, catalog, invoke, question, history, today, timezone, selected_organization_id):
    if intent.status != "query":
        return terminal(intent.message or "Уточните вопрос.", intent.status)
    definition = catalog.get(intent.metric_id)
    if not definition or intent.operation not in definition.get("supported_tools", []):
        return terminal("Запрошенный показатель пока не подключён к выбранному источнику данных.", "unsupported")
    if re.search(r"кругов\w*\s+(?:диаграм|график)", question, re.I):
        return terminal("Сейчас доступны линейные и столбчатые диаграммы. Какой график выбрать?")
    unit = definition.get("unit", "")
    if intent.currency and normalized(intent.currency) != normalized(unit) and not (
            currencies(intent.currency) and currencies(intent.currency) == currencies(unit)):
        return terminal("Валюта источника не подтверждена или отличается от запрошенной. Доступны значения в "
                        + definition.get("unit", "единицах источника") + ". Уточните требуемую валюту.")
    if (intent.operation == RECEIPTS and intent.group_by == ["direction_id"]
            and _MONTHLY.search(question) and all(r.direction_text for r in intent.requests)
            and not re.search(r"по направлениям|в разрезе направлений", question, re.I)):
        # Конкретное направление уже проверяется в каждом шаге. Помесячность даёт календарь.
        intent = intent.model_copy(update={"group_by": []})
    if not set(intent.group_by) <= set(definition.get("allowed_group_by", [])):
        return terminal("Запрошенный разрез пока не поддерживается определением этой метрики.", "unsupported")
    turns = [*user_turns(history), question]
    try:
        cash = cash_selection(turns, intent.operation, today, definition.get("synonyms", []))
    except DateClarification as exc:
        return terminal(str(exc))
    semantic_metric = definition.get("approval") == "demo" or bool(definition.get("semantic_digest"))
    if semantic_metric or intent.operation in SALES_RECEIPTS:
        issue = demo_metric_issue(turns, intent.operation, catalog)
        if issue:
            return issue
    if cash:
        if intent.limit is not None or any(r.counterparty_text for r in intent.requests):
            return terminal("Уточните запрос. Для этой метрики отбор по контрагенту и ограничение строк недоступны.")
        if len(intent.requests) not in (1, len(cash.windows)):
            return terminal("Уточните даты и число сравниваемых периодов.")
        if intent.time_grain == "month" and (intent.operation == _CASH_BALANCE or not _MONTHLY.search("\n".join(turns))):
            return terminal("Уточните, нужна ли помесячная разбивка движений денежных средств.")
    semantic_balance = intent.operation in BALANCE_TOOLS and semantic_metric
    if semantic_balance:
        if intent.limit is not None or intent.time_grain != "none" or any(r.direction_text for r in intent.requests):
            return terminal("Для задолженности доступны только срез на дату и группировка по контрагентам.", "unsupported")
        issue = balance_metric_issue(turns, grouped=bool(intent.group_by), operation=intent.operation)
        if issue:
            return issue
        try:
            cutoffs = balance_cutoffs(turns, today)
            if selected_organization_id:
                intent = await distinguish_organization(intent, turns, selected_organization_id, invoke)
            filters = [request.counterparty_text for request in intent.requests]
            party = await balance_counterparty(turns, filters, invoke)
            if party and any(span.casefold() != party["id"] and counterparty_name(span) != counterparty_name(party["name"])
                             for span in filters):
                return terminal(_PARTY_PROMPT)
        except DateClarification as exc:
            return terminal(str(exc))
        if len(cutoffs) > 1 and len(cutoffs) != len(intent.requests):
            return terminal("Уточните даты сравнения задолженности.")
    if intent.operation in SALES_RECEIPTS:
        try:
            clauses = active_clauses(balance_clauses(turns), intent.operation)
            size, groups = sales_shape(clauses)
        except DateClarification as exc:
            return terminal(str(exc))
        if intent.operation == RECEIPTS and (intent.limit is not None or groups or size is not None):
            return terminal("Уточните направление. Рейтинг и разбивка для поступлений недоступны.")
        if intent.operation == TOP and size is None and intent.limit is None and not intent.group_by and (
                SALES in definition["supported_tools"] and metric_choice(turns).requested == {"sales_turnovers"}):
            # Вопрос о продажах без рейтинга и без размера выборки требует полного итога.
            intent = intent.model_copy(update={"operation": SALES})
        if intent.operation == TOP and size is not None and intent.limit is None:
            intent = intent.model_copy(update={"limit": size})
    if intent.operation in {SALES, TOP}:
        if intent.operation == "get_top_counterparties":
            if intent.group_by not in ([], ["counterparty_id"]):
                return terminal("Рейтинг доступен только по контрагентам. Можно выбрать одно направление.", "unsupported")
            if intent.limit is not None and not 1 <= intent.limit <= 100:
                return terminal("Сколько контрагентов показать в рейтинге? Укажите число от 1 до 100.")
        elif intent.limit is not None:
            return terminal("Лимит доступен для рейтинга контрагентов. Показать рейтинг или все обороты продаж?")
    if not intent.requests:
        return terminal("Уточните параметры запроса.")
    evidence = "\n".join(turns)
    explicit_periods = None
    if intent.operation in SALES_RECEIPTS:
        try:
            explicit_periods = period_context(clauses, today)
        except DateClarification as exc:
            return terminal(str(exc))
    labels = {"organization": {}, "direction": {}, "counterparty": {}}
    resolved = {}

    async def resolve(kind, span):
        key = (kind, span)
        if key not in resolved:
            if not grounded(span, evidence):
                raise DateClarification(f"Уточните {TOPIC[kind]}.")
            row = await lookup(kind, span, invoke)
            labels[kind][row["id"]] = row["name"]
            resolved[key] = row
        return resolved[key]["id"]

    steps = []
    organization = selected_organization_id
    try:
        for index, request in enumerate(intent.requests):
            explicit_org = await resolve("organization", request.organization_text) if request.organization_text else None
            if selected_organization_id and explicit_org and explicit_org != selected_organization_id:
                return terminal("В вопросе указана другая организация. Уточните или смените выбранную организацию.")
            current_org = explicit_org or selected_organization_id
            if not current_org:
                return terminal("По какой организации нужно выполнить расчёт?")
            if organization and current_org != organization:
                return terminal("Уточните одну организацию для этого запроса.")
            organization = current_org
            if organization not in labels["organization"]:
                response = await invoke("resolve_dimension", {"dimension": "organization", "query": organization})
                known = [row for row in dimension_candidates(response, "organization") if row["id"] == organization]
                if known:
                    labels["organization"][organization] = known[0]["name"]
            args = {"metric_id": intent.metric_id, "organization_id": organization}
            if cash:
                if request.direction_text:
                    if intent.operation == _CASH_BALANCE:
                        return terminal("Остаток денег доступен только по организации. Уточните отбор.")
                    args["direction_id"] = await resolve("direction", request.direction_text)
            elif intent.operation == "get_cash_receipts_by_direction":
                direction = request.direction_text
                if len(intent.requests) == 1 and (complete_name := slash_direction(question)):
                    direction = complete_name
                if not direction:
                    return terminal("По какому направлению деятельности нужно посчитать поступления?")
                args["direction_id"] = await resolve("direction", direction)
            elif request.direction_text:
                if "direction_id" not in definition.get("allowed_filters", []):
                    return terminal("Фильтр по направлению для этой метрики пока не подключён.", "unsupported")
                args["filters"] = {"direction_id": await resolve("direction", request.direction_text)}
            if semantic_balance and party:
                args["counterparty_ids"] = [party["id"]]
                labels["counterparty"][party["id"]] = party["name"]
            elif request.counterparty_text:
                counterparty = await resolve("counterparty", request.counterparty_text)
                if intent.operation in BALANCE_TOOLS:
                    args["counterparty_ids"] = [counterparty]
                elif "counterparty_id" in definition.get("allowed_filters", []):
                    args.setdefault("filters", {})["counterparty_id"] = counterparty
                else:
                    return terminal("Фильтр по контрагенту пока не поддерживается этой метрикой.", "unsupported")
            if intent.operation == "get_sales_turnovers" or intent.operation in BALANCE_TOOLS:
                args["group_by"] = intent.group_by
            if intent.operation == "get_top_counterparties":
                args["limit"] = intent.limit if intent.limit is not None else 5
            if cash:
                windows = cash.windows if len(intent.requests) == 1 else [cash.windows[index]]
                variants = [{**args, **window} for window in windows]
            elif semantic_balance:
                span = request.as_of_text or request.period_text
                if not grounded(span, evidence):
                    return terminal("На какую дату нужна задолженность?")
                args["as_of"] = cutoffs[index] if len(cutoffs) > 1 else cutoffs[0]
                if len(cutoffs) > 1 and balance_cutoffs([span], today) != [args["as_of"]]:
                    return terminal("Уточните порядок и даты сравнения задолженности.")
                variants = [args]
            elif definition["time_kind"] == "as_of":
                span = request.as_of_text or request.period_text
                if not grounded(span, evidence):
                    return terminal("На какую дату нужны остатки?")
                periods = resolve_period(span, today)
                if (len(periods) != 1 or datetime.fromisoformat(periods[0]["end_exclusive"]) -
                        datetime.fromisoformat(periods[0]["start"]) != timedelta(days=1)):
                    return terminal("Уточните одну дату остатка.")
                point = datetime.fromisoformat(periods[0]["start"]).replace(tzinfo=ZoneInfo(timezone))
                args["as_of"] = point.isoformat()
                variants = [args]
            else:
                if explicit_periods and (len(intent.requests) == 1 or len(explicit_periods) == 1):
                    periods = explicit_periods
                else:
                    if not grounded(request.period_text, evidence):
                        return terminal("За какой период нужно выполнить расчёт?")
                    periods = resolve_period(request.period_text, today)
                    if explicit_periods and any(period not in explicit_periods for period in periods):
                        return terminal("Уточните периоды сравнения: параметры не соответствуют датам вопроса.")
                if intent.time_grain == "month" or _MONTHLY.search(question):
                    if not _MONTHLY.search(evidence):
                        return terminal("Уточните, нужна ли разбивка по месяцам.")
                    periods = [piece for period in periods for piece in monthly(period)]
                variants = [{**args, "period": period} for period in periods]
            for arguments in variants:
                if any(step["arguments"] == arguments for step in steps):
                    continue
                steps.append({"step_id": f"step_{len(steps)+1}", "tool": intent.operation, "arguments": arguments})
        if len(steps) > 8:
            return terminal("Сузьте период или число сравнений: допускается до восьми расчётных шагов.")
        if cash:
            await check_cash_steps(cash, steps, selected_organization_id, invoke, labels)
        elif intent.operation in SALES_RECEIPTS:
            issue = await sales_receipts_issue(turns, steps, selected_organization_id, today, invoke,
                                               resolved=resolved)
            if issue:
                return issue
    except DateClarification as exc:
        return terminal(str(exc))
    plan = {"metric_id": intent.metric_id, "organization_id": organization,
            "semantic_version": definition["semantic_version"], "catalog_version": definition["catalog_version"], "steps": steps}
    accepted = await invoke("submit_query_plan", {"plan": plan})
    return {"plan": accepted["data"]["plan"], "labels": labels, "chart_kind": intent.chart}
