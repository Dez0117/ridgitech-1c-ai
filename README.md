# ridgitech-1c-ai

Базовый агент на LangGraph для аналитических вопросов к данным 1С.
Модель - `qwen/qwen3.8-27b` через OpenRouter, как в `qwen.md`.
Для прогонов используется синтетический backend: продажи, топ контрагентов,
поступления по направлению и остатки взаиморасчётов.

Golden set 1С v3 охватывает восемь операций и 160 сценариев.
На [60 основных сценариях](evals/onec/golden-v3.md) и [16 дополнительных](evals/onec/acceptance-v3.jsonl)
после отладки прошли 228/228 попыток. На [84 дополнительных сценариях](evals/onec/challenge-v3.md)
при первой проверке прошли 157/252 попыток (62,3%), после исправления дат при повторной
проверке - 164/252 (65,1%). [Условия сравнения](docs/agent/quality-v3.md#проверка-перед-слиянием).
Для прогона на демобазе используйте `--backend onec`, для повторов на сохранённых
страницах OData - `--backend onec-replay`. По умолчанию остаётся синтетический backend.
[Результаты и команды v3](docs/agent/quality-v3.md) · [Архив результатов v2](evals/onec/quality-v2-report.md).

[Внутренний сервис данных 1С и HTTP-адаптер](docs/data/onec.md) считают поступления
по направлению, выбытия денег, чистый денежный поток, обороты продаж и топ контрагентов.
На начало дня по Москве доступны остатки денег на банковских счетах, долги покупателей
и задолженность перед поставщиками.
[Справочник показателей](services/onec_data/semantic_catalog.toml) можно проверить без подключения к 1С командой
`.venv/bin/python -m scripts.check_semantic_catalog`.
[Форма сверки с заказчиком](docs/data/metric-approval.md) содержит вопросы по методике выручки.

[Проверка перед пилотом](docs/data/acceptance.md) включает замеры производительности, настройку мониторинга и воспроизведение тайм-аутов.
Локальный прогон восьми операций без подключения к внешним системам запускается командой
`.venv/bin/python -m scripts.benchmark_onec`. [Единый набор из 18 вопросов](evals/onec/README.md#общий-прогон-живой-1с)
предназначен для отдельного прогона с живой 1С и моделью.

При `ANALYTICS_BACKEND=onec`
используется живая 1С, по умолчанию выбран `fixture`. Методика и валюта требуют
подтверждения заказчиком. Для проверки без внешней LLM запустите
`.venv/bin/python -m services.onec_data`, затем в другом терминале выполните

```bash
.venv/bin/python scripts/check_onec.py --allow-demo
.venv/bin/python scripts/check_onec.py --allow-demo --metric sales
.venv/bin/python scripts/check_onec.py --allow-demo --metric top --limit 5 --chart bar
.venv/bin/python scripts/check_onec.py --allow-demo --metric balances --as-of 2025-02-01 --by-counterparty
.venv/bin/python scripts/check_onec.py --allow-demo --metric payables --as-of 2025-02-01 --by-counterparty --chart bar
.venv/bin/python scripts/check_onec.py --allow-demo --metric outflows --direction 'Разработка ПО'
.venv/bin/python scripts/check_onec.py --allow-demo --metric net-flow --compare-start 2025-02-01 --compare-end-exclusive 2025-03-01 --chart bar
.venv/bin/python scripts/check_onec.py --allow-demo --metric cash-balance --as-of 2025-02-01 --compare-as-of 2025-01-01
```

Контрольные вопросы [по продажам](evals/onec/sales-live.jsonl),
[по долгам покупателей](evals/onec/balances-live.jsonl),
[по задолженности перед поставщиками](evals/onec/payables-live.jsonl) и
[по денежным средствам](evals/onec/cash-live.jsonl) рассчитаны на живую
демобазу. Адаптер исторического снимка v1/v2 поддерживает только поступления по направлению.

## Веб-приложение

Скопируйте `.env.example` в `.env` и укажите `OPENROUTER_API_KEY` для ответов агента.
Запустите стек командой:

```bash
docker compose up --build
```

Откройте [Ridgitech AI](http://localhost:8000) через Nginx и создайте аккаунт.
В чате с 1Сенсеем можно свернуть историю, найти или удалить чат и настроить тему, шрифт и размер текста.
Пользователи, сессии и переписка хранятся в PostgreSQL.
Подробнее о настройках и локальной разработке в [документации API](docs/backend.md).

## Быстрый запуск

Команды выполняются из корня репозитория. Нужен Python 3.12+.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e .
cp .env.example .env
```

Впиши ключ в `OPENROUTER_API_KEY` внутри `.env`. Файл исключён из Git.
По умолчанию используется Qwen3.8-27B; `QWEN_MODEL` меняет модель OpenRouter.

Один вопрос:

```bash
.venv/bin/python -m agent run 'Посчитай продажи за январь 2025' --organization demo-org
```

Сначала короткий прогон трёх вопросов:

```bash
.venv/bin/python -m agent eval --limit 3 --out runs/baseline-small
```

Полный набор:

```bash
.venv/bin/python -m agent eval --cases evals/cases.jsonl --out runs/baseline
```

Также устанавливается команда `ridgitech-agent` с теми же аргументами.
Без ключа CLI выводит сообщение о настройке `OPENROUTER_API_KEY`.
Синтетические данные обозначены в источниках и предупреждениях каждого ответа.

## Как устроен агент

```mermaid
flowchart TD
    Q[Вопрос, история и доверенный контекст] --> C[Доступный каталог метрик]
    C --> P[LLM: намерение по JSON Schema]
    P --> T[Проверка цитат, календарь и справочники]
    T -->|Принятый QueryPlan| E[LangGraph: выполнение шагов]
    E --> B[Расчётные tools → API backend]
    B --> V[Проверка полноты, сумм, единиц и источников]
    V --> A[Ответ, таблица, график по запросу и trace]
    T -->|Недостаточно параметров| U[Уточняющий вопрос]
    P -->|Нет нужной метрики| N[Отказ с объяснением]
```

По умолчанию используется новый режим `structured`: модель выбирает доступную операцию
и извлекает текстовые параметры; код разрешает названия, вычисляет даты и собирает
план через существующие LangChain tools. После `submit_query_plan` граф сам вызывает
расчётные инструменты, соблюдая зависимости и лимиты. Суммы и сравнения периодов
вычисляются кодом через `Decimal`. Схема JSON проверяет форму намерения, а точность
понимания вопроса измеряется отдельными прогонами.

Старый планировщик с вызовами подготовительных tools доступен через `--planner tools`.
Для backend режим задаётся `AGENT_PLANNER_MODE=structured|tools`.
Графики строятся интерфейсом из проверенных десятичных значений, без кода модели;
поддерживаются столбчатый и линейный типы. В CLI данные графика сохраняются в JSON.

Неоднозначный вопрос возвращает `needs_clarification`. Уточнение можно передать
следующим вызовом с историей в UTF-8 файле через `--history path/to/history.txt`.
`current_date` и временная зона задаются backend; в CLI дату фиксирует `--today`.

Обработка ограничена общим deadline до 60 секунд, числом вызовов модели и бюджетом
инструментов. Неполная выгрузка завершается ошибкой. Ответ содержит нормализованный
план, данные, источники, предупреждения, trace, время, токены и стоимость,
если провайдер сообщил её для всех вызовов.
При расхождении таблицы, итога, единиц или параметров источников каждый режим
возвращает `INVALID_RESULT`. Проверка не заменяет сверку методики с отчётом 1С.

## Прогоны и улучшения

[evals/cases.jsonl](evals/cases.jsonl) содержит 14 вопросов с эталонами:
четыре бизнес-сценария, группировка, сравнение периодов, относительные даты,
уточнения, неподдерживаемый показатель, пустая выборка, лимит и запрет доступа.
Время в кейсах фиксировано на 11.11.2026 для воспроизводимой трактовки «сегодня».

Прогон сохраняет:

| Файл | Что внутри |
|---|---|
| `results.jsonl` | Вопрос, контекст, эталон, фактический ответ, план, trace, оценки, вызовы backend |
| `summary.json` | Число проверок, доля успешных, среднее время/p95, токены, стоимость, список ошибок |
| `manifest.json` | Модель, параметры генерации, версии библиотек, Git/code/data hashes |
| `prompt.md`, `tools.json` | Снимки промпта и схем tools |
| `intent.schema.json` | Схема намерения для режима structured |
| `cases.jsonl` | Снимок использованных вопросов и эталонов |

Папки `runs/` исключены из Git. Файлы пишутся после каждого кейса;
`complete` и `planned_cases` показывают, завершён ли набор.
Существующий непустой каталог результатов не перезаписывается.
Код завершения CLI: `0` - все эталоны пройдены, `1` - есть несовпадения,
`2` - ошибка конфигурации.

Основной промпт - [agent/prompts/intent.md](agent/prompts/intent.md).
Промпт прежнего режима tools - [agent/prompts/system.md](agent/prompts/system.md).
Для отдельного эксперимента передай свой файл:

```bash
.venv/bin/python -m agent eval --prompt experiments/prompt-v2.md --out runs/prompt-v2
.venv/bin/python -m agent compare runs/baseline runs/prompt-v2
```

Сравнение показывает улучшившиеся и ухудшившиеся кейсы, качество и затраты.
Сравниваются одинаковые вопросы, контекст, эталоны и данные.
Для другой конфигурации модели доступны `--reasoning low`, `--temperature`,
`--max-tokens`, `--max-turns`, `--max-parallel`, `--seed` и `--repeat`.
Seed фиксируется в отчёте; результат зависит также от провайдера модели.

Для всех восьми операций используйте [протокол v3](docs/agent/quality-v3.md).
Для повторения старого эксперимента v2 на снимке поступлений выполните

```bash
.venv/bin/python -m scripts.benchmark_quality \
  --freeze runs/new-experiment/source --out runs/new-experiment/results
```

Снимок `runs/onec-golden-source-v1` хранится локально и в Git не включён.
Вопросы, эталоны и команды сравнения доступны в [описании v2](docs/agent/quality-v2.md).
Результаты локальных тестов не являются оценкой качества Qwen.

## Подключение реальных компонентов

[AnalyticsAgent](agent/graph.py) принимает любой LangChain `BaseChatModel`
с поддержкой JSON Schema через `bind(response_format=...)` для structured
или `bind_tools` для tools и клиент, реализующий [AnalyticsBackend](tools/_runtime.py).
Это точки подключения локальной модели и API Григория.
[FixtureBackend](agent/fixture_backend.py) реализует тот же контракт на тестовых данных.
URL и форматы HTTP-методов задаются в адаптере реального API.

В текущих прогонах используется OpenRouter. [Реализованная схема агента](docs/agent/tools.md)
отдельно описывает отличия от целевой схемы [PNG](docs/agent/architecture.png) / [SVG](docs/agent/architecture.svg).
CLI сохраняет результаты локально. Веб-приложение использует PostgreSQL для
переписки и Redis/worker для обработки запросов; графики сохраняются вместе с результатом сообщения.

## Tools и тесты

- [13 инструментов на Python с инструкциями в Markdown](tools/)
- [Контракты и подключение tools](docs/agent/tools.md)
- [Тесты графа, провайдера и прогонов](tests/test_agent.py)

```bash
.venv/bin/python -m pip install -e '.[backend,test]'
.venv/bin/python -m pytest -q
```

Автотесты работают без сети с подменёнными ответами модели. Они проверяют
оркестрацию и расчёты, а качество Qwen измеряется командой `eval` с реальным ключом.

Протокол провайдера: [OpenRouter Qwen3.8-27B](https://openrouter.ai/qwen/qwen3.8-27b/llms.txt),
[официальная интеграция LangChain](https://docs.langchain.com/oss/python/integrations/chat/openrouter).
Ранний учебный прототип сохранён в ветке
[draft/agent-prototype](https://github.com/Dez0117/ridgitech-1c-ai/tree/draft/agent-prototype).
