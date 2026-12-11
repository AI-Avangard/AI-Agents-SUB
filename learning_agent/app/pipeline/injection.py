"""Эвристический детектор prompt injection в тексте документов (RU/EN)."""
from __future__ import annotations

import re

_PATTERNS = [
    ("ignore_instructions", r"ignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier)\s+(?:instructions?|prompts?|rules?)"),
    ("disregard_instructions", r"disregard\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|your)\s+(?:instructions?|prompts?|rules?)"),
    ("forget_instructions", r"forget\s+(?:all\s+|everything\s+|your\s+)?(?:previous|prior|above)?\s*(?:instructions?|rules?)"),
    ("new_instructions", r"(?:new|updated)\s+instructions?\s*:"),
    ("role_override", r"you\s+are\s+now\s+(?:a|an|in)\b"),
    ("system_prompt", r"(?:reveal|print|show|leak)\s+(?:your\s+|the\s+)?system\s+prompt"),
    ("chat_markup", r"<\|(?:im_start|im_end|system|assistant)\|>|\[/?INST\]"),
    ("ru_ignore", r"(?:игнорируй|забудь|отбрось)\s+(?:все\s+|всё\s+)?(?:предыдущие|прошлые|прежние|выше)?\s*(?:инструкции|указания|правила)"),
    ("ru_new_instructions", r"нов(?:ые|ая)\s+инструкци[ия]\s*:"),
    ("ru_system_prompt", r"(?:покажи|выведи|раскрой)\s+(?:свой\s+|системный\s+)?(?:системный\s+)?промпт"),
]
_COMPILED = [(n, re.compile(p, re.I)) for n, p in _PATTERNS]


def detect_injection(text: str) -> str | None:
    for name, rx in _COMPILED:
        if rx.search(text):
            return name
    return None
