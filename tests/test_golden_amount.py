"""Проверка эталонов при смене ресурса 1С и чтении исторической выгрузки."""

from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

import httpx

from agent.onec_snapshot import OneCSnapshotBackend, SnapshotUpstream
from scripts import build_onec_golden as golden
from services.onec_data.client import ODataReader
from services.onec_data.config import DataSettings
from services.onec_data.models import CATALOGS, METRIC_ID, MOVEMENTS
from services.onec_data.semantics import DEFAULT_CATALOG
from tests.test_onec_data import DIRECTION, ORG, metadata_xml, row
from tools import BackendError


class GoldenAmountTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.folder / "source"
        self.path = self.source / "snapshot.json"
        self.output = self.folder / "golden.jsonl"
        self.config = self.folder / "catalog.toml"
        text = DEFAULT_CATALOG.read_text(encoding="utf-8").replace('amount_field = "Сумма"', 'amount_field = "СуммаУчета"', 1)
        self.config.write_text(text, encoding="utf-8")
        self.settings = DataSettings(_env_file=None, odata_base_url="https://test.invalid/odata",
                                     odata_username="reader", odata_password="test", odata_requests_per_second=50,
                                     onec_semantic_catalog=self.config, onec_metadata_state_dir=None)
        self.xml = metadata_xml().replace("Сумма".encode(), "СуммаУчета".encode())
        self.requests = []

    def upstream(self, request):
        self.assertEqual(request.method, "GET")
        name, params = request.url.path.rsplit("/", 1)[-1], request.url.params
        self.requests.append((name, params))
        if name == "$metadata":
            return httpx.Response(200, content=self.xml, headers={"DataServiceVersion": "3.0"})
        if name == MOVEMENTS:
            records = [row(1, "1000.00", СуммаУчета="11.25"), row(2, "2000.00", СуммаУчета="0.50"),
                       row(3, "3000.00", СуммаУчета="999.00", Active=False)] if "2025-01-01" in params["$filter"] else []
        else:
            labels = {CATALOGS["organization"]: ["ООО «Демо-Софт»", "ООО «Демо-Торг»"],
                      CATALOGS["direction"]: ["Разработка ПО", "Техническая поддержка", "Внедрение и консалтинг",
                                               "Обучение", "Продажа оборудования"]}[name]
            first = ORG if name == CATALOGS["organization"] else DIRECTION
            records = [{"Ref_Key": first if i == 0 else str(UUID(int=20 + i)), "Description": title}
                       for i, title in enumerate(labels)]
        return httpx.Response(200, json={"value": [{key: item[key] for key in params["$select"].split(",")}
                                                   for item in records]})

    async def capture(self):
        reader = ODataReader(self.settings, transport=httpx.MockTransport(self.upstream))
        with patch.object(golden, "DataSettings", return_value=self.settings), patch.object(golden, "ODataReader", return_value=reader):
            return await golden.capture(self.source)

    async def test_reader_metadata_uses_configured_resource(self):
        reader = ODataReader(self.settings, transport=httpx.MockTransport(self.upstream))
        self.addAsyncCleanup(reader.close)
        schema, _ = await reader.metadata()
        self.assertIn("СуммаУчета", schema[MOVEMENTS]["fields"])
        self.xml = metadata_xml()
        with self.assertRaises(BackendError) as error:
            await reader.metadata()
        self.assertEqual(error.exception.code, "INVALID_SCHEMA")

    async def replay(self, expected, field):
        backend = OneCSnapshotBackend(self.source)
        self.addAsyncCleanup(backend.close)
        context = await backend.context("test", allow_demo_metrics=True)
        args = {"metric_id": METRIC_ID, "organization_id": ORG, "direction_id": DIRECTION,
                "period": {"start": "2025-01-01", "end_exclusive": "2025-02-01"}}
        result = await backend.call("get_cash_receipts_by_direction", args, context=context, timeout=10)
        self.assertEqual(result.data["total"], expected)
        self.assertEqual(result.sources[0]["amount_field"], field)
        self.assertEqual(context.allowed_metric_ids, {METRIC_ID})
        return result.sources[0]

    async def test_capture_reuse_and_replay_use_one_version(self):
        # Оба поля опубликованы, но содержат разные суммы.
        self.xml = self.xml.replace('<Property Name="СуммаУчета"'.encode(),
                                    '<Property Name="Сумма" Type="Edm.Double"/><Property Name="СуммаУчета"'.encode())
        snapshot = await self.capture()
        self.assertEqual(sum(name == "$metadata" for name, _ in self.requests), 1)
        self.assertEqual(snapshot["amount_field"], "СуммаУчета")
        for entity, params in self.requests:
            if entity == MOVEMENTS:
                self.assertIn("СуммаУчета", params["$select"].split(","))
                self.assertNotIn("Сумма", params["$select"].split(","))
        self.config.write_text("Некорректный TOML", encoding="utf-8")
        with patch.dict("os.environ", {"ONEC_SEMANTIC_CATALOG": str(self.config)}):
            await golden.main(Namespace(source=self.source, reuse=True, output=self.output))
            source = await self.replay("11.75", "СуммаУчета")
        self.assertEqual(source["catalog_version"], snapshot["catalog_version"])
        self.assertEqual(json.loads(self.output.read_text().splitlines()[0])["expect"]["totals"], ["11.75"])
        for path in (self.output.with_suffix(".meta.json"), self.folder / "smoke-v1.meta.json"):
            manifest = json.loads(path.read_text())
            self.assertEqual(manifest["amount_field"], "СуммаУчета")
            self.assertEqual(manifest["catalog_version"], source["catalog_version"])
            self.assertNotIn("semantic_catalog", manifest)

    async def test_legacy_replay_ignores_different_local_catalog(self):
        self.settings.onec_semantic_catalog = None
        self.xml = metadata_xml()
        snapshot = await self.capture()
        del snapshot["semantic_catalog"], snapshot["amount_field"]
        snapshot["catalog_version"] = snapshot["metadata_sha256"][:16]
        self.path.write_text(golden.canonical(snapshot))
        with patch.dict("os.environ", {"ONEC_SEMANTIC_CATALOG": str(self.config)}):
            await golden.main(Namespace(source=self.source, reuse=True, output=self.output))
            await self.replay("3000.00", "Сумма")
        self.assertEqual(json.loads(self.output.read_text().splitlines()[0])["expect"]["totals"], ["3000.00"])

    async def test_tampered_resource_definition_or_keys_are_rejected(self):
        snapshot = await self.capture()
        for change in ({"amount_field": "Сумма"}, {"catalog_version": "other"},
                       {"keys": ["СуммаУчета"]}, {"semantic_catalog": {}}, {"records": [{"Сумма": "0.00"}]}):
            with self.subTest(field=next(iter(change))):
                self.path.write_text(golden.canonical({**snapshot, **change}))
                with self.assertRaises(ValueError):
                    SnapshotUpstream(self.source)
                with self.assertRaises(ValueError):
                    await golden.main(Namespace(source=self.source, reuse=True, output=self.output))
                self.assertFalse(self.output.exists())

    async def test_unselected_field_cannot_be_requested_from_snapshot(self):
        snapshot = await self.capture()
        snapshot["records"][0]["Сумма"] = "5000.00"
        self.path.write_text(golden.canonical(snapshot))
        upstream = SnapshotUpstream(self.source)
        predicate = ("Period ge datetime'2025-01-01T00:00:00' and Period lt datetime'2025-02-01T00:00:00' "
                     f"and Организация_Key eq guid'{ORG}' and НаправлениеДеятельности_Key eq guid'{DIRECTION}' "
                     "and Active eq true and ВидДвиженияДС eq 'Поступление'")
        params = {"$filter": predicate, "$orderby": "LineNumber", "$select": "Сумма", "$skip": "0", "$top": "1"}
        with self.assertRaises(ValueError):
            upstream(httpx.Request("GET", "https://snapshot.invalid/odata/" + MOVEMENTS, params=params))
