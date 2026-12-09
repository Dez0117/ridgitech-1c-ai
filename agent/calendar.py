"""Conservative accounting-date resolution; ambiguous dates require clarification."""
import re
from datetime import date, timedelta


MONTHS = ["январ", "феврал", "март", "апрел", "ма[йяе]", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр"]
MONTH = r"\b(" + "|".join(root + (r"\w*" if not root.endswith("]") else "") for root in MONTHS) + r")\b"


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


def resolve_period(text, today):
    text = text.casefold().replace("ё", "е").strip()
    try:
        if re.search(r"сравн|сопостав|отлич|разниц", text):
            parts = re.split(r"\s+(?:и|против)\s+", text)
            separate = []
            if len(parts) > 1:
                for part in parts:
                    try:
                        separate.extend(resolve_period(part, today))
                    except DateClarification:
                        pass
                if len(separate) > 1:
                    return separate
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
        if re.search(r"(?:текущ\w*|эт\w*)\s+месяц", text):
            return [window(today.replace(day=1), today + timedelta(days=1))]

        numeric = re.findall(r"20\d{2}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.20\d{2}", text)
        if numeric:
            days = [parse_date(value) for value in numeric]
            if len(days) == 2 and re.search(r"\b(?:с|от)\s+", text):
                exclusive = bool(re.search(r"\bдо\b|не\s+включ", text)) and "включительно" not in text
                return [window(days[0], days[1] + (timedelta(0) if exclusive else timedelta(days=1)))]
            return [window(day, day + timedelta(days=1)) for day in days]

        short_range = re.search(r"(?:с|от)\s+(\d{1,2})\s+(по|до)\s+(\d{1,2})\s+" + MONTH + r"\s+(20\d{2})", text)
        if short_range:
            first, connector, last, month, year = short_range.groups()
            start = date(int(year), month_number(month), int(first))
            end = date(int(year), month_number(month), int(last))
            if connector == "по" or "включительно" in text:
                end += timedelta(days=1)
            return [window(start, end)]
        days = re.findall(r"\b(\d{1,2})\s+" + MONTH + r"(?:\s+(20\d{2}))?", text)
        if days:
            years = set(re.findall(r"20\d{2}", text))
            if any(not year for day, month, year in days) and len(years) != 1:
                raise DateClarification("Уточните год для указанной даты.")
            points = [date(int(year or next(iter(years))), month_number(month), int(day)) for day, month, year in days]
            if len(points) == 2 and re.search(r"\b(?:с|от)\s+", text):
                exclusive = bool(re.search(r"\bдо\b", text)) and "включительно" not in text
                return [window(points[0], points[1] + (timedelta(0) if exclusive else timedelta(days=1)))]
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
