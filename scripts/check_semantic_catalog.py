"""Проверка справочника метрик без подключения к 1С и внешней модели."""

import argparse
import json
from pathlib import Path
import sys

from services.onec_data.semantics import load_catalog


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, metavar="PATH", help="Путь к файлу TOML вместо встроенного справочника")
    parser.add_argument("--json", action="store_true", help="Показать полный справочник в JSON")
    args = parser.parse_args(argv)
    try:
        catalog = load_catalog(args.catalog)
    except ValueError as exc:
        print(f"Ошибка проверки справочника. {exc}", file=sys.stderr)
        return 1

    if args.json:
        data = catalog.model_dump(mode="json")
        data["digest"] = catalog.digest
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    print(f"Справочник метрик 1С · версия {catalog.revision} · хеш {catalog.digest}")
    print(f"Показатели в конфигурации ({len(catalog.metrics)})")
    for key, metric in catalog.metrics.items():
        entity = catalog.entities[metric.entity_name]
        source = metric.entity_name + (f"/{entity.function}" if entity.function else "")
        print(f"\n{metric.name} [{metric.approval}]")
        print(f"  {key} · {metric.semantic_version}")
        print(f"  {source} · поле {entity.amount_field}")
    if catalog.drafts:
        print("\nЧерновики без расчёта")
        for key, draft in catalog.drafts.items():
            print(f"{draft.name} ({key}) [{draft.approval}]")
            print(f"  {draft.description}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
