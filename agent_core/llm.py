"""Доступ к локальной модели: клиент Ollama и ARCH AI Scheduler (раздел 8 ТЗ).

Все агенты Agent Core обращаются к Qwen только через LLMScheduler:
очередь с приоритетами, ограничение числа одновременных генераций,
проверка размера контекста, тайм-ауты и журнал каждого запроса в llm_requests.
"""
from __future__ import annotations

import heapq
import itertools
import json
import threading
import time
from typing import Any, Protocol

import requests

from agent_core.util import now_iso, redactor


class LLMError(RuntimeError):
    retryable = True


class LLMUnavailable(LLMError):
    """Ollama не отвечает, модель не загружена или сервис остановлен."""


class LLMTimeout(LLMError):
    """Генерация или ожидание в очереди превысили лимит времени."""


class LLMBadResponse(LLMError):
    """Модель вернула ответ, который не является JSON-объектом нужной структуры."""


class LLMRejected(LLMError):
    """Запрос отклонён до отправки (например, слишком большой контекст)."""
    retryable = False


class ChatClient(Protocol):
    model: str

    def chat_json(self, system: str, prompt: str, schema: dict[str, Any], temperature: float,
                  timeout: float | None) -> tuple[dict[str, Any], dict[str, Any]]: ...

    def health(self) -> dict[str, Any]: ...


class OllamaClient:
    """Минимальный клиент Ollama /api/chat со структурированным JSON-ответом."""

    def __init__(self, base_url: str, model: str, timeout: float = 300.0, keep_alive: str = "10m",
                 num_ctx: int = 16384, session: requests.Session | None = None, num_predict: int = 4096) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.keep_alive = keep_alive
        self.num_ctx = num_ctx
        # Предел длины ответа: без него модель может «зациклиться» и генерировать десятки тысяч токенов.
        # Ollama продолжает такую генерацию и после тайм-аута клиента, блокируя очередь для всех агентов.
        self.num_predict = num_predict
        self.session = session or requests.Session()

    def health(self) -> dict[str, Any]:
        try:
            response = self.session.get(f"{self.base_url}/api/tags", timeout=5)
            response.raise_for_status()
            models = [m.get("name") for m in response.json().get("models", [])]
            return {"ok": True, "model": self.model, "model_available": self.model in models}
        except Exception as exc:  # noqa: BLE001 — состояние, а не исключение
            return {"ok": False, "model": self.model, "model_available": False,
                    "error": redactor.text(type(exc).__name__ + ": " + str(exc))[:300]}

    def chat_json(self, system: str, prompt: str, schema: dict[str, Any], temperature: float = 0.1,
                  timeout: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "format": schema,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {"temperature": temperature, "num_ctx": self.num_ctx, "num_predict": self.num_predict},
        }
        try:
            response = self.session.post(f"{self.base_url}/api/chat", json=payload,
                                         timeout=(5, timeout or self.timeout))
        except requests.Timeout as exc:
            raise LLMTimeout("Ollama не ответила за отведённое время") from exc
        except requests.RequestException as exc:
            raise LLMUnavailable(f"Ollama недоступна: {type(exc).__name__}") from exc

        if response.status_code == 404:
            raise LLMUnavailable(f"Модель {self.model} не найдена в Ollama")
        if response.status_code >= 500:
            raise LLMUnavailable(f"Ollama вернула ошибку HTTP {response.status_code}")
        if not response.ok:
            raise LLMBadResponse(f"Ollama отклонила запрос: HTTP {response.status_code}")
        try:
            body = response.json()
            content = body.get("message", {}).get("content", "")
        except (ValueError, AttributeError, TypeError) as exc:
            raise LLMBadResponse("Модель вернула ответ не в формате JSON") from exc
        if isinstance(body, dict) and body.get("done_reason") == "length":
            raise LLMBadResponse(f"Ответ модели превысил лимит {self.num_predict} токенов "
                                 "(ARCH_AGENT_OLLAMA_NUM_PREDICT) — вероятно, модель зациклилась")
        try:
            data = json.loads(content)
        except (ValueError, AttributeError, TypeError) as exc:
            raise LLMBadResponse("Модель вернула ответ не в формате JSON") from exc
        if not isinstance(data, dict):
            raise LLMBadResponse("Модель вернула JSON, но не объект")
        prompt_tokens = body.get("prompt_eval_count")
        meta = {
            "model": body.get("model", self.model),
            "prompt_tokens": prompt_tokens,
            "eval_tokens": body.get("eval_count"),
            "duration_ms": int((body.get("total_duration") or 0) / 1_000_000),
            "done_reason": body.get("done_reason"),
            "response_chars": len(content),
            # Ollama молча обрезает промпт, если он больше num_ctx — отмечаем подозрение.
            "context_truncated_suspected": bool(prompt_tokens and prompt_tokens >= self.num_ctx - 16),
        }
        return data, meta


class LLMScheduler:
    """Очередь запросов к модели с приоритетом (1 — самый высокий) и лимитом активных генераций."""

    def __init__(self, client: ChatClient, store: Any, *, max_active: int = 1, queue_timeout: float = 1800.0,
                 max_prompt_chars: int = 30000, temperature: float = 0.1) -> None:
        self.client = client
        self.store = store
        self.max_active = max(1, int(max_active))
        self.queue_timeout = queue_timeout
        self.max_prompt_chars = max_prompt_chars
        self.temperature = temperature
        self._cv = threading.Condition()
        self._waiting: list[tuple[int, int, object]] = []
        self._seq = itertools.count()
        self._active = 0
        self._closed = False
        self._completed = 0
        self._failed = 0
        self._last_error: str | None = None
        self._health_cache: tuple[float, dict[str, Any]] | None = None

    @property
    def model(self) -> str:
        return getattr(self.client, "model", "unknown")

    def health(self, max_age: float = 30.0) -> dict[str, Any]:
        cached = self._health_cache
        if cached and time.monotonic() - cached[0] < max_age:
            return cached[1]
        try:
            result = self.client.health()
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "model": self.model, "error": str(exc)[:200]}
        self._health_cache = (time.monotonic(), result)
        return result

    def status(self) -> dict[str, Any]:
        with self._cv:
            return {"model": self.model, "active": self._active, "queued": len(self._waiting),
                    "max_active": self.max_active, "completed": self._completed, "failed": self._failed,
                    "last_error": self._last_error}

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    def _remove(self, ticket: object) -> None:
        self._waiting = [item for item in self._waiting if item[2] is not ticket]
        heapq.heapify(self._waiting)

    def generate_json(self, *, system: str, prompt: str, schema: dict[str, Any], agent_id: str,
                      task_id: str | None = None, subtask_id: str | None = None, priority: int = 5,
                      timeout: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        prompt_chars = len(system) + len(prompt)
        record = {"task_id": task_id, "subtask_id": subtask_id, "agent_id": agent_id,
                  "priority": int(priority), "model": self.model, "prompt_chars": prompt_chars}
        if prompt_chars > self.max_prompt_chars:
            request_id = self.store.create_llm_request({**record, "status": "rejected",
                                                        "error": "Превышен размер контекста"})
            raise LLMRejected(f"Контекст {prompt_chars} символов больше лимита {self.max_prompt_chars} "
                              f"(запрос #{request_id})")

        request_id = self.store.create_llm_request({**record, "status": "queued"})
        ticket = object()
        deadline = time.monotonic() + self.queue_timeout
        with self._cv:
            heapq.heappush(self._waiting, (int(priority), next(self._seq), ticket))
            while not self._closed and (self._active >= self.max_active or self._waiting[0][2] is not ticket):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._remove(ticket)
                    self._cv.notify_all()
                    self.store.update_llm_request(request_id, status="timeout", finished_at=now_iso(),
                                                  error="Превышено время ожидания в очереди")
                    raise LLMTimeout("Превышено время ожидания в очереди к модели")
                self._cv.wait(min(remaining, 0.5))
            if self._closed:
                self._remove(ticket)
                self._cv.notify_all()
                self.store.update_llm_request(request_id, status="error", finished_at=now_iso(),
                                              error="Планировщик остановлен")
                raise LLMUnavailable("Планировщик модели остановлен")
            heapq.heappop(self._waiting)
            self._active += 1

        self.store.update_llm_request(request_id, status="running", started_at=now_iso())
        try:
            data, meta = self.client.chat_json(system, prompt, schema, self.temperature, timeout)
        except LLMError as exc:
            self._note_failure(str(exc))
            self.store.update_llm_request(request_id, status="error", finished_at=now_iso(), error=str(exc))
            raise
        except Exception as exc:  # noqa: BLE001 — переводим в понятную ошибку
            self._note_failure(str(exc))
            self.store.update_llm_request(request_id, status="error", finished_at=now_iso(), error=str(exc))
            raise LLMUnavailable(f"Сбой обращения к модели: {type(exc).__name__}") from exc
        finally:
            with self._cv:
                self._active -= 1
                self._cv.notify_all()

        with self._cv:
            self._completed += 1
        self.store.update_llm_request(request_id, status="done", finished_at=now_iso(),
                                      response_chars=meta.get("response_chars"),
                                      prompt_tokens=meta.get("prompt_tokens"), eval_tokens=meta.get("eval_tokens"))
        return data, {**meta, "llm_request_id": request_id}

    def _note_failure(self, message: str) -> None:
        with self._cv:
            self._failed += 1
            self._last_error = redactor.text(message)[:300]
