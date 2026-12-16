"""Проверка локальной контрольной выгрузки до сверки эталонов или воспроизведения."""

import hashlib
import json
from pathlib import Path

from pydantic import ValidationError

from .client import ODataReader
from .models import MOVEMENTS
from .semantics import SemanticCatalog, load_catalog


def read_snapshot(folder):
    folder = Path(folder)
    data = json.loads((folder / "snapshot.json").read_text(encoding="utf-8"))
    metadata = (folder / "metadata.xml").read_bytes()
    if hashlib.sha256(metadata).hexdigest() != data["metadata_sha256"]:
        raise ValueError("Хеш метаданных снимка не совпадает с файлом XML.")
    schema, version = ODataReader.parse_metadata(metadata)
    if "semantic_catalog" in data:
        try:
            catalog = SemanticCatalog.model_validate(data["semantic_catalog"])
        except ValidationError:
            raise ValueError("Некорректный справочник метрик в снимке.") from None
        if (data.get("catalog_version") != f"{version}.{catalog.digest}"
                or data.get("amount_field") != catalog.entities[MOVEMENTS].amount_field):
            raise ValueError("Денежный ресурс или версия каталога не соответствуют снимку.")
        ODataReader.validate_metadata(schema, movement_amount=data["amount_field"])
    else:
        # Выгрузки до появления TOML всегда собирались по полю Сумма.
        if "amount_field" in data or data.get("catalog_version", version) != version:
            raise ValueError("В снимке отсутствует сохранённый справочник метрик.")
        original = load_catalog().model_dump()
        original["entities"][MOVEMENTS]["amount_field"] = "Сумма"
        catalog = SemanticCatalog.model_validate(original)
    keys = schema.get(MOVEMENTS, {}).get("keys", [])
    if data.get("keys", keys) != keys:
        raise ValueError("Ключи движений в снимке не совпадают со схемой 1С.")
    amount_field = catalog.entities[MOVEMENTS].amount_field
    if any(not isinstance(row, dict) or amount_field not in row for row in data["records"]):
        raise ValueError("В записях снимка отсутствует денежный ресурс.")
    return data, metadata, catalog, keys
