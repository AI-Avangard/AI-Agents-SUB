"""Минимальный HTTP-клиент (stdlib). Прокси отключены: запросы идут только на локальные сервисы."""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

from .errors import HttpStatusError, ServiceUnavailable

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def request(method: str, url: str, body=None, timeout: float = 30,
            headers: dict | None = None, raw: bool = False):
    data = None
    hdrs = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as e:
        payload = e.read()
        if e.code >= 500:
            raise ServiceUnavailable(f"HTTP {e.code} от {url}")
        raise HttpStatusError(e.code, payload)
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        raise ServiceUnavailable(f"{url}: {e}")
    if raw:
        return payload
    if not payload:
        return {}
    try:
        return json.loads(payload.decode("utf-8"))
    except ValueError:
        raise HttpStatusError(200, b"invalid json: " + payload[:100])
