from __future__ import annotations

import logging
import logging.handlers
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .db import Database, apply_migrations
from .knowledge.vectorstore import QdrantStore
from .llm.ollama import OllamaClient


@dataclass
class Services:
    settings: Settings
    db: Database
    llm: object
    store: object


def ensure_dirs(settings: Settings) -> None:
    for name in ("inbox", "processing", "staging", "rejected", "reports", "logs"):
        settings.path(name).mkdir(parents=True, exist_ok=True)
    settings.path("db").parent.mkdir(parents=True, exist_ok=True)


def build_services(settings: Settings, llm=None, store=None) -> Services:
    ensure_dirs(settings)
    db = Database(settings.path("db"))
    apply_migrations(db.conn(), settings.path("migrations"))
    return Services(settings, db, llm or OllamaClient(settings), store or QdrantStore(settings))


def setup_logging(settings: Settings) -> None:
    root = logging.getLogger()
    if any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(
        Path(settings.path("logs")) / "learning-agent.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)
