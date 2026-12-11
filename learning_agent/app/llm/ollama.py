"""Клиент Ollama: chat (JSON-режим), embed, ping, список моделей."""
from __future__ import annotations

import json
import re
import time

from .. import http
from ..errors import ConfigMismatch, HttpStatusError, LLMError, ServiceUnavailable


class OllamaClient:
    def __init__(self, settings):
        c = settings["llm"]
        self.base = c["ollama_url"].rstrip("/")
        self.model = c["model"]
        self.embed_model = c["embedding_model"]
        self.dim = int(c["embedding_dim"])
        self.timeout = float(c["timeout_sec"])
        self.retries = int(c["retries"])
        self.backoff = float(c["backoff_sec"])
        self.embed_batch = int(c["embed_batch"])

    def ping(self, timeout: float = 2.0) -> bool:
        try:
            http.request("GET", self.base + "/api/tags", timeout=timeout)
            return True
        except (ServiceUnavailable, HttpStatusError):
            return False

    def models(self, timeout: float = 5.0) -> list[dict]:
        r = http.request("GET", self.base + "/api/tags", timeout=timeout)
        return [{"name": m.get("name"), "digest": m.get("digest")} for m in r.get("models", [])]

    def _call(self, path: str, body: dict):
        last = None
        for attempt in range(self.retries + 1):
            try:
                return http.request("POST", self.base + path, body, timeout=self.timeout)
            except ServiceUnavailable as e:
                last = e
                if attempt < self.retries:
                    time.sleep(self.backoff * (attempt + 1))
            except HttpStatusError as e:
                if e.status == 404:
                    raise ConfigMismatch(f"Ollama: модель или endpoint не найдены ({path}): {e.body[:150]!r}")
                raise LLMError(f"Ollama вернул HTTP {e.status}")
        raise last  # type: ignore[misc]

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.embed_batch):
            part = texts[i:i + self.embed_batch]
            r = self._call("/api/embed", {"model": self.embed_model, "input": part})
            vecs = r.get("embeddings")
            if not isinstance(vecs, list) or len(vecs) != len(part):
                raise LLMError("Ollama embed: неверное число векторов")
            for v in vecs:
                if not isinstance(v, list) or len(v) != self.dim:
                    raise ConfigMismatch(
                        f"Размерность эмбеддинга {len(v) if isinstance(v, list) else '?'} "
                        f"не совпадает с конфигом ({self.dim})")
            out.extend(vecs)
        return out

    def generate_json(self, system: str, user: str) -> dict:
        r = self._call("/api/chat", {
            "model": self.model, "stream": False, "format": "json",
            "options": {"temperature": 0},
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        })
        content = (r.get("message") or {}).get("content")
        if not isinstance(content, str):
            raise LLMError("Ollama chat: пустой ответ")
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
        try:
            obj = json.loads(content)
        except ValueError:
            raise LLMError("Модель вернула не-JSON")
        if not isinstance(obj, dict):
            raise LLMError("Модель вернула JSON не-объект")
        return obj
