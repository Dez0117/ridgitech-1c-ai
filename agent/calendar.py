"""Определение учётных дат с запросом уточнения при неоднозначности."""
import re
from datetime import date, timedelta


MONTHS = ["январ", "феврал", "март", "апрел", "ма[йяе]", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр"]
MONTH = r"\b(" + "|".join(root + (r"\w*" if not root.endswith("]") else "") for root in MONTHS) + r")\b"
NUMERIC_DATE = r"20\d{2}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.20\d{2}"
RANGE_BOUND = (
    rf"(?:{NUMERIC_DATE}|(?:\d{{1,2}}\s+)?{MONTH}(?:\s+20\d{{2}}(?:\s+год\w*)?)?(?!\s+\d{{4}}\b)"
    r"|(?:сегодня|вчера|позавчера)(?:шн\w*\s+(?:день|дня))?"
    r"|(?:прошл|предыдущ|текущ|эт)\w*\s+(?:календарн\w*\s+)?месяц\w*)\b"
)
RANGE_START = r"\b(?:[сc]|со|от)\s+"
DAY_RANGE = re.compile(rf"(?<![\w.\-])(\d{{1,2}})\s*[-‐‑–—]\s*(?=\d{{1,2}}\s+{MONTH})")
COMPARISON = re.compile(r"сравн|сопостав|отлич|разниц")
DATE_RANGE = re.compile(
    rf"{RANGE_START}(?P<left>{RANGE_BOUND}|\d{{1,2}})(?:\s*г\.)?\s+(?P<connector>по|до)\b"
    rf"(?:\s+(?P<right>{RANGE_BOUND}))?"
)
# Без предлога «с» нужны две явные даты. Иначе «за январь по направлению» стало бы диапазоном.
BARE_RANGE = re.compile(
    rf"\b(?P<left>{RANGE_BOUND})(?:\s*г\.)?\s+(?P<connector>по|до)\s+(?P<right>{RANGE_BOUND})"
)


class DateClarification(ValueError):
    pass


def shifted_month(day, delta):
    ordinal = day.year * 12 + day.month - 1 + delta
    year, month = divmod(ordinal, 12)
    return date(year, month + 1, 1)


def window(start, end):
    if start >= end:
        raise DateClarification("Уточните даты: начало периода должно быть раньше окончания.")
    return {"start": start.isoformat(), "end_exclusive": end.isoformat()}


def month_number(text):
    return next(i + 1 for i, pattern in enumerate(MONTHS) if re.fullmatch(pattern + r"\w*", text))


def parse_date(value):
    return date.fromisoformat(value) if "-" in value else date(*reversed([int(v) for v in value.split(".")]))


def invalid_calendar_day(text):
    """Проверить все явно заданные даты даже при сравнении периодов или раннем отказе модели."""
    try:
        for value in re.findall(rf"(?<![\w.])(?:{NUMERIC_DATE})(?!\w)", text):
            parse_date(value)
        for day, month, year in re.findall(rf"\b(\d{{1,2}})\s+{MONTH}\s+(20\d{{2}})\b", text.casefold()):
            date(int(year), month_number(month), int(day))
    except ValueError:
        return True
    return False


def resolve_range(text, today, *, full_current_month):
    """Сохранить обе границы интервала до разбора одиночных дат и относительных периодов."""
    match = DATE_RANGE.search(text) or BARE_RANGE.search(text)
    if not match:
        # Не принимать «с даты договора до сегодня» за запрос только за сегодня.
        end = re.search(rf"\b(до|по)\s+{RANGE_BOUND}", text)
        if end and (end[1] == "до" or re.search(RANGE_START, text[:end.start()])):
            raise DateClarification("Уточните начало периода.")
        if not COMPARISON.search(text) and re.search(RANGE_START + RANGE_BOUND, text):
            raise DateClarification("Уточните окончание периода.")
        return None
    left, right = match["left"], match["right"]
    if not right or DATE_RANGE.search(text, match.end()) or BARE_RANGE.search(text, match.end()):
        raise DateClarification("Уточните обе границы периода.")
    if left.isdigit():
        # В записи «с 15 по 20 января 2025» месяц и год указаны только справа.
        named_day = re.match(r"\d{1,2}\s+" + MONTH, right)
        if not named_day:
            raise DateClarification("Уточните месяц и год начала периода.")
        left += " " + named_day[1]
    years = set(re.findall(r"\b20\d{2}\b", left + " " + right))

    def endpoint(value):
        if re.search(MONTH, value) and not re.search(r"\b20\d{2}\b", value):
            if len(years) != 1:
                raise DateClarification("Уточните год для границ периода.")
            value += " " + next(iter(years))
        return resolve_period(value, today, full_current_month=full_current_month)[0]

    first, last = endpoint(left), endpoint(right)
    inclusive = match["connector"] == "по"
    if re.search(r"\bне\s+включ", text):
        inclusive = False
    elif re.search(r"\bвключительно\b", text):
        inclusive = True
    end = last["end_exclusive"] if inclusive else last["start"]
    return window(date.fromisoformat(first["start"]), date.fromisoformat(end))


def resolve_period(text, today, *, full_current_month=False):
    text = text.casefold().replace("ё", "е").strip()
    # «1–15 марта» имеет те же границы, что «с 1 по 15 марта». Иначе виден только последний день.
    text = DAY_RANGE.sub(r"с \1 по ", text)
    try:
        if COMPARISON.search(text):
            parts = re.split(r"\s+(?:и|против)\s+", text)
            separate = []
            if len(parts) > 1:
                for part in parts:
                    try:
                        separate.extend(resolve_period(part, today, full_current_month=full_current_month))
                    except DateClarification:
                        pass
                if len(separate) > 1:
                    return separate
        interval = resolve_range(text, today, full_current_month=full_current_month)
        if interval:
            return [interval]
        if re.search(r"(?:прошл|предыдущ)\w*\s+(?:календарн\w*\s+)?месяц", text):
            end = today.replace(day=1)
            return [window(shifted_month(end, -1), end)]
        if re.search(r"(?:прошл|предыдущ)\w*\s+(?:календарн\w*\s+)?квартал", text):
            end = date(today.year, (today.month - 1) // 3 * 3 + 1, 1)
            return [window(shifted_month(end, -3), end)]
        rolling = re.search(r"последн\w*\s+(\d{1,3})\s+(?:календарн\w*\s+)?дн", text)
        if rolling:
            count = int(rolling[1])
            if not 1 <= count <= 366:
                raise DateClarification("Уточните период в пределах 366 дней.")
            return [window(today - timedelta(days=count - 1), today + timedelta(days=1))]
        if "позавчера" in text:
            day = today - timedelta(days=2)
            return [window(day, day + timedelta(days=1))]
        if "вчера" in text:
            day = today - timedelta(days=1)
            return [window(day, day + timedelta(days=1))]
        if re.search(r"сегодня|сегодняшн", text):
            return [window(today, today + timedelta(days=1))]
        if re.search(r"\b(?:текущ\w*|эт\w*)\s+(?:календарн\w*\s+)?месяц", text):
            # Для среза нужна граница календарного месяца, для оборотов — период по текущий день.
            end = shifted_month(today, 1) if full_current_month else today + timedelta(days=1)
            return [window(today.replace(day=1), end)]

        numeric = re.findall(NUMERIC_DATE, text)
        if numeric:
            days = [parse_date(value) for value in numeric]
            return [window(day, day + timedelta(days=1)) for day in days]

        days = re.findall(r"\b(\d{1,2})\s+" + MONTH + r"(?:\s+(20\d{2}))?", text)
        if days:
            years = set(re.findall(r"20\d{2}", text))
            if any(not year for day, month, year in days) and len(years) != 1:
                raise DateClarification("Уточните год для указанной даты.")
            points = [date(int(year or next(iter(years))), month_number(month), int(day)) for day, month, year in days]
            return [window(day, day + timedelta(days=1)) for day in points]

        quarters = [(match.start(), match[1], match[2]) for match in re.finditer(r"q([1-4])\s*(20\d{2})", text)]
        ordinal = {"перв": 1, "втор": 2, "трет": 3, "четверт": 4}
        for match in re.finditer(r"(перв\w*|втор\w*|трет\w*|четверт\w*)\s+квартал\w*\s+(20\d{2})", text):
            q = next(value for word, value in ordinal.items() if match[1].startswith(word))
            quarters.append((match.start(), str(q), match[2]))
        quarters += [(match.start(), match[1], match[2]) for match in re.finditer(r"\b([1-4])(?:-й|-ый)?\s+квартал\w*\s+(20\d{2})", text)]
        if quarters:
            return [window(date(int(year), (int(q) - 1) * 3 + 1, 1),
                           shifted_month(date(int(year), (int(q) - 1) * 3 + 1, 1), 3)) for _, q, year in sorted(quarters)]

        months = list(re.finditer(MONTH + r"(?:\s+(20\d{2}))?", text))
        years = set(re.findall(r"20\d{2}", text))
        if months:
            if any(not match[2] for match in months) and len(years) != 1:
                raise DateClarification("Уточните год для указанного месяца.")
            result = []
            for match in months:
                start = date(int(match[2] or next(iter(years))), month_number(match[1]), 1)
                result.append(window(start, shifted_month(start, 1)))
            return result
        year = re.fullmatch(r"(?:за\s+)?(20\d{2})(?:\s*год\w*)?", text) or re.search(r"\bза\s+(20\d{2})\s+год\w*\b", text)
        if year:
            return [window(date(int(year[1]), 1, 1), date(int(year[1]) + 1, 1, 1))]
    except (ValueError, StopIteration) as exc:
        if isinstance(exc, DateClarification):
            raise
        raise DateClarification("Уточните даты периода: указана некорректная календарная дата.") from None
    raise DateClarification("Уточните точные даты, месяц с годом или квартал с годом.")


def monthly(period):
    start, end = date.fromisoformat(period["start"]), date.fromisoformat(period["end_exclusive"])
    result = []
    while start < end:
        right = min(shifted_month(start, 1), end)
        result.append(window(start, right))
        start = right
    return result
