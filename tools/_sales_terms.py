"""Общий разбор названия показателя для поиска в 1С и проверки плана агента."""

import re
from typing import NamedTuple


QUOTED_NAME = re.compile(r'(?:(\b(?:ооо|ао|пао|ип))\s*)?[«„“"]([^»“”"]+)[»“”"]', re.I)
CORRECTION = re.compile(r"\b(?:точнее|вернее|поправка|я име(?:ла?|ю) в виду)\b|\bнет,", re.I)
REVENUE = re.compile(r"\bвыруч(?:к\w*|и(?:ть|л\w*|м|те|шь|т\w*)|ен\w*|ат|у)\b", re.I)
_OTHER_TOPIC = re.compile(r"\b(?:дебитор|кредитор|задолж|долг|долж|затрат|себестоим|прибыл|начисл|бухгалтерск)")
# Сначала разбираем цельные выражения, чтобы не принять составные части за отдельные показатели.
_TERMS = {
    "revenue": REVENUE.pattern + r"(?:\s+от\s+продаж\w*)?",
    "sales_turnovers": r"оборот(?:ы|а|у|ов|ам|ом|ами|е|ах)?(?:\s+продаж\w*)?|продаж(?:и|ам|ами|ах)?|продано",
    "net_cash_flow": (r"поступлен\w*\s+минус\s+(?:сумм\w*\s+)?(?:выбыт|расход|выплат)\w*"
                      r"|чист\w*\s+(?:денежн\w*\s+)?поток\w*|нетто-поток\w*|чдп|net cash flow"),
    "cash_receipts_by_direction": r"поступ(?:ил|лен|ал)\w*",
    "cash_outflows": r"расход(?:ы|а|ов|ам|ами|у|е)?|(?:выбыт|списан|выплат|потрат|израсход)\w*|ушло",
}
_MENTION = re.compile(
    r"\b(?P<negation>не\s+(?:нужн\w*\s+)?(?:(?:показывай|считай|считать|про|по)\s+)?|вместо\s+)?"
    + "(?:" + "|".join(f"(?P<{key}>{term})" for key, term in _TERMS.items()) + r")\b"
    + r"(?P<rejected>\s+не\s+нужн\w*)?"
)
_CASH_BALANCE = re.compile(
    r"\b(?:остат\w*|остал\w*|баланс\w*)\b.*\b(?:денег|деньг|денежн|средств|дс\b|счет)"
    r"|\b(?:денег|деньг\w*|денежн\w*|дс)\b.*\b(?:остал|остат|на\s+(?:всех\s+)?(?:банковских\s+)?счетах\b)"
)


_ASK_METRIC = re.compile(r"\b(?:покажи(?:те)?|посчитай(?:те)?|рассчитай(?:те)?|сравни(?:те)?|како[йев]|какая|нужн\w*|сколько)\s*$")


def _mask_name(match):
    """Сохранить цитату самого показателя в явном запросе, скрыть названия и короткие ответы."""
    quoted = match[2].strip()
    if not match[1] and _ASK_METRIC.search(match.string[:match.start()]) and _MENTION.fullmatch(quoted):
        return " " + quoted + " "
    return " "


def matches_phrase(text, synonyms):
    """Сопоставить составной синоним с целыми словами вопроса, в том числе перед датой."""
    if re.search(r"\b(?:не|вместо|кроме)\b", text):
        return False
    plain = " " + " ".join(re.findall(r"\w+", text)) + " "
    for label in synonyms:
        words = re.findall(r"\w+", label.casefold().replace("ё", "е"))
        if len(words) >= 2 and " " + " ".join(words) + " " in plain:
            return True
    return False


class MetricChoice(NamedTuple):
    text: str
    requested: frozenset[str]
    excluded: frozenset[str]
    other_topic: bool

    @property
    def ambiguous(self):
        return bool(len(self.requested) > 1 or self.requested & self.excluded or self.excluded and not self.requested)


def metric_choice(turns):
    """Искать последнюю явную смену показателя, пропуская уточнения дат и названия в кавычках."""
    latest = None
    for turn in reversed(turns):
        text = QUOTED_NAME.sub(_mask_name, turn.casefold().replace("ё", "е"))
        for clause in reversed(CORRECTION.split(text)):
            requested, excluded = set(), set()
            for match in _MENTION.finditer(clause):
                key = next(key for key in _TERMS if match[key])
                target = excluded if match["negation"] or match["rejected"] else requested
                target.add(key)
            if _CASH_BALANCE.search(clause):
                requested.add("cash_balance")
            choice = MetricChoice(" ".join(clause.split()).strip(" ,.!?:;"), frozenset(requested),
                                  frozenset(excluded), bool(_OTHER_TOPIC.search(clause)))
            if requested or excluded or choice.other_topic:
                return choice
            if latest is None:
                latest = choice
    return latest or MetricChoice("", frozenset(), frozenset(), False)
