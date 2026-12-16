# Инструменты и устройство агента 1С

Агент отвечает на вопросы о продажах, движении денег и взаиморасчётах. Есть семь
показателей и восемь расчётных операций. Рейтинг и обороты используют одну
методику продаж. Ещё пять инструментов нужны для подготовки плана.

## Как выполняется запрос

```mermaid
flowchart TD
    A["Backend · вопрос, история, права, организация, дата"] --> B["LangGraph · проверка запроса и контекста"]
    B --> C["Каталог доступных метрик"]
    C --> D["Qwen · JSON по схеме Intent"]
    D --> E["Python · календарь, имена, отборы и границы доступа"]
    E -->|Уточнение или отказ| X["Статус и сообщение в чат"]
    E -->|Одна попытка исправления| D
    E --> F["submit_query_plan · проверка методики, версий и шагов"]
    F --> G["ToolNode · расчёты по принятому плану"]
    G --> H["API данных · чтение 1С через OData GET"]
    H --> I["Сверка источников, единиц, объёмов и итогов"]
    I -->|Проверка пройдена| J["Ответ · таблица, пояснение, график по запросу"]
    I -->|Ошибка| K["Ошибка без выдачи результата"]
```

[Исходная схема](architecture.png) показывает целевую архитектуру. Диаграмма выше
описывает работающий путь `structured`. Стек агента - Python 3.12, LangGraph,
LangChain, Pydantic и HTTPX. В прогонах используется Qwen через OpenRouter.
Развёртывание локальной модели вынесено за рамки этого этапа.

1. Backend передаёт `ToolContext`, текущую дату, вопрос и историю. В режиме
   `structured` модель видит вопрос, реплики пользователя, дату, часовую зону,
   признак выбранной организации и краткий каталог. Текст самого вопроса может
   содержать названия и другие данные, это нужно учитывать при выборе провайдера.
2. Модель предлагает намерение по [схеме](../../agent/planning.py) и копирует
   фрагменты запроса. Python определяет даты, проверяет отборы и находит ID в
   разрешённых справочниках. SQL и URL для чтения 1С агент не генерирует.
3. При неоднозначности агент возвращает `needs_clarification`. Новое сообщение
   запускает граф с обновлённой историей. Состояние исполнения хранится в пределах
   запроса. Повторный запуск с контрольной точки в PostgreSQL не реализован.
4. После проверки плана `ToolNode` вызывает только разрешённые расчёты. Сервис
   данных читает OData, выполняет пагинацию, связи и точные денежные расчёты.
5. [Проверка результата](../../agent/presentation.py) обязательна также в режиме
   `tools`, где модель вызывает подготовительные инструменты и подаёт план сама.
   Этот режим используется для проверки совместимости и передаёт модели более
   подробный контекст каталога и результаты поиска в справочниках.
6. Текст, таблица, разница и точки графика формируются кодом. В разделе
   «Как посчитано» видны методика, источник, число строк и использованные связи.
   [Замеры и ограничения](quality-v3.md) приведены отдельно.

## Общий контракт

Имена ниже - интерфейсы агента. Адаптер связывает их с методами API данных.
Для каждого инструмента предусмотрены Markdown-инструкция, JSON Schema аргументов
и обработчик LangChain. База, права, учётные данные, лимиты и deadline
поступают из доверенного контекста backend.

Успешный ответ содержит `ok`, `data`, `sources`, `warnings` и `stats`.
Для числовых результатов указываются единица, период/момент, организация,
фактические фильтры, версия определения и время получения данных.
Деньги передаются десятичными строками. Ошибка содержит `code`, `message`
и признак возможности повтора.

## Подключение Python-tools

```python
from tools import ToolContext, create_tools

context = ToolContext(
    request_id=request_id,
    base_id=base_id,
    allowed_metric_ids=frozenset(metric_ids),
    allowed_organization_ids=frozenset(organization_ids),
    allowed_entity_names=frozenset(entity_names),
)
agent_tools = create_tools(analytics_backend, context)

# Пример вызова подготовительного инструмента
search = next(tool for tool in agent_tools if tool.name == "search_metrics")
result = await search.ainvoke({"query": "обороты продаж"})
```

Набор создаётся на каждый запрос. Клиент `analytics_backend` реализует
[AnalyticsBackend.call](../../tools/_runtime.py): принимает логическое имя операции,
аргументы, доверенный `ToolContext` и оставшееся время. Его адаптер связывает имена
с HTTP-методами API данных и возвращает `BackendResult` либо безопасный `BackendError`.
Доступы применяются и на стороне API. Для денежных значений сохраняются строки decimal.

`BackendResult` содержит `data`, `sources`, `warnings`, `stats`, `complete`.
Расчётный результат принимается при `complete=True` и непустых `sources`.
Подготовительные вызовы возвращают в `data` список кандидатов либо описание объекта.

Определение метрики в `data` содержит `metric_id`, `entity_name`, `unit`, `approval`, `semantic_version`,
`catalog_version`, `supported_tools`, `time_kind` (`period` или `as_of`),
`allowed_group_by`, `allowed_filters` и `required_filters`. API применяет обязательные
фильтры из определения независимо от переданных пользователем фильтров.

В режиме `onec` [справочник 1С](../data/onec.md#справочник-показателей-и-источников)
добавляет `amount_field`, `dimensions`, `relationships`, `catalog_revision` и `semantic_digest`.
Значение `catalog_version` передаётся в план целиком. Адаптер сам берёт его из принятого плана
и передаёт в поле `expected_catalog_version` запроса на расчёт. При `STALE_PLAN` запросите
определение заново и соберите новый план. Результаты с разными версиями объединять нельзя.

Период передаётся как `{"start": "2025-01-01", "end_exclusive": "2025-02-01"}`.
Момент `as_of` - ISO datetime с явной временной зоной. `limit` рейтинга - от 1 до 100.
Чужие поля, включая URL, базу и изменения прав, отклоняются схемой.

План содержит версии, метрику, организацию и до 8 шагов с конкретными аргументами.
`depends_on` задаёт порядок. Ссылки на ещё не полученные значения вместо аргументов
в этот контракт не входят. Проверяются циклы, повторные шаги, права и возможности метрики.
Расчёт допускается только с аргументами принятого шага.

Повтор принятого плана возвращает прежний ID. В пределах одного запроса повторные
вызовы шага используют сохранённый результат. В событии `execution_plan` остаются
параметры, поле суммы, группировки, связи из каталога, ограничения и сортировка.
Фактические связи и объём данных приходят с результатом каждого шага. Повторы
между разными процессами или после перезапуска графа этот механизм не покрывает.

## Отдельные файлы tools

| Tool | Инструкция | Python-обработчик |
|---|---|---|
| `search_metrics` | [search_metrics.md](../../tools/search_metrics.md) | [search_metrics.py](../../tools/search_metrics.py) |
| `get_metric_definition` | [get_metric_definition.md](../../tools/get_metric_definition.md) | [get_metric_definition.py](../../tools/get_metric_definition.py) |
| `get_entity_schema` | [get_entity_schema.md](../../tools/get_entity_schema.md) | [get_entity_schema.py](../../tools/get_entity_schema.py) |
| `resolve_dimension` | [resolve_dimension.md](../../tools/resolve_dimension.md) | [resolve_dimension.py](../../tools/resolve_dimension.py) |
| `submit_query_plan` | [submit_query_plan.md](../../tools/submit_query_plan.md) | [submit_query_plan.py](../../tools/submit_query_plan.py) |
| `get_sales_turnovers` | [get_sales_turnovers.md](../../tools/get_sales_turnovers.md) | [get_sales_turnovers.py](../../tools/get_sales_turnovers.py) |
| `get_top_counterparties` | [get_top_counterparties.md](../../tools/get_top_counterparties.md) | [get_top_counterparties.py](../../tools/get_top_counterparties.py) |
| `get_cash_receipts_by_direction` | [get_cash_receipts_by_direction.md](../../tools/get_cash_receipts_by_direction.md) | [get_cash_receipts_by_direction.py](../../tools/get_cash_receipts_by_direction.py) |
| `get_cash_outflows` | [get_cash_outflows.md](../../tools/get_cash_outflows.md) | [get_cash_outflows.py](../../tools/get_cash_outflows.py) |
| `get_net_cash_flow` | [get_net_cash_flow.md](../../tools/get_net_cash_flow.md) | [get_net_cash_flow.py](../../tools/get_net_cash_flow.py) |
| `get_cash_balance` | [get_cash_balance.md](../../tools/get_cash_balance.md) | [get_cash_balance.py](../../tools/get_cash_balance.py) |
| `get_customer_balances` | [get_customer_balances.md](../../tools/get_customer_balances.md) | [get_customer_balances.py](../../tools/get_customer_balances.py) |
| `get_supplier_balances` | [get_supplier_balances.md](../../tools/get_supplier_balances.md) | [get_supplier_balances.py](../../tools/get_supplier_balances.py) |

Для долга покупателей перед организацией выбирают `get_customer_balances`.
Для долга организации перед поставщиками выбирают `get_supplier_balances`.
Аргументы среза у них одинаковые, но у каждой операции своё определение метрики
и свой регистр 1С. При неоднозначном вопросе агент уточняет, кто кому должен.

## Правила исполнения

- Для каждого запроса создаётся новый набор инструментов. Успешный полный поиск
  по справочнику кешируется только на время этого запроса. Короткий префикс помогает
  найти кандидатов, после чего требуется единственное совпадение полного имени,
  допустимой падежной формы, синонима или ID.
- Относительные даты разрешаются по времени backend. Для оборота важны обе границы
  интервала. Остатки запрашиваются на начало дня по Москве. Конец дня соответствует
  началу следующего.
- Все вызовы укладываются в общий бюджет времени. Граф допускает параллельную
  подготовку независимых шагов. При общем лимите строк расчёты расходуют его
  по очереди, вместе со строками связанных справочников.
- Пустая выборка даёт `null` с пояснением. Ноль допустим при подтверждённых данных.
  Единица «ед. учёта» сама по себе не подтверждает рублёвую валюту.
- Для рейтинга общий оборот включает строки за пределами топа. Если план уже
  содержит сопоставимые расчёты продаж, агент дополнительно сверяет их итоги.
  Второй запрос в 1С для каждой проверки не требуется.
- Числовой ответ получает статус `completed` только после проверки. При ошибке
  агент возвращает код и сообщение. Внутренние трассы и папка прогонов могут
  содержать исходные данные, публиковать их в репозитории нельзя.

[Инструкции модели](../../agent/prompts/intent.md) · [Граф](../../agent/graph.py) ·
[Набор вопросов v3](../../evals/onec/golden-v3.md) · [Проверка качества](quality-v3.md)
