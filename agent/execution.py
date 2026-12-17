"""Детали принятого плана для аудита. Поля источника берутся из каталога, не из LLM."""
from services.onec_data.models import CATALOGS
from .presentation import group_fields


def execution_details(plan, definition, timezone):
    source = {key: definition[key] for key in ("entity_name", "function", "amount_field", "dimensions",
              "catalog_revision", "semantic_digest", "unit", "required_filters", "approval", "max_rows_per_plan")
              if key in definition}
    relationships = definition.get("relationships", [])
    if any(not all(isinstance(link.get(key), str) and link[key] for key in ("target", "from_key", "to_key"))
           for link in relationships):
        raise ValueError("Некорректные связи источника.")
    steps = []
    for step in plan["steps"]:
        groups = group_fields(step)
        targets = {CATALOGS.get(group.removesuffix("_id")) for group in groups}
        links = [link for link in relationships if link.get("target") in targets]
        detail = {**step, "group_by": groups, "relationships": links}
        if step["tool"] == "get_top_counterparties":
            detail["order_by"] = ["value desc", "counterparty_id asc"]
        steps.append(detail)
    return {**plan, "timezone": definition.get("timezone") or timezone, "source": source, "steps": steps}
