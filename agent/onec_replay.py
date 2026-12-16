"""Локальное воспроизведение точных ответов GET. Промах никогда не вызывает сеть."""
import hashlib
import json
from pathlib import Path

import httpx

from backend.integrations.onec_data_backend import OneCDataBackend
from services.onec_data.client import ODataReader
from services.onec_data.config import DataSettings
from services.onec_data.main import create_app
from services.onec_data.service import OneCDataService
from tools import BackendError
from tools._runtime import canonical


def page_id(path, parameters):
    """Без URL подключения, HTTP-заголовков и учётных данных."""
    resource = path if isinstance(path, str) else path.path()
    return hashlib.sha256(canonical([resource, parameters or {}]).encode()).hexdigest()


class ReplayReader(ODataReader):
    def __init__(self, folder):
        self.folder = Path(folder)
        manifest = json.loads((self.folder / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("format") != "onec-pages-v1" or not manifest.get("complete") or not manifest.get("pages"):
            raise ValueError("Нужен завершённый снимок страниц 1С.")
        settings = DataSettings(_env_file=None, odata_base_url="https://snapshot.invalid/odata",
            odata_username="snapshot", odata_password="unused", onec_data_token="",
            onec_base_id=manifest["base_id"], onec_organization_ids=",".join(manifest["organizations"]),
            odata_page_size=manifest["page_size"], odata_max_rows=manifest["max_rows"],
            onec_semantic_catalog=None, onec_metadata_refresh_seconds=0, onec_metadata_state_dir=None)
        super().__init__(settings, transport=httpx.MockTransport(self.reject_network))
        self.catalog_version = manifest["catalog_version"]
        self.pages = manifest["pages"]
        self.fingerprint = hashlib.sha256(canonical(manifest).encode()).hexdigest()

    @staticmethod
    def reject_network(request):
        raise RuntimeError("Воспроизведение работает только с локальными страницами.")

    async def get(self, path, parameters=None, *, page=None):
        key = page_id(path, parameters)
        file = self.folder / (key + ".bin")
        if key not in self.pages or not file.is_file():
            raise BackendError("INCOMPLETE_DATA", "Этого запроса нет в локальном снимке 1С.")
        content = file.read_bytes()
        if hashlib.sha256(content).hexdigest() != self.pages[key]:
            raise BackendError("INVALID_API_RESPONSE", "Контрольная сумма страницы 1С не совпадает.")
        return httpx.Response(200, content=content, headers={"DataServiceVersion": "3.0"})


class ReplayBackend(OneCDataBackend):
    def __init__(self, folder):
        self.reader = ReplayReader(folder)
        self.fingerprint = self.reader.fingerprint
        service = OneCDataService(self.reader)
        app = create_app(service)
        app.state.service = service
        super().__init__("http://replay.invalid", transport=httpx.ASGITransport(app=app))

    async def bootstrap(self, timeout=60, *, request_id=None):
        info = await super().bootstrap(timeout, request_id=request_id)
        if info.catalog_version != self.reader.catalog_version:
            raise BackendError("STALE_PLAN", "Версия каталога в снимке отличается от используемой.")
        return info

    async def close(self):
        await super().close()
        await self.reader.close()
