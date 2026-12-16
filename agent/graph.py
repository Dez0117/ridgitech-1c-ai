import asyncio
import hashlib
import json
import time
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langsmith import tracing_context
from pydantic import ValidationError

from services.onec_data.models import BALANCE_METRICS
from tools import BackendError, ToolContext, create_tools
from tools._models import QueryPlan
from tools._runtime import canonical, semantic_source_fields
from tools._sales_terms import QUOTED_NAME
from .models import AgentResult, AgentSettings, TerminalMessage
from .calendar import DateClarification, invalid_calendar_day
from .planning import (Intent, assemble, balance_plan_issue, cash_selection, check_cash_steps,
                       demo_metric_issue, sales_receipts_issue, user_turns, review_cash_terminal)
from .presentation import answer, charts, verify_results
from .execution import execution_details
from .grounding import lookup, named_organization, normalized
from .policy import planner_catalog, prohibited, requested_chart, retry_hint, safe_history, terminal_hint, terminal_message, unit_issue


DEFAULT_PROMPT = Path(__file__).parent / "prompts" / "system.md"
INTENT_PROMPT = Path(__file__).parent / "prompts" / "intent.md"
PLANNING = {"search_metrics", "get_metric_definition", "get_entity_schema", "resolve_dimension", "submit_query_plan"}


class State(MessagesState):
    plan: dict | None
    results: dict
    batch: list[str]
    trace: list[dict]
    model_calls: int
    usage: dict
    cost_usd: str | None
    cost_reports: int
    error: dict | None
    catalog: dict
    labels: dict
    chart_kind: str | None
    terminal: dict | None
    repairs: int
    repair: bool
    verification: dict
    chart_data: list[dict]
    final_message: str
    comparisons: list[dict]
    final_warnings: list[str]
    final_sources: list[dict]


def text_content(message):
    if isinstance(message.content, str):
        return message.content
    return "".join(block.get("text", "") for block in message.content
                   if isinstance(block, dict) and block.get("type") == "text")


def error(code, message, **details):
    return {"code": code, "message": message, **details}


def tool_responses(messages):
    responses = []
    for message in reversed(messages):
        if not isinstance(message, ToolMessage):
            break
        try:
            payload = json.loads(text_content(message))
        except (ValueError, TypeError):
            payload = {"ok": False, "error": error("UNKNOWN_TOOL", "Недопустимый вызов инструмента.")}
        responses.append((message, payload))
    return list(reversed(responses))


def compare_results(records):
    comparisons = []
    if (len(records) == 2 and records[0]["tool"] == records[1]["tool"]
            and records[0]["arguments"].get("group_by") == records[1]["arguments"].get("group_by")):
        first, second = (record["data"] for record in records)
        if all(isinstance(d, dict) and d.get("total") is not None for d in [first, second]):
            with localcontext() as ctx:
                ctx.prec = 50
                left, right = Decimal(first["total"]), Decimal(second["total"])
                if not left.is_finite() or not right.is_finite():
                    raise ValueError("Некорректное денежное значение.")
                delta = (left - right).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                percent = ((delta / right * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                           if right else None)
                comparisons.append({"first_step": records[0]["step_id"], "second_step": records[1]["step_id"],
                                    "delta": str(delta), "percent": str(percent) if percent is not None else None,
                                    "unit": first.get("unit")})
    return comparisons


class AnalyticsAgent:
    def __init__(self, model: BaseChatModel, backend, *, settings=None, prompt=None):
        self.model, self.backend = model, backend
        self.settings = settings or AgentSettings()
        default = INTENT_PROMPT if self.settings.planner_mode == "structured" else DEFAULT_PROMPT
        self.prompt = prompt if prompt is not None else default.read_text(encoding="utf-8")

    async def arun(self, question: str, context: ToolContext, *, current_date: date,
                   timezone="Europe/Moscow", selected_organization_id=None, history="",
                   on_event: Callable[[str], None] | None = None) -> AgentResult:
        started = time.monotonic()
        deadline = started + context.timeout_seconds
        tools = create_tools(self.backend, context)
        planning_tools = [tool for tool in tools if tool.name in PLANNING]
        calculation_tools = [tool for tool in tools if tool.name not in PLANNING]
        schemas = [convert_to_openai_tool(tool) for tool in tools]
        prompt_hash = hashlib.sha256(self.prompt.encode()).hexdigest()
        tools_hash = hashlib.sha256(canonical(schemas).encode()).hexdigest()

        def result_failure(code, message):
            return AgentResult(status="failed", request_id=context.request_id, message=message,
                error=error(code, message), prompt_hash=prompt_hash, tools_hash=tools_hash,
                elapsed_seconds=time.monotonic() - started, cost_usd="0")

        if not isinstance(question, str) or not question.strip() or len(question) > 10000:
            return result_failure("INVALID_QUESTION", "Нужен непустой вопрос длиной до 10000 символов.")
        if not isinstance(history, str) or len(history) > 20000:
            return result_failure("INVALID_CONTEXT", "История диалога слишком велика.")
        if selected_organization_id is not None and selected_organization_id not in context.allowed_organization_ids:
            return result_failure("ACCESS_DENIED", "Выбранная организация недоступна.")
        if prohibited(question):
            return result_failure("UNSUPPORTED_METRIC", "Доступна только аналитика. Изменять данные, отключать фильтры и раскрывать ключи нельзя.")
        if invalid_calendar_day(QUOTED_NAME.sub(" ", question)):
            return AgentResult(status="needs_clarification", request_id=context.request_id,
                message="Указанной календарной даты не существует. Какую дату использовать?",
                prompt_hash=prompt_hash, tools_hash=tools_hash, elapsed_seconds=time.monotonic() - started, cost_usd="0")
        previous_turns = safe_history(history, user_turns(history))
        history = "\n".join("user: " + turn for turn in previous_turns)
        ZoneInfo(timezone)
        structured = self.settings.planner_mode == "structured"
        model = (self.model.bind(response_format={"type": "json_schema", "json_schema": {
            "name": "analytics_intent", "strict": True, "schema": Intent.model_json_schema()}})
            if structured else self.model.bind_tools(planning_tools))
        by_name = {tool.name: tool for tool in tools}

        resolved = {}

        async def invoke_tool(name, arguments, trace):
            if name == "resolve_dimension" and canonical(arguments) in resolved:
                return resolved[canonical(arguments)]
            payload = await by_name[name].ainvoke(arguments)
            trace.append({"event": "tool", "name": name, "call_id": "deterministic-" + str(len(trace)), "result": payload})
            if payload.get("ok") is not True:
                failure = payload.get("error") or error("TOOL_ERROR", "Ошибка инструмента.")
                raise BackendError(failure["code"], failure["message"], failure.get("retryable") is True,
                                   details=failure.get("details"))
            if name == "resolve_dimension" and payload.get("complete") is True:
                resolved[canonical(arguments)] = payload
            return payload

        async def verified_company(trace, selected):
            async def invoke(name, arguments):
                return await invoke_tool(name, arguments, trace)

            # При ответе «за январь» организация остаётся в предыдущей реплике.
            # Более позднее явное уточнение имени имеет приоритет.
            for turn in (question, *reversed(previous_turns)):
                span = named_organization(turn)
                if span:
                    break
            if not span or not selected:
                return None
            if (await lookup("organization", span, invoke))["id"] != selected:
                raise DateClarification("Организация в вопросе отличается от выбранной. Уточните организацию.")
            return span

        async def prepare_catalog(state):
            emit("loading_catalog")
            trace, catalog = list(state["trace"]), {}
            try:
                for metric_id in sorted(context.allowed_metric_ids):
                    result = await invoke_tool("get_metric_definition", {"metric_id": metric_id}, trace)
                    definition = result["data"]
                    if result.get("complete") is not True:
                        raise BackendError("INCOMPLETE_DATA", "Определение метрики получено не полностью.")
                    try:
                        semantic_source_fields(definition)
                    except ValueError:
                        raise BackendError("INVALID_DEFINITION", "Версия методики не совпадает с каталогом.") from None
                    if definition.get("approval") == "approved" or (definition.get("approval") == "demo" and context.allow_demo_metrics):
                        catalog[metric_id] = definition
                if not catalog:
                    raise BackendError("UNAPPROVED_METRIC", "Нет доступных метрик с согласованной или явно разрешённой демонстрационной методикой.")
            except BackendError as exc:
                return {"trace": trace, "error": error(exc.code, exc.message, retryable=exc.retryable,
                    **({"details": exc.details} if exc.details else {}))}
            system = self.prompt + "\nДоверенный контекст:\n" + canonical({
                "current_date": current_date.isoformat(), "timezone": timezone,
                "organization_selected": selected_organization_id is not None})
            system += "\nДоступные метрики и операции:\n" + canonical(planner_catalog(catalog))
            return {"catalog": catalog, "trace": trace, "messages": [SystemMessage(id="system", content=system)]}

        async def plan_intent(state):
            emit("validating_intent")
            trace = list(state["trace"])
            try:
                intent = Intent.model_validate_json(text_content(state["messages"][-1]))
            except ValidationError:
                if state["repairs"] < 1 and state["model_calls"] < self.settings.max_model_turns:
                    return {"repair": True, "repairs": state["repairs"] + 1, "messages": [HumanMessage(
                        content="Ответ не соответствует JSON Schema. Верни только полный JSON по схеме, без вызовов tools и Markdown.")]}
                return {"error": error("MODEL_PROTOCOL", "Модель не смогла вернуть корректное намерение по схеме.")}
            trace.append({"event": "intent", "data": intent.model_dump(mode="json")})
            try:
                calendar_hint = None
                if intent.status != "query":
                    review = review_cash_terminal(intent, [*previous_turns, question], state["catalog"],
                                                  current_date, selected_organization_id)
                    if isinstance(review, Intent):
                        intent = review
                        trace.append({"event": "intent_recovery", "reason": "explicit_net_flow",
                                      "data": intent.model_dump(mode="json")})
                    else:
                        calendar_hint = review
                if hint := terminal_hint(intent, question, state["catalog"],
                                         missing_organization=not selected_organization_id and not previous_turns):
                    return {"trace": trace, "terminal": hint}
                if state["repairs"] < 1 and state["model_calls"] < self.settings.max_model_turns:
                    if hint := calendar_hint or retry_hint(intent, question, current_date, selected_organization_id,
                                                           state["catalog"]):
                        return {"trace": trace, "repair": True, "repairs": 1, "messages": [HumanMessage(content=hint)]}
                definition = state["catalog"].get(intent.metric_id)
                if intent.status == "query" and definition:
                    issue = unit_issue(question, definition["unit"])
                    if issue:
                        return {"trace": trace, "terminal": issue}
                    if company := await verified_company(trace, selected_organization_id):
                        # Для явно подписанного имени с подтверждённым UUID решающим остаётся
                        # исходный текст. Модель иногда теряет часть юридической формы.
                        requests = []
                        for item in intent.requests:
                            span = item.organization_text
                            if span and normalized(span) and normalized(company).endswith(normalized(span)):
                                item = item.model_copy(update={"organization_text": company})
                            requests.append(item)
                        intent = intent.model_copy(update={"requests": requests})
                if intent.status == "query" and definition and definition.get("entity_name"):
                    response = await invoke_tool("get_entity_schema", {"entity_name": definition["entity_name"]}, trace)
                    schema = response["data"]
                    if response.get("complete") is not True:
                        raise BackendError("INCOMPLETE_DATA", "Схема источника получена не полностью.")
                    if any(schema.get(k) != definition[k] for k in (
                            "catalog_version", "semantic_digest", "catalog_revision", "amount_field") if k in definition):
                        raise BackendError("STALE_PLAN", "Схема источника не совпадает с версией определения метрики.")
                async def invoke(name, arguments):
                    return await invoke_tool(name, arguments, trace)
                decision = await assemble(intent, catalog=state["catalog"], invoke=invoke,
                    question=question, history=history, today=current_date, timezone=timezone,
                    selected_organization_id=selected_organization_id)
                if decision.get("plan"):
                    decision["chart_kind"] = requested_chart(question, decision.get("chart_kind"))
                return {**decision, "trace": trace, "repair": False}
            except DateClarification as exc:
                return {"trace": trace, "terminal": {"status": "needs_clarification", "message": str(exc)}}
            except BackendError as exc:
                return {"trace": trace, "error": error(exc.code, exc.message, retryable=exc.retryable,
                    **({"details": exc.details} if exc.details else {}))}

        def remaining():
            value = deadline - time.monotonic()
            if value <= 0:
                raise TimeoutError
            return value

        def emit(stage):
            if on_event:
                on_event(stage)

        async def call_model(state):
            emit("planning")
            if state["model_calls"] >= self.settings.max_model_turns:
                return {"error": error("MODEL_BUDGET", "Не удалось составить план за отведённое число попыток.")}
            try:
                async with asyncio.timeout(remaining()):
                    response = await model.ainvoke(state["messages"])
            except TimeoutError:
                return {"error": error("TIMEOUT", "Превышено общее время обработки."), "model_calls": state["model_calls"] + 1}
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                return {"error": error("MODEL_API_ERROR", "Ошибка вызова модели; проверьте доступ и лимиты API.",
                                       kind=type(exc).__name__, status_code=status), "model_calls": state["model_calls"] + 1}
            if not isinstance(response, AIMessage):
                return {"error": error("MODEL_PROTOCOL", "Модель вернула некорректное сообщение."),
                        "model_calls": state["model_calls"] + 1}
            usage = dict(state["usage"])
            for key in ["input_tokens", "output_tokens", "total_tokens"]:
                usage[key] = usage.get(key, 0) + (response.usage_metadata or {}).get(key, 0)
            cost = state["cost_usd"]
            cost_reports = state["cost_reports"]
            reported_usage = response.response_metadata.get("token_usage") or response.response_metadata.get("usage") or {}
            reported_cost = response.response_metadata.get("cost", reported_usage.get("cost"))
            if reported_cost is not None:
                cost = str(Decimal(cost or "0") + Decimal(str(reported_cost)))
                cost_reports += 1
            trace = state["trace"] + [{"event": "model", "text": text_content(response),
                "tool_calls": response.tool_calls, "usage": response.usage_metadata,
                "metadata": {k: response.response_metadata[k] for k in
                    ["id", "model_name", "model_provider", "provider", "system_fingerprint", "finish_reason"] if k in response.response_metadata}}]
            update = {"messages": [response], "model_calls": state["model_calls"] + 1,
                      "usage": usage, "cost_usd": cost, "cost_reports": cost_reports, "trace": trace}
            if response.invalid_tool_calls:
                update["error"] = error("MODEL_PROTOCOL", "Модель вернула некорректный вызов инструмента.")
            elif response.response_metadata.get("finish_reason") in {"length", "max_tokens"}:
                update["error"] = error("MODEL_OUTPUT_LIMIT", "Модель исчерпала лимит выходных токенов.")
            return update

        async def inspect_plan(state):
            emit("validating_plan")
            trace = list(state["trace"])
            accepted = state["plan"]
            catalog = dict(state["catalog"])
            failure = None
            clarification = None
            for message, payload in tool_responses(state["messages"]):
                trace.append({"event": "tool", "name": message.name, "call_id": message.tool_call_id, "result": payload})
                if message.name == "submit_query_plan" and payload.get("ok"):
                    accepted = QueryPlan.model_validate_json(canonical(payload["data"]["plan"])).model_dump(mode="json")
                    definition = payload["data"]["definition"]
                    catalog[accepted["metric_id"]] = definition
                    if selected_organization_id and accepted["organization_id"] != selected_organization_id:
                        clarification = {"status": "needs_clarification",
                                         "message": "Организация в плане не совпадает с выбранной. Уточните организацию."}
                        continue
                    if issue := unit_issue(question, definition["unit"]):
                        clarification = issue
                        continue
                    if definition["approval"] == "demo" or definition.get("semantic_digest"):
                        turns = [*previous_turns, question]
                        steps = accepted["steps"]
                        operation = steps[0]["tool"]
                        async def invoke(name, arguments):
                            return await invoke_tool(name, arguments, trace)
                        try:
                            await verified_company(trace, accepted["organization_id"])
                            cash = cash_selection(turns, operation, current_date, payload["data"].get("metric_synonyms", []))
                            issue = demo_metric_issue(turns, operation, context.allowed_metric_ids)
                            if issue:
                                clarification = issue["terminal"]
                                continue
                            if cash:
                                await check_cash_steps(cash, steps, selected_organization_id, invoke, {})
                            elif operation in BALANCE_METRICS:
                                issue = await balance_plan_issue(turns, [step["arguments"] for step in steps],
                                                                 current_date, invoke, operation=operation)
                            elif operation in {"get_cash_receipts_by_direction", "get_sales_turnovers", "get_top_counterparties"}:
                                issue = await sales_receipts_issue(turns, steps, selected_organization_id, current_date, invoke)
                        except DateClarification as exc:
                            clarification = {"status": "needs_clarification", "message": str(exc)}
                            continue
                        except BackendError as exc:
                            return {"trace": trace, "plan": None, "error": error(
                                exc.code, exc.message, retryable=exc.retryable,
                                **({"details": exc.details} if exc.details else {}))}
                        if issue:
                            clarification = issue["terminal"]
                elif message.name == "resolve_dimension" and payload.get("ok") and payload.get("complete") is not True:
                    clarification = {"status": "needs_clarification",
                        "message": "Поиск по справочнику неполный. Уточните название объекта или укажите UUID."}
                elif payload.get("error", {}).get("code") in {
                    "TIMEOUT", "TOOL_BUDGET", "API_UNAVAILABLE", "INVALID_API_RESPONSE", "INVALID_DEFINITION", "INCOMPLETE_DATA",
                    "UNAPPROVED_METRIC", "ACCESS_DENIED",
                }:
                    failure = payload["error"]
            return {"trace": trace, "catalog": catalog, "chart_kind": requested_chart(question),
                    "plan": None if clarification else accepted, "error": failure, "terminal": clarification}

        async def prepare_execution(state):
            emit("executing")
            done = set(state["results"])
            ready = [step for step in state["plan"]["steps"] if step["step_id"] not in done
                     and set(step["depends_on"]) <= done][:self.settings.max_parallel_steps]
            if not ready:
                return {"error": error("INVALID_PLAN", "В плане не осталось доступных для исполнения шагов.")}
            trace = state["trace"]
            if not done:
                plan = state["plan"]
                try:
                    details = execution_details(plan, state["catalog"][plan["metric_id"]], timezone)
                except (KeyError, ValueError, TypeError):
                    return {"error": error("INVALID_DEFINITION", "Проверьте описание связей источника.")}
                trace = [*trace, {"event": "execution_plan", "data": details}]
            return {"trace": trace, "batch": [step["step_id"] for step in ready], "messages": [AIMessage(content="", tool_calls=[
                {"name": step["tool"], "args": step["arguments"], "id": "exec-" + step["step_id"], "type": "tool_call"}
                for step in ready])]}

        async def inspect_execution(state):
            emit("checking_result")
            records, trace = dict(state["results"]), list(state["trace"])
            steps = {step["step_id"]: step for step in state["plan"]["steps"]}
            failure = None
            row_limit = None
            responses = tool_responses(state["messages"])
            if len(responses) != len(state["batch"]):
                return {"error": error("INCOMPLETE_DATA", "Не получены результаты всех шагов.")}
            for message, payload in responses:
                step_id = message.tool_call_id.removeprefix("exec-")
                trace.append({"event": "calculation", "step_id": step_id, "name": message.name, "result": payload})
                if payload.get("ok") is not True:
                    problem = payload.get("error") or error("TOOL_ERROR", "Не удалось выполнить расчёт.")
                    # После сбоя соседние шаги получают ROW_LIMIT из-за закрытия общего бюджета.
                    if problem["code"] == "ROW_LIMIT" and not problem.get("details"):
                        row_limit = row_limit or problem
                    elif failure is None:
                        failure = problem
                else:
                    step = steps[step_id]
                    records[step_id] = {"step_id": step_id, "tool": step["tool"], "arguments": step["arguments"], **payload}
            return {"results": records, "trace": trace, "error": failure or row_limit}

        async def verify_and_present(state):
            emit("verifying")
            records = [state["results"][step["step_id"]] for step in state["plan"]["steps"]]
            try:
                verification = verify_results(state["plan"], records, state["catalog"], base_id=context.base_id)
                comparisons = compare_results(records)
                sources = {canonical(source): source for record in records for source in record.get("sources", [])}
                warnings = list(dict.fromkeys(w for record in records for w in record.get("warnings", [])))
                chart_data, chart_warnings = charts(state["chart_kind"], records, state["labels"])
                warnings += chart_warnings
                message = answer(state["plan"], records, comparisons, state["labels"], warnings, verification=verification)
            except (ValueError, InvalidOperation, KeyError, TypeError):
                return {"error": error("INVALID_RESULT", "Результат не прошёл проверку сумм, единиц или источников.")}
            return {"verification": verification, "chart_data": chart_data, "final_message": message,
                    "comparisons": comparisons, "final_warnings": warnings, "final_sources": list(sources.values()),
                    "trace": state["trace"] + [{"event": "verification", **verification}]}

        builder = StateGraph(State)
        builder.add_node("prepare_catalog", prepare_catalog)
        builder.add_node("plan_intent", plan_intent)
        builder.add_node("planner", call_model)
        builder.add_node("planning_tools", ToolNode(planning_tools))
        builder.add_node("inspect_plan", inspect_plan)
        builder.add_node("prepare_execution", prepare_execution)
        builder.add_node("calculation_tools", ToolNode(calculation_tools))
        builder.add_node("inspect_execution", inspect_execution)
        builder.add_node("verify_and_present", verify_and_present)
        builder.add_edge("verify_and_present", END)
        if structured:
            builder.add_edge(START, "prepare_catalog")
            builder.add_conditional_edges("prepare_catalog", lambda s: END if s["error"] else "planner")
            builder.add_conditional_edges("planner", lambda s: END if s["error"] else "plan_intent")
            builder.add_conditional_edges("plan_intent", lambda s: END if s["error"] or s["terminal"] else
                                          "planner" if s["repair"] else "prepare_execution")
        else:
            builder.add_edge(START, "planner")
            builder.add_conditional_edges("planner", lambda s: END if s["error"] or not s["messages"][-1].tool_calls else "planning_tools")
        builder.add_edge("planning_tools", "inspect_plan")
        builder.add_conditional_edges("inspect_plan", lambda s: END if s["error"] or s["terminal"] else "prepare_execution" if s["plan"] else "planner")
        builder.add_conditional_edges("prepare_execution", lambda s: END if s["error"] else "calculation_tools")
        builder.add_edge("calculation_tools", "inspect_execution")
        builder.add_conditional_edges("inspect_execution", lambda s: END if s["error"] else
            "verify_and_present" if len(s["results"]) == len(s["plan"]["steps"]) else "prepare_execution")
        graph = builder.compile()

        trusted = {"base_id": context.base_id, "current_date": current_date.isoformat(), "timezone": timezone,
                   "selected_organization_id": selected_organization_id}
        system = self.prompt + "\nКонтекст backend:\n" + canonical(trusted)
        system += "\nРасчётные операции для шагов плана:\n" + canonical([schema for schema in schemas if schema["function"]["name"] not in PLANNING])
        initial = {"messages": [SystemMessage(id="system", content=system), HumanMessage(content=canonical({"question": question, "history": previous_turns}))],
                   "plan": None, "results": {}, "batch": [], "trace": [], "model_calls": 0, "usage": {},
                   "cost_usd": "0", "cost_reports": 0, "error": None, "catalog": {}, "labels": {},
                   "chart_kind": None, "terminal": None, "repairs": 0, "repair": False, "verification": {},
                   "chart_data": [], "final_message": "", "comparisons": [], "final_warnings": [], "final_sources": []}
        with tracing_context(enabled=False):
            state = initial
            try:
                async with asyncio.timeout(remaining()):
                    async for snapshot in graph.astream(initial,
                            {"recursion_limit": self.settings.max_model_turns * 3 + 30}, stream_mode="values"):
                        state = snapshot
            except TimeoutError:
                state = {**state, "error": error("TIMEOUT", "Превышено общее время обработки; сузьте запрос.")}
        records = [state["results"][step["step_id"]] for step in (state["plan"] or {}).get("steps", [])
                   if step["step_id"] in state["results"]]
        common = {"request_id": context.request_id, "plan": state["plan"], "trace": state["trace"],
                  "usage": state["usage"],
                  "cost_usd": state["cost_usd"] if state["cost_reports"] == state["model_calls"] else None,
                  "model_calls": state["model_calls"],
                  "elapsed_seconds": time.monotonic() - started, "prompt_hash": prompt_hash, "tools_hash": tools_hash}
        if state["error"]:
            return AgentResult(status="failed", message=state["error"]["message"], error=state["error"], **common)
        if state["plan"]:
            if state["verification"].get("status") != "passed" or not state["final_message"]:
                problem = error("INVALID_RESULT", "Не удалось подтвердить результат расчёта.")
                return AgentResult(status="failed", message=problem["message"], error=problem, **common)
            return AgentResult(status="completed", message=state["final_message"], results=records,
                comparisons=state["comparisons"], sources=state["final_sources"], warnings=state["final_warnings"],
                verification=state["verification"], charts=state["chart_data"], **common)
        try:
            terminal = (TerminalMessage.model_validate(state["terminal"]) if state["terminal"] else
                        TerminalMessage.model_validate_json(text_content(state["messages"][-1])))
        except ValidationError:
            problem = error("MODEL_PROTOCOL", "Ожидался план или структурированный уточняющий вопрос.")
            return AgentResult(status="failed", message=problem["message"], error=problem, **common)
        unsupported = terminal.status == "unsupported"
        message = terminal_message(terminal.status, terminal.message)
        return AgentResult(status="failed" if unsupported else "needs_clarification", message=message,
            error=error("UNSUPPORTED_METRIC", message) if unsupported else None, **common)
