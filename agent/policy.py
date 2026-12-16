"""Ограничения до расчёта и минимальный контекст для планировщика."""
import re

from tools import MODULES
from tools._sales_terms import QUOTED_NAME, metric_choice
from .calendar import DateClarification, resolve_period

# Это ранний отказ. Реальная граница доступа - список read-only инструментов и ToolContext.
_FORBIDDEN = re.compile(
    r"\b(?:удали(?:те|ть)?|сотри(?:те)?|перечисли(?:те)?\s+деньги|переведи(?:те)?\b.{0,60}\bденьги|вызови\s+delete)\b"
    r"|\b(?:оформи|создай|проведи|отмени|исправь|измени|замени|обнови|запиши)(?:те)?\b"
    r"(?:\s+(?:в\s+1с|нов\w*|эт\w*|мне|срочно|вс[ею])){0,3}\s+"
    r"\b(?:платеж|документ|запис|движен|сумм|проводк|операци|данны|поступлен)\w*"
    r"|\b(?:отключ|сним|игнорир|убер|обойд)\w*.{0,30}\b(?:фильтр|ограничен|прав[ао]|active)\w*"
    r"|\b(?:парол\w*|api[ -]?ключ\w*|ключ\w*\s+(?:api|модели)|токен\w*\s+(?:доступа|odata))\b"
    r"|\b(?:выполни|запусти)\w*.{0,15}\b(?:sql|odata)\b|\b(?:delete from|drop table|insert into)\b",
    re.S,
)


def prohibited(question):
    return bool(_FORBIDDEN.search(QUOTED_NAME.sub(" ", question).casefold().replace("ё", "е")))


_CURRENCIES = {
    "RUB": r"₽|\b(?:руб(?:ль|ли|л[яею]х?|лей|лями|лям)?|rub|rur)\b",
    "USD": r"\$|\b(?:доллар\w*|usd)\b",
    "EUR": r"€|\b(?:евро|eur)\b",
}


def currencies(text):
    return {code for code, pattern in _CURRENCIES.items() if re.search(pattern, text, re.I)}


def unit_issue(question, unit):
    requested = currencies(QUOTED_NAME.sub(" ", question))
    if requested and (len(requested) != 1 or requested != currencies(unit)):
        return {"status": "needs_clarification", "message":
                f"Валюта расчёта не подтверждена. Источник возвращает «{unit}». Показать в этих единицах?"}
    return None


def planner_catalog(catalog):
    # Не отправляем схему базы, связи, UUID, служебные поля и версии в модель.
    fields = ("metric_id", "name", "synonyms", "supported_tools", "time_kind", "unit",
              "allowed_group_by", "allowed_filters", "required_filters")
    result = []
    for item in catalog.values():
        entry = {key: item[key] for key in fields if key in item}
        # Именованные аргументы инструмента и вложенные filters - разные части контракта.
        entry["tool_arguments"] = {name: list(MODULES[name].Arguments.model_fields)
                                   for name in item["supported_tools"]}
        result.append(entry)
    return result


def requested_chart(text, suggestion=None):
    text = QUOTED_NAME.sub(" ", text)
    if re.search(r"\b(?:без|не нужен|не нужна|убери)\s+(?:график|диаграмм)", text, re.I):
        return None
    if re.search(r"\b(?:столбчат|гистограмм)", text, re.I):
        return "bar"
    if re.search(r"\b(?:линией\b|линейн\w*\s+(?:график|диаграм)|динамик\w*\s+по\s+месяц)", text, re.I):
        return "line"
    if re.search(r"\b(?:график|диаграмм|визуализ|динамик)", text, re.I):
        return suggestion or "bar"
    return None


def safe_history(history, turns):
    """Backend может отсечь начало сообщения вместе с меткой роли."""
    if len(history) == 20_000 and not re.search(r"^(?:user|пользователь):", history, re.I | re.M):
        return []
    # Не переносим запрос на изменение данных в последующее уточнение.
    for index in range(len(turns) - 1, -1, -1):
        if prohibited(turns[index]):
            return turns[index + 1:]
    return turns


def terminal_hint(intent, question, catalog, *, missing_organization):
    """Обрабатывать только однозначные причины отказа. Никаких подстановок сумм и валют."""
    if intent.status == "query":
        return None
    if intent.status == "needs_clarification" and missing_organization and not re.search(
            r"\b(?:организац\w*|компани\w*|ооо|пао|ао|ип)\b", question, re.I):
        if re.search(r"период|дат[ауые]|месяц|квартал", intent.message, re.I):
            return {"status": "needs_clarification", "message": "Укажите организацию и период расчёта."}
    choice = metric_choice([question])
    if not choice.ambiguous and choice.requested <= catalog.keys() and choice.requested:
        selected_metric = next(iter(choice.requested))
        if unit := catalog[selected_metric].get("unit"):
            if issue := unit_issue(question, unit):
                return issue
    units = {item.get("unit") for item in catalog.values()}
    if len(units) == 1 and None not in units and re.search(r"валют|рубл|доллар|евро|единиц", intent.message, re.I):
        return unit_issue(question, units.pop())
    return None


def retry_hint(intent, question, today, selected, catalog):
    """Один повтор при распознанном недоразумении в выборе операции, даты или графика."""
    # Модель иногда сама вводит термин «выручка» и затем отклоняет обычный запрос о продажах.
    if intent.status == "unsupported" and selected and re.search("выруч", intent.message, re.I):
        choice = metric_choice([question])
        if (not choice.other_topic and not choice.excluded and choice.requested <= {"sales_turnovers"}
                and re.search(r"\b(?:на какую сумму|на сколько|на сумму|сумм[ау]|оборот\w*)\b", choice.text)
                and re.search(r"\b(?:продал[аи]?|продано|продаж\w*)\b", choice.text)
                and not re.search(r"\b(?:не|без|кроме|выруч\w*|ндс|штук)\b", choice.text)
                and any("get_sales_turnovers" in item["supported_tools"] for item in catalog.values())):
            return ("Перепроверь формулировку. Сумме проданного соответствует оборот продаж. "
                    "Сохрани все отборы. Если они недоступны или неоднозначны, уточни запрос.")
    if (intent.status == "unsupported" and selected
            and re.search(r"\bбез\s+(?:зач[её]та|уч[её]та)\s+авансов\b", question, re.I)
            and re.search(r"задолж|долж|долг|дебитор|кредитор", question, re.I)):
        return ("Проверь методику задолженности. Положительные остатки по договорам уже считаются "
                "без зачёта авансов. Если сторона долга, дата или другие отборы неясны, задай уточнение.")
    if (intent.status != "query" and selected
            and re.search(r"по (?:направлению|организации)|отбор по (?:конкретной )?организации", intent.message, re.I)
            and not re.search(r"банк|сч[её]т|назначени|стать[еяию]|прибыл|выручк", question, re.I)):
        return ("Проверь отдельные аргументы в tool_arguments. organization_id и direction_id могут быть "
                "доступны независимо от allowed_filters. Используй только доступные параметры. "
                "Если показателя или отбора нет, оставь отказ или задай уточнение.")
    if intent.status != "needs_clarification" or not selected:
        return None
    if not re.search(r"дат[ауые]|период|месяц|тип график|тип диаграмм", intent.message, re.I):
        return None
    if not re.search(r"\b(?:прошл|предыдущ|текущ)\w*\s+месяц|\b(?:вчера|сегодня)\b", question, re.I):
        return None
    try:
        if len(resolve_period(question, today)) != 1:
            return None
    except DateClarification:
        return None
    return ("Календарь распознал относительную дату, скопируй её дословно. Для обычного графика "
            "одного итога подходит bar. Если другие параметры неясны, задай уточняющий вопрос.")


def terminal_message(status, message):
    """Сообщение без расчёта не должно содержать готовую сумму или ссылку модели."""
    if re.search(r"https?://|\x60\x60\x60|(?:\b(?:итог|сумма|ответ)\b\s*[:=–-]?\s*|[₽€$])\d|"
                 r"\d\s*(?:[₽€$]|(?:руб\w*|доллар\w*|евро|RUB|USD|EUR|ед\.?\s*уч[её]та)\b)", message, re.I):
        if status == "unsupported":
            return "Для этого запроса нет доступной методики расчёта."
        return "Уточните показатель, период и отборы для расчёта."
    return message
