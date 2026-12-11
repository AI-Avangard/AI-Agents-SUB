"""Загрузка и валидация конфигурации (config/settings.toml поверх значений по умолчанию)."""
from __future__ import annotations

import copy
import json
import os
import re
import secrets
import sys
from pathlib import Path

from .errors import ConfigError

if sys.version_info < (3, 11):  # tomllib
    raise SystemExit("Нужен Python 3.11 или новее")
import tomllib  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "api": {"host": "127.0.0.1", "port": 8791, "max_body_bytes": 1048576},
    "paths": {
        "inbox": "data/inbox", "processing": "data/processing", "staging": "data/staging",
        "rejected": "data/rejected", "reports": "data/reports",
        "db": "database/learning.db", "migrations": "database/migrations",
        "logs": "logs", "backups": "../backups",
    },
    "llm": {
        "ollama_url": "http://127.0.0.1:11434", "model": "qwen2.5:14b",
        "embedding_model": "bge-m3", "embedding_dim": 1024,
        "timeout_sec": 300, "retries": 2, "backoff_sec": 2.0, "embed_batch": 16,
    },
    # Отдельный порт: 6333 по умолчанию может быть занят Qdrant от BIMhub/KAZGOR.
    "qdrant": {"url": "http://127.0.0.1:6335", "collection": "arch_learning_v01",
               "timeout_sec": 30, "api_key": ""},
    "limits": {
        "max_file_mb": 200, "max_json_mb": 1024, "max_zip_files": 20000,
        "max_zip_uncompressed_mb": 4096, "max_zip_ratio": 200,
        "chunk_chars": 1500, "chunk_overlap": 150, "max_claims_per_chunk": 8,
        "max_text_mb": 50,
    },
    "rights": {"chatgpt_allow_publish": True, "local_allow_publish": True},
    "publication": {"mode": "manual"},
    "scheduler": {"enabled": True, "nightly_start": "02:00", "tick_sec": 30},
}


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Settings:
    def __init__(self, data: dict, root):
        self.data = data
        self.root = Path(root)

    def __getitem__(self, key):
        return self.data[key]

    def path(self, name: str) -> Path:
        p = Path(self.data["paths"][name])
        if not p.is_absolute():
            p = self.root / p
        return Path(os.path.normpath(p))


def _validate(d: dict) -> None:
    try:
        port = int(d["api"]["port"])
    except (TypeError, ValueError):
        raise ConfigError("api.port должен быть числом")
    if not 1 <= port <= 65535:
        raise ConfigError("api.port вне диапазона")
    if d["publication"]["mode"] not in ("manual", "auto"):
        raise ConfigError("publication.mode: manual или auto")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(d["scheduler"]["nightly_start"])):
        raise ConfigError("scheduler.nightly_start: формат HH:MM")
    lim = d["limits"]
    if int(lim["chunk_chars"]) < 200 or int(lim["chunk_overlap"]) >= int(lim["chunk_chars"]):
        raise ConfigError("limits: chunk_chars >= 200 и chunk_overlap < chunk_chars")
    if int(d["llm"]["embedding_dim"]) < 1:
        raise ConfigError("llm.embedding_dim")


def load_settings(root=None, overrides: dict | None = None) -> Settings:
    root = Path(root) if root else ROOT
    data = copy.deepcopy(DEFAULTS)
    cfg = root / "config" / "settings.toml"
    if cfg.exists():
        try:
            with open(cfg, "rb") as f:
                data = _merge(data, tomllib.load(f))
        except (OSError, tomllib.TOMLDecodeError) as e:
            raise ConfigError(f"Не удалось прочитать {cfg}: {e}")
    if overrides:
        data = _merge(data, overrides)
    _validate(data)
    return Settings(data, root)


def load_or_create_token(root) -> str:
    p = Path(root) / "config" / "secrets.json"
    if p.exists():
        try:
            tok = json.loads(p.read_text(encoding="utf-8")).get("api_token")
            if isinstance(tok, str) and len(tok) >= 20:
                return tok
        except (OSError, ValueError):
            pass
    p.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    p.write_text(json.dumps({"api_token": tok}), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return tok
