"""Записать только GET-страницы, необходимые для проверенных эталонных параметров."""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import httpx
from pydantic import ValidationError
from agent.evaluation import read_cases
from agent.onec_replay import page_id
from services.onec_data.client import ODataReader
from services.onec_data.config import DataSettings
from services.onec_data.models import DataCall
from services.onec_data.service import OneCDataService
from tools import BackendError


class CaptureReader(ODataReader):
    def __init__(self, settings, folder, **kwargs):
        super().__init__(settings, **kwargs)
        self.folder = folder
        self.pages = {}

    async def get(self, path, parameters=None, *, page=None):
        key = page_id(path, parameters)
        file = self.folder / (key + ".bin")
        if key in self.pages:
            return httpx.Response(200, content=file.read_bytes(), headers={"DataServiceVersion": "3.0"})
        response = await super().get(path, parameters, page=page)
        file.write_bytes(response.content)
        self.pages[key] = hashlib.sha256(response.content).hexdigest()
        return response


async def capture(cases, folder, settings, *, transport=None):
    if settings.onec_semantic_catalog is not None:
        raise ValueError("Для повтора используйте встроенную версию справочника.")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    reader = CaptureReader(settings, folder, transport=transport)
    try:
        service = OneCDataService(reader)
        info = await service.bootstrap()
        organizations = [item["id"] for item in info["organizations"]]
        context = dict(request_id="agent-eval-capture", base_id=info["base_id"], allow_demo_metrics=True,
                       allowed_entity_names=info["allowed_entity_names"], allowed_metric_ids=info["allowed_metric_ids"],
                       allowed_organization_ids=organizations)
        for case in cases:
            if case.expect.status != "completed":
                continue
            remaining = settings.odata_max_rows
            for tool, step in zip(case.expect.tools, case.expect.arguments, strict=True):
                arguments = dict(step["arguments"])
                if tool == "get_cash_receipts_by_direction":
                    arguments.setdefault("metric_id", "cash_receipts_by_direction")
                if not tool.startswith("get_") or "metric_id" not in arguments or "organization_id" not in arguments:
                    raise ValueError(f"Недостаточно параметров расчёта в {case.id}.")
                if remaining < 1:
                    raise BackendError("ROW_LIMIT", "Исчерпан бюджет строк плана.")
                request = DataCall(operation=tool, arguments=arguments, context=context, timeout=60, max_rows=remaining,
                                   expected_catalog_version=info["catalog_version"])
                async with asyncio.timeout(request.timeout):
                    result = await service.call(request)
                if not result.complete:
                    raise ValueError(f"Неполный ответ для {case.id}.")
                remaining -= result.stats["rows"] + result.stats.get("join_rows", 0)
                if remaining < 0:
                    raise BackendError("ROW_LIMIT", "Превышен бюджет строк плана.")
        manifest = {"format": "onec-pages-v1", "complete": True, "base_id": info["base_id"],
                    "organizations": organizations, "catalog_version": info["catalog_version"],
                    "page_size": settings.odata_page_size, "max_rows": settings.odata_max_rows,
                    "captured_at": datetime.now(timezone.utc).isoformat(), "pages": reader.pages}
        (folder / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return len(reader.pages)
    finally:
        await reader.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path("evals/onec/golden-v3.jsonl"))
    parser.add_argument("--out", type=Path, required=True, help="Новая приватная папка внутри runs/")
    args = parser.parse_args()
    if not args.out.resolve().is_relative_to(Path("runs").resolve()):
        parser.error("Сырые данные можно сохранять только в runs/.")
    try:
        count = asyncio.run(capture(read_cases(args.cases), args.out, DataSettings(onec_metadata_state_dir=None)))
        print(f"Сохранено страниц: {count}")
    except ValidationError:
        raise SystemExit("Проверьте конфигурацию подключения и формат контрольных вопросов.") from None
    except TimeoutError:
        raise SystemExit("Превышено время записи. Незавершённый снимок использовать нельзя.") from None
    except BackendError as exc:
        raise SystemExit(f"{exc.code}: {exc.message}") from None
