"""Ground model-extracted spans, resolve catalog IDs, and assemble a bounded plan."""
import re
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from tools import BackendError
from .calendar import DateClarification, monthly, resolve_period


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
    operation: Literal["get_sales_turnovers", "get_top_counterparties", "get_cash_receipts_by_direction", "get_customer_balances"] | None
    requests: list[Request] = Field(max_length=8)
    group_by: list[str] = Field(max_length=3)
    limit: int | None
    time_grain: Literal["none", "month"]
    chart: Literal["bar", "line"] | None
    currency: str | None


def normalized(text):
    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def user_history(history):
    """Only user turns can establish parameters; assistant claims are not evidence."""
    lines = history.splitlines()
    labelled = any(re.match(r"^(?:user|assistant|пользователь|ассистент):", line.strip(), re.I) for line in lines)
    if not labelled:
        return history
    accepted, user_turn = [], False
    for line in lines:
        marker = re.match(r"^(user|assistant|пользователь|ассистент):\s*(.*)", line.strip(), re.I)
        if marker:
            user_turn = marker[1].casefold() in {"user", "пользователь"}
            line = marker[2]
        if user_turn:
            accepted.append(line)
    return "\n".join(accepted)


def terminal(message, status="needs_clarification"):
    return {"terminal": {"status": status, "message": message}}


def grounded(span, evidence):
    return bool(span and len(span) <= 500 and normalized(span) in normalized(evidence))


async def assemble(intent, *, catalog, invoke, question, history, today, timezone, selected_organization_id):
    if intent.status != "query":
        return terminal(intent.message or "Уточните вопрос.", intent.status)
    definition = catalog.get(intent.metric_id)
    if not definition or intent.operation not in definition.get("supported_tools", []):
        return terminal("Запрошенный показатель пока не подключён к выбранному источнику данных.", "unsupported")
    if re.search(r"кругов\w*\s+(?:диаграм|график)", question, re.I):
        return terminal("Сейчас доступны линейные и столбчатые диаграммы. Какой график выбрать?")
    if intent.currency and normalized(intent.currency) != normalized(definition.get("unit", "")):
        return terminal("Валюта источника не подтверждена или отличается от запрошенной. Доступны значения в "
                        + definition.get("unit", "единицах источника") + ". Уточните требуемую валюту.")
    if not set(intent.group_by) <= set(definition.get("allowed_group_by", [])):
        return terminal("Запрошенный разрез пока не поддерживается определением этой метрики.", "unsupported")
    if not intent.requests:
        return terminal("Уточните параметры запроса.")
    evidence = user_history(history) + "\n" + question
    explicit_periods = None
    date_hint = re.search(r"20\d{2}|\d{1,2}\.\d{1,2}|январ|феврал|март|апрел|июн|июл|август|сентябр|октябр|ноябр|декабр|квартал|месяц|сегодня|вчера|последн\w*\s+\d+", question, re.I)
    if date_hint:
        try:
            explicit_periods = resolve_period(question, today)
        except DateClarification as exc:
            return terminal(str(exc))
    labels = {"organization": {}, "direction": {}, "counterparty": {}}
    resolved = {}

    async def resolve(kind, span):
        key = (kind, span)
        if key in resolved:
            return resolved[key]
        if not grounded(span, evidence):
            raise DateClarification({"organization": "Уточните организацию.", "direction": "Уточните направление деятельности.",
                                     "counterparty": "Уточните контрагента."}[kind])
        result = await invoke("resolve_dimension", {"dimension": kind, "query": span})
        candidates = result["data"]
        if not isinstance(candidates, list):
            raise BackendError("INVALID_API_RESPONSE", "Некорректный ответ справочника.")
        if not candidates:
            words = [word for word in normalized(span).split() if len(word) >= 4 and word not in {"организация", "направление"}]
            if words:
                result = await invoke("resolve_dimension", {"dimension": kind, "query": max(words, key=len)[:4]})
                candidates = result["data"]
                exact = [row for row in candidates if normalized(row["name"]).removeprefix("ооо ") == normalized(span).removeprefix("ооо ")]
                if len(exact) == 1:
                    candidates = exact
        if len(candidates) != 1:
            topic = {"organization": "организацию", "direction": "направление деятельности", "counterparty": "контрагента"}[kind]
            options = ", ".join(row.get("name", "") for row in candidates[:5])
            raise DateClarification("Уточните " + topic + (": найдено несколько вариантов - " + options + "." if candidates else ": объект не найден."))
        row = candidates[0]
        labels[kind][row["id"]] = row["name"]
        resolved[key] = row["id"]
        return row["id"]

    steps = []
    organization = selected_organization_id
    try:
        for request in intent.requests:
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
                lookup = await invoke("resolve_dimension", {"dimension": "organization", "query": organization})
                known = [row for row in lookup["data"] if row.get("id") == organization]
                if known:
                    labels["organization"][organization] = known[0]["name"]
            args = {"metric_id": intent.metric_id, "organization_id": organization}
            if intent.operation == "get_cash_receipts_by_direction":
                if not request.direction_text:
                    return terminal("По какому направлению деятельности нужно посчитать поступления?")
                args["direction_id"] = await resolve("direction", request.direction_text)
            elif request.direction_text:
                if "direction_id" not in definition.get("allowed_filters", []):
                    return terminal("Фильтр по направлению для этой метрики пока не подключён.", "unsupported")
                args["filters"] = {"direction_id": await resolve("direction", request.direction_text)}
            if request.counterparty_text:
                counterparty = await resolve("counterparty", request.counterparty_text)
                if intent.operation == "get_customer_balances":
                    args["counterparty_ids"] = [counterparty]
                elif "counterparty_id" in definition.get("allowed_filters", []):
                    args.setdefault("filters", {})["counterparty_id"] = counterparty
                else:
                    return terminal("Фильтр по контрагенту пока не поддерживается этой метрикой.", "unsupported")
            if intent.operation in {"get_sales_turnovers", "get_customer_balances"}:
                args["group_by"] = intent.group_by
            if intent.operation == "get_top_counterparties":
                args["limit"] = intent.limit if intent.limit is not None else 5
            if definition["time_kind"] == "as_of":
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
                if not grounded(request.period_text, evidence) and not explicit_periods:
                    return terminal("За какой период нужно выполнить расчёт?")
                periods = (resolve_period(request.period_text, today) if grounded(request.period_text, evidence)
                           else explicit_periods)
                if explicit_periods:
                    if len(intent.requests) == 1 or len(explicit_periods) == 1:
                        periods = explicit_periods
                    elif any(period not in explicit_periods for period in periods):
                        return terminal("Уточните периоды сравнения: параметры не соответствуют датам вопроса.")
                monthly_in_question = re.search(r"по\s+(?:каждому\s+)?месяц|помесяч", question, re.I)
                if intent.time_grain == "month" or monthly_in_question:
                    if not re.search(r"по\s+(?:каждому\s+)?месяц|помесяч", evidence, re.I):
                        return terminal("Уточните, нужна ли разбивка по месяцам.")
                    periods = [piece for period in periods for piece in monthly(period)]
                variants = [{**args, "period": period} for period in periods]
            for arguments in variants:
                if any(step["arguments"] == arguments for step in steps):
                    continue
                steps.append({"step_id": f"step_{len(steps)+1}", "tool": intent.operation, "arguments": arguments})
        if len(steps) > 8:
            return terminal("Сузьте период или число сравнений: допускается до восьми расчётных шагов.")
    except DateClarification as exc:
        return terminal(str(exc))
    plan = {"metric_id": intent.metric_id, "organization_id": organization,
            "semantic_version": definition["semantic_version"], "catalog_version": definition["catalog_version"], "steps": steps}
    accepted = await invoke("submit_query_plan", {"plan": plan})
    return {"plan": accepted["data"]["plan"], "labels": labels, "chart_kind": intent.chart}
