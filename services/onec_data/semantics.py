"""Проверка локального справочника 1С и подготовка определений для агента."""

import hashlib
import json
import re
import tomllib
from functools import cached_property
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from tools._sales_terms import REVENUE, matches_phrase, metric_choice
from .models import (
    BALANCES_METRIC_ID, SUPPLIER_BALANCES_METRIC_ID,
    BALANCE_REGISTERS, CASH_BALANCE, CASH_BALANCE_METRIC_ID, CATALOGS, METRIC_ID, MOVEMENTS,
    NET_FLOW_METRIC_ID, OUTFLOWS_METRIC_ID, SALES, SALES_METRIC_ID,
)
from .query import BALANCE_DIMENSIONS, Identifier


DEFAULT_CATALOG = Path(__file__).with_name("semantic_catalog.toml")
Text = Annotated[str, Field(min_length=1, max_length=500)]
# Конфигурация описывает только поддержанные расчёты. Сменить сторону долга или снять отбор нельзя.
SOURCES = {
    METRIC_ID: MOVEMENTS, OUTFLOWS_METRIC_ID: MOVEMENTS, NET_FLOW_METRIC_ID: MOVEMENTS,
    CASH_BALANCE_METRIC_ID: CASH_BALANCE, SALES_METRIC_ID: SALES, **BALANCE_REGISTERS,
}
JOIN_KEYS = {"organization": "Организация_Key", "direction": "НаправлениеДеятельности_Key",
             "counterparty": "Контрагент_Key"}
REQUIRED_LINKS = {
    MOVEMENTS: {"organization", "direction"}, SALES: set(CATALOGS), CASH_BALANCE: {"organization"},
    **dict.fromkeys(BALANCE_REGISTERS.values(), {"organization", "counterparty"}),
}


_BALANCE_TERMS = {
    BALANCES_METRIC_ID: re.compile(
        r"дебитор\w*|покупател(?:ь|я|ю|ем|е|и|ей|ям|ями|ях)|клиент(?:а|у|ом|е|ы|ов|ам|ами|ах)?"),
    SUPPLIER_BALANCES_METRIC_ID: re.compile(r"кредитор\w*|поставщик(?:а|у|ом|е|и|ов|ам|ами|ах)?"),
}


def balance_sides(words):
    """Определить сторону долга по формам слов до ограничения каталога правами пользователя."""
    return {metric for metric, pattern in _BALANCE_TERMS.items() if any(pattern.fullmatch(word) for word in words)}


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, str_strip_whitespace=True)


class Description(Entry):
    name: Text
    description: Text
    synonyms: list[Text] = Field(min_length=1, max_length=64)


class Join(Entry):
    target: Identifier
    from_key: Identifier
    to_key: Literal["Ref_Key"]
    method: Literal["client_side_join"]


class Entity(Description):
    amount_field: Identifier | None = None
    function: Literal["Balance"] | None = None
    links: list[Identifier] = Field(default_factory=list)
    extra_dimensions: list[Identifier] = Field(default_factory=list)


class Metric(Description):
    entity_name: Identifier
    semantic_version: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}$")
    approval: Literal["demo", "draft"]


class Draft(Description):
    approval: Literal["draft"]


class SemanticCatalog(Entry):
    revision: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    joins: dict[str, Join]
    entities: dict[str, Entity]
    metrics: dict[str, Metric]
    drafts: dict[str, Draft]

    @model_validator(mode="after")
    def check_bindings(self):
        if set(self.metrics) != set(SOURCES) or set(self.drafts) != {"revenue"}:
            raise ValueError("Ожидаются поддержанные показатели и черновик выручки")
        if set(self.entities) != set(SOURCES.values()) | set(CATALOGS.values()) or set(self.joins) != set(CATALOGS):
            raise ValueError("Проверьте состав регистров, справочников и связей")
        for key, link in self.joins.items():
            if link.target != CATALOGS[key] or link.from_key != JOIN_KEYS[key]:
                raise ValueError(f"Недопустимая связь {key}")
        for key, entity in self.entities.items():
            expected = REQUIRED_LINKS.get(key, set())
            if set(entity.links) != expected or len(entity.links) != len(expected):
                raise ValueError(f"Проверьте связи источника {key}")
            if key in BALANCE_DIMENSIONS:
                dimensions = [name + "_Key" for name in BALANCE_DIMENSIONS[key]]
                if (entity.function != "Balance" or entity.amount_field != "СуммаBalance"
                        or self.dimensions(key) != dimensions):
                    raise ValueError(f"Проверьте поля и измерения Balance для {key}")
            elif (entity.function or entity.extra_dimensions
                  or bool(entity.amount_field) != (key in {MOVEMENTS, SALES})):
                raise ValueError(f"Проверьте параметры источника {key}")
        for key, metric in self.metrics.items():
            if metric.entity_name != SOURCES[key]:
                raise ValueError(f"Первичный источник не соответствует расчёту {key}")
            for label in (metric.name, *metric.synonyms):
                if REVENUE.search(label):
                    raise ValueError(f"Выручку нельзя использовать как название или синоним {key}")
                choice = metric_choice([label])
                sides = balance_sides(re.findall(r"\w+", choice.text))
                expected = choice.requested or sides
                if choice.excluded or expected and expected != {key}:
                    raise ValueError(f"Название или синоним противоречит расчёту {key}")
        return self

    @cached_property
    def digest(self):
        payload = json.dumps(self.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()[:16]

    def search(self, question):
        """Сначала определить смысл запроса на полном каталоге, затем сервис применит права."""
        choice = metric_choice([question])
        if "revenue" in choice.requested or choice.ambiguous and choice.excluded:
            if choice.requested == {"revenue"} and not choice.ambiguous:
                return set(), ["Методика выручки ожидает согласования."]
            return set(), ["Уточните, какой показатель нужно рассчитать."]
        if not choice.text:
            return set(), []
        exact = {key for key, labels in self.labels.items() if choice.text in labels}
        if exact:
            return exact, []
        if choice.requested:
            return choice.requested, []
        phrases = {key for key, labels in self.labels.items() if matches_phrase(choice.text, labels)}
        if phrases:
            return phrases, []
        words = set(re.findall(r"\w+", choice.text))
        sides = balance_sides(words)
        if sides:
            return sides, []
        if any(word.startswith("поток") for word in words):
            return {NET_FLOW_METRIC_ID}, []
        return {key for key, labels in self.labels.items()
                if words.intersection(re.findall(r"\w+", " ".join(labels)))}, []

    @cached_property
    def labels(self):
        return {key: {" ".join(term.casefold().replace("ё", "е").split()).strip(" ,.!?:;")
                      for term in (metric.name, *metric.synonyms)}
                for key, metric in self.metrics.items()}

    def dimensions(self, entity_name):
        entity = self.entities[entity_name]
        return [self.joins[key].from_key for key in entity.links] + entity.extra_dimensions

    def relationships(self, entity_name, allowed):
        return [self.joins[key].model_dump() for key in self.entities[entity_name].links
                if self.joins[key].target in allowed]

    def entity_info(self, entity_name, allowed):
        entity = self.entities[entity_name]
        return {
            **entity.model_dump(exclude={"links", "extra_dimensions"}, exclude_none=True),
            "dimensions": self.dimensions(entity_name),
            "relationships": self.relationships(entity_name, allowed),
            "catalog_revision": self.revision, "semantic_digest": self.digest,
        }

    def definition(self, metric_id, version, row_limit, allowed):
        metric = self.metrics[metric_id]
        source = self.entities[metric.entity_name]
        details = self.entity_info(metric.entity_name, allowed)
        tools = ["get_" + metric_id]
        groups, filters = [], []
        required = {}
        if source.function == "Balance":
            time = {"function": "Balance", "time_kind": "as_of", "as_of_rule": "start_of_day"}
            if metric_id in BALANCE_REGISTERS:
                groups, filters = ["counterparty_id"], ["counterparty_ids"]
                required = {"positive_contract_balances": True}
        else:
            time = {"time_kind": "period", "period_rule": "start_inclusive_end_exclusive"}
            required = {"active": True}
            if metric_id == METRIC_ID:
                filters = ["active", "movement_kind"]
                required["movement_kind"] = "Поступление"
            elif metric_id == OUTFLOWS_METRIC_ID:
                required["movement_kind"] = "Выбытие"
            elif metric_id == SALES_METRIC_ID:
                tools.append("get_top_counterparties")
                groups = ["direction_id", "counterparty_id"]
                filters = ["active", *groups]
        return {
            **details, **metric.model_dump(), **time,
            "metric_id": metric_id, "catalog_version": version, "supported_tools": tools,
            "allowed_group_by": groups, "allowed_filters": filters, "required_filters": required,
            "unit": "ед. учёта", "decimal_places": 2, "timezone": "Europe/Moscow", "max_rows_per_plan": row_limit,
        }


def load_catalog(path=None):
    """Ошибки при запуске указывают проблемное поле, не выводя содержимое файла."""
    try:
        with (DEFAULT_CATALOG if path is None else Path(path)).open("rb") as stream:
            return SemanticCatalog.model_validate(tomllib.load(stream))
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False)[0]
        field = ".".join(map(str, error["loc"]))
        message = f"проверьте поле {field}" if field else str(error.get("ctx", {}).get("error", "ошибка связей"))
        raise ValueError(f"Некорректный справочник метрик 1С, {message}.") from None
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError("Проверьте путь, кодировку UTF-8 и синтаксис TOML справочника метрик 1С.") from None
