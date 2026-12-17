"""Подготовить локальные срезы для новых дат и проверить эталоны без сети, LLM и записи в 1С."""
import argparse
import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil

from agent.evaluation import contains, read_cases
from agent.onec_replay import ReplayBackend, page_id
from services.onec_data.models import CATALOGS, MOVEMENTS, SALES
from tools._runtime import canonical

DATA = Path(__file__).resolve().parents[1] / "evals/onec/challenge-v3.jsonl"
# В исходном снимке целиком представлены активные движения и продажи за эти интервалы.
WINDOWS = {
    "sales-previous-quarter": (SALES, "2025-04-01", False, False),
    "net-exclusive-months": (MOVEMENTS, "2025-03-01", False, False),
    "cash-compare-years": (MOVEMENTS, "2025-04-01", True, True),
    "live-cash-net-dev": (MOVEMENTS, "2025-02-01", True, False),
}
DIRECTION = "НаправлениеДеятельности_Key"
KIND = "ВидДвиженияДС"


def parameters(entity, args, incoming=False, outgoing=False, skip=0):
    period = args["period"]
    conditions = [f"Period ge datetime'{period['start']}T00:00:00'",
                  f"Period lt datetime'{period['end_exclusive']}T00:00:00'",
                  f"Организация_Key eq guid'{args['organization_id']}'"]
    fields = ["Period", "Active", "Организация_Key"]
    order = "Recorder_Key,LineNumber"
    if entity == MOVEMENTS:
        fields.append(KIND)
        order = "Recorder,LineNumber,Recorder_Type"
    if args.get("direction_id"):
        conditions.append(f"{DIRECTION} eq guid'{args['direction_id']}'")
        fields.append(DIRECTION)
    conditions.append("Active eq true")
    if incoming or outgoing:
        conditions.append(KIND + (" eq 'Поступление'" if incoming else " eq 'Выбытие'"))
    return {"$format": "json", "$select": ",".join([*fields, "Сумма", order]),
            "$orderby": order, "$top": 100, "$skip": skip, "$filter": " and ".join(conditions)}


def party_params(keys):
    where = " or ".join(f"Ref_Key eq guid'{key}'" for key in sorted(keys))
    if len(keys) > 1:
        where = "(" + where + ")"
    return {"$format": "json", "$select": "Ref_Key,Description,DeletionMark", "$orderby": "Ref_Key",
            "$top": len(keys) + 1, "$skip": 0, "$filter": "DeletionMark eq false and " + where}


def select_part(rows, args, source, parent):
    entity, end, direction, incoming = WINDOWS[source]
    period = args["period"]
    allowed = {"sales_turnovers"} if entity == SALES else (
        {"cash_receipts_by_direction"} if incoming else {"net_cash_flow", "cash_outflows"})
    if not ("2025-01-01" <= period["start"] < period["end_exclusive"] <= end
            and args["metric_id"] in allowed and not args.get("filters") and not args.get("group_by")
            and args["organization_id"] == parent["organization_id"]
            and args.get("direction_id") == parent.get("direction_id")
            and bool(args.get("direction_id")) == direction):
        raise ValueError("Отбор выходит за границы сохранённого источника.")
    return [row for row in rows if period["start"] <= row["Period"][:10] < period["end_exclusive"]
            and (args["metric_id"] != "cash_outflows" or row[KIND] == "Выбытие")]


def read_dataset():
    meta = json.loads(DATA.with_suffix(".meta.json").read_bytes())
    original = DATA.with_name("golden-v3.jsonl")
    if (hashlib.sha256(DATA.read_bytes()).hexdigest() != meta["cases_file_sha256"]
            or hashlib.sha256(original.read_bytes()).hexdigest() != meta["original_sha256"]):
        raise ValueError("Изменились вопросы или эталоны.")
    return meta, read_cases(DATA), {c.id: c for c in read_cases(original)}


def extend(source, target):
    meta, cases, original = read_dataset()
    manifest = json.loads((source / "manifest.json").read_bytes())
    if hashlib.sha256(canonical(manifest).encode()).hexdigest() != meta["original_snapshot"]:
        raise ValueError("Нужен исходный снимок v3 от 16 декабря 2026 года.")
    if not target.resolve().is_relative_to(Path("runs").resolve()):
        raise ValueError("Для локальных файлов укажите новую папку внутри runs/.")
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    for key, digest in manifest["pages"].items():
        file = source / (key + ".bin")
        if hashlib.sha256(file.read_bytes()).hexdigest() != digest:
            raise ValueError("Повреждена страница исходного снимка.")
        shutil.copyfile(file, target / file.name)

    def saved(resource, params):
        record = json.loads((source / (page_id(resource, params) + ".bin")).read_bytes(), parse_float=str)
        if record.get("odata.nextLink") or record.get("@odata.nextLink"):
            raise ValueError("Неполная страница.")
        return record["value"]

    def add(resource, params, rows):
        key = page_id(resource, params)
        if key in manifest["pages"]:
            prev = json.loads((target / (key + ".bin")).read_bytes(), parse_float=str)["value"]
            if prev != rows:
                raise ValueError("Срез не совпал с уже записанной страницей.")
            return
        data = canonical({"value": rows}).encode()
        (target / (key + ".bin")).write_bytes(data)
        manifest["pages"][key] = hashlib.sha256(data).hexdigest()

    pools = {}
    for key, (resource, _, _, incoming) in WINDOWS.items():
        parent = original[key].expect.arguments[0]["arguments"]
        rows = []
        while True:
            batch = saved(resource, parameters(resource, parent, incoming=incoming, skip=len(rows)))
            rows.extend(batch)
            if len(batch) < 100:
                break
        if (len(rows) != original[key].expect.source_rows[0] or
                any(r["Active"] is not True or r["Организация_Key"] != parent["organization_id"]
                    or r.get(DIRECTION) != parent.get("direction_id") for r in rows)):
            raise ValueError("Неполный исходный срез.")
        pools[key] = (rows, parent)

    party = CATALOGS["counterparty"]
    ids = {row["counterparty_id"] for row in original["live-top5-q1"].expect.rows}
    parties = saved(party, party_params(ids))
    for case in cases:
        ref = meta["references"][case.id]
        if case.expect.tools == ["get_top_counterparties"]:
            selected = {row["counterparty_id"] for row in case.expect.rows}
            if not selected <= ids:
                raise ValueError("Нет имён для запрошенного рейтинга.")
            add(party, party_params(selected), [r for r in parties if r["Ref_Key"] in selected])
        if not ref.get("derived"):
            continue
        for step, origin in zip(case.expect.arguments, ref["sources"], strict=True):
            name = origin.split("#")[0]
            args = step["arguments"]
            rows, parent = pools[name]
            kept = select_part(rows, args, name, parent)
            resource, _, _, incoming = WINDOWS[name]
            for offset in range(0, len(kept) + 1, 100):
                params = parameters(resource, args, incoming, args["metric_id"] == "cash_outflows", offset)
                add(resource, params, kept[offset:offset+100])
    manifest["derived_from"] = meta["original_snapshot"]
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


async def verify(folder):
    """Проверить все шаги эталонов через API сервиса данных до вызова планировщика."""
    _, cases, _ = read_dataset()
    count = 0
    for case in cases:
        if case.expect.status != "completed":
            continue
        backend = ReplayBackend(folder)
        try:
            context = await backend.context("offline-check", allow_demo_metrics=True)
            ctx = replace(context, expected_catalog_version=backend.reader.catalog_version)
            expected = case.expect
            for i, (tool, step) in enumerate(zip(expected.tools, expected.arguments, strict=True)):
                result = await backend.call(tool, step["arguments"], context=ctx, timeout=30)
                if (not result.complete or result.data["total"] != expected.totals[i]
                        or result.stats["rows"] != expected.source_rows[i] or result.data["unit"] != expected.units[i]
                        or not contains(result.data, step.get("data", {}))
                        or expected.rows and result.data["rows"] != expected.rows):
                    raise ValueError(f"Эталон не совпал с контрольным расчётом {case.id}, шаг {i+1}.")
                count += 1
        finally:
            await backend.close()
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    options = parser.parse_args()
    extend(options.source, options.out)
    print("Проверено эталонных шагов", asyncio.run(verify(options.out)))
