from __future__ import annotations

import re
import unicodedata

_DASHES = {ord(c): "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"}
_DQ = {ord(c): '"' for c in "\u201c\u201d\u201e\u00ab\u00bb\u201f\u2033"}
_SQ = {ord(c): "'" for c in "\u2018\u2019\u201a\u201b\u2032"}
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200d\u2060\ufeff]")


def normalize_for_match(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = s.translate(_DASHES).translate(_DQ).translate(_SQ).casefold()
    return re.sub(r"\s+", " ", s).strip()


def clean_text(s: str) -> str:
    s = unicodedata.normalize("NFC", s)
    s = _CTRL.sub("", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = "\n".join(line.rstrip() for line in s.split("\n"))
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()
