"""Клиент Qdrant по REST (stdlib). Отдельный экземпляр/порт и своя коллекция."""
from __future__ import annotations

import urllib.parse
import uuid

from .. import http
from ..errors import ConfigMismatch, HttpStatusError, ServiceUnavailable, VectorStoreError

_NS = uuid.UUID("6f1c2f3e-5a7b-4c1d-9e2a-0a1b2c3d4e5f")


def point_id(document_id: int, idx: int, text_sha: str) -> str:
    """Детерминированный ID: повторная загрузка того же чанка идемпотентна."""
    return str(uuid.uuid5(_NS, f"{document_id}:{idx}:{text_sha}"))


class QdrantStore:
    def __init__(self, settings):
        q = settings["qdrant"]
        self.base = q["url"].rstrip("/")
        self.collection = q["collection"]
        self.timeout = float(q["timeout_sec"])
        self.dim = int(settings["llm"]["embedding_dim"])
        self._headers = {"api-key": q["api_key"]} if q.get("api_key") else {}
        self._ensured = False

    def _url(self, suffix: str = "") -> str:
        return f"{self.base}/collections/{urllib.parse.quote(self.collection)}{suffix}"

    def _req(self, method, url, body=None, timeout=None, raw=False):
        return http.request(method, url, body, timeout=timeout or self.timeout,
                            headers=self._headers, raw=raw)

    def ping(self, timeout: float = 2.0) -> bool:
        try:
            self._req("GET", f"{self.base}/collections", timeout=timeout)
            return True
        except (ServiceUnavailable, HttpStatusError):
            return False

    def _collection_info(self):
        try:
            return self._req("GET", self._url())
        except HttpStatusError as e:
            if e.status == 404:
                return None
            raise VectorStoreError(f"Qdrant: HTTP {e.status}")

    def ensure_collection(self) -> None:
        if self._ensured:
            return
        info = self._collection_info()
        if info is None:
            try:
                self._req("PUT", self._url(), {"vectors": {"size": self.dim, "distance": "Cosine"}})
            except HttpStatusError as e:
                raise VectorStoreError(f"Не удалось создать коллекцию: HTTP {e.status}")
        else:
            vec = (((info.get("result") or {}).get("config") or {}).get("params") or {}).get("vectors")
            size = vec.get("size") if isinstance(vec, dict) else None
            if size != self.dim:
                raise ConfigMismatch(
                    f"Коллекция {self.collection}: размерность {size}, в конфиге {self.dim}. "
                    f"Смена модели эмбеддингов требует новой коллекции.")
        self._ensured = True

    def upsert(self, points: list[dict]) -> None:
        if not points:
            return
        try:
            self._req("PUT", self._url("/points?wait=true"), {"points": points})
        except HttpStatusError as e:
            raise VectorStoreError(f"Qdrant upsert: HTTP {e.status}: {e.body[:150]!r}")

    def delete(self, ids: list[str]) -> None:
        if not ids:
            return
        try:
            self._req("POST", self._url("/points/delete?wait=true"), {"points": ids})
        except HttpStatusError as e:
            if e.status != 404:
                raise VectorStoreError(f"Qdrant delete: HTTP {e.status}")

    def search(self, vector: list[float], limit: int = 5) -> list[dict]:
        try:
            r = self._req("POST", self._url("/points/search"),
                          {"vector": vector, "limit": limit, "with_payload": True})
        except HttpStatusError as e:
            raise VectorStoreError(f"Qdrant search: HTTP {e.status}")
        return r.get("result", [])

    def create_snapshot(self):
        """(имя, байты) или None, если коллекции ещё нет."""
        if self._collection_info() is None:
            return None
        try:
            r = self._req("POST", self._url("/snapshots"), {}, timeout=max(self.timeout, 300))
            name = (r.get("result") or {}).get("name")
            if not name:
                raise VectorStoreError("Qdrant не вернул имя снапшота")
            data = self._req("GET", self._url("/snapshots/" + urllib.parse.quote(name)),
                             timeout=max(self.timeout, 3600), raw=True)
        except HttpStatusError as e:
            raise VectorStoreError(f"Qdrant snapshot: HTTP {e.status}")
        return name, data
