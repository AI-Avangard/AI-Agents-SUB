"""Чтение ChatGPT Export (ZIP или папка): conversations*.json -> линейные тексты диалогов.
ZIP никогда не распаковывается на диск; читаются только нужные члены архива в память."""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path, PurePosixPath

from ..errors import ImportFailure, PathError
from . import safefs

CONV_RE = re.compile(r"^conversations(?:-\d+)?\.json$", re.I)
_MB = 1024 * 1024


def _unsafe_name(name: str) -> bool:
    n = name.replace("\\", "/")
    parts = PurePosixPath(n).parts
    return (n.startswith("/") or ".." in parts
            or (len(parts) > 0 and len(parts[0]) == 2 and parts[0][1] == ":"))


def _conv_members(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    out = []
    for i in zf.infolist():
        if i.is_dir():
            continue
        p = PurePosixPath(i.filename.replace("\\", "/"))
        if CONV_RE.match(p.name) and len(p.parts) <= 2:
            out.append(i)
    return sorted(out, key=lambda i: i.filename)


def is_chatgpt_zip(path) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return bool(_conv_members(zf))
    except zipfile.BadZipFile:
        raise ImportFailure("повреждённый ZIP")
    except OSError as e:
        raise ImportFailure(f"ZIP недоступен: {e}")


def _check_zip(zf: zipfile.ZipFile, limits: dict) -> None:
    infos = zf.infolist()
    if len(infos) > int(limits["max_zip_files"]):
        raise ImportFailure("слишком много файлов в архиве")
    total = 0
    for i in infos:
        if _unsafe_name(i.filename):
            raise ImportFailure(f"небезопасное имя в архиве: {i.filename[:80]!r}")
        if i.flag_bits & 0x1:
            raise ImportFailure("архив зашифрован")
        total += i.file_size
        if (i.file_size > _MB and i.compress_size > 0
                and i.file_size / i.compress_size > int(limits["max_zip_ratio"])):
            raise ImportFailure("подозрение на zip-bomb (степень сжатия)")
    if total > int(limits["max_zip_uncompressed_mb"]) * _MB:
        raise ImportFailure("архив слишком велик после распаковки")


def _parse_json(data: bytes):
    try:
        return json.loads(data)
    except ValueError:
        raise ImportFailure("conversations.json не является корректным JSON")


def iter_export_conversations(path, limits: dict):
    """Генератор словарей диалогов. Бросает ImportFailure при небезопасном/битом источнике."""
    path = Path(path)
    max_json = int(limits["max_json_mb"]) * _MB
    blobs = []  # ленивые читатели
    if path.is_dir():
        files = [f for f in sorted(path.iterdir())
                 if CONV_RE.match(f.name) and f.is_file() and not safefs.is_reparse_point(f)]
        if not files:
            raise ImportFailure("в папке нет conversations.json")
        for f in files:
            if f.stat().st_size > max_json:
                raise ImportFailure("conversations.json больше лимита")
            blobs.append(lambda f=f: f.read_bytes())
        zf = None
    else:
        try:
            zf = zipfile.ZipFile(path)
        except zipfile.BadZipFile:
            raise ImportFailure("повреждённый ZIP")
        except OSError as e:
            raise ImportFailure(f"ZIP недоступен: {e}")
        try:
            _check_zip(zf, limits)
            members = _conv_members(zf)
            if not members:
                raise ImportFailure("в архиве нет conversations.json")
            for m in members:
                if m.file_size > max_json:
                    raise ImportFailure("conversations.json больше лимита")

                def read(m=m):
                    try:
                        with zf.open(m) as fh:
                            data = fh.read(m.file_size + 1)
                    except (zipfile.BadZipFile, OSError, RuntimeError, EOFError) as e:
                        raise ImportFailure(f"повреждённый ZIP ({e})")
                    if len(data) > m.file_size:
                        raise ImportFailure("размер члена архива не совпадает с заголовком")
                    return data
                blobs.append(read)
        except BaseException:
            zf.close()
            raise
    try:
        for reader in blobs:
            obj = _parse_json(reader())
            if not isinstance(obj, list):
                raise ImportFailure("ожидался список диалогов")
            for conv in obj:
                if isinstance(conv, dict):
                    yield conv
    finally:
        if zf is not None:
            zf.close()


def _node_text(msg: dict) -> tuple[str, str] | None:
    author = (msg.get("author") or {}).get("role")
    if author not in ("user", "assistant"):
        return None
    if (msg.get("metadata") or {}).get("is_visually_hidden_from_conversation"):
        return None
    content = msg.get("content") or {}
    chunks = []
    parts = content.get("parts")
    if isinstance(parts, list):
        chunks.extend(p for p in parts if isinstance(p, str))
    elif isinstance(content.get("text"), str):
        chunks.append(content["text"])
    text = "\n".join(c for c in chunks if c.strip()).strip()
    return (author, text) if text else None


def _linearize(mapping: dict, current) -> list[dict]:
    nodes = []
    if current in mapping:
        seen, nid = set(), current
        while nid and nid in mapping and nid not in seen:
            seen.add(nid)
            nodes.append(mapping[nid])
            nid = mapping[nid].get("parent")
        nodes.reverse()
        return nodes
    # нет current_node: все сообщения по времени
    allm = [n for n in mapping.values() if isinstance(n, dict) and n.get("message")]
    allm.sort(key=lambda n: (n["message"].get("create_time") or 0))
    return allm


def parse_conversation(conv: dict) -> dict:
    """-> {'key','id','title','text','create_time','update_time'}"""
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict):
        raise ImportFailure("диалог без mapping")
    lines = []
    for node in _linearize(mapping, conv.get("current_node")):
        msg = node.get("message") if isinstance(node, dict) else None
        if not isinstance(msg, dict):
            continue
        r = _node_text(msg)
        if r:
            lines.append(f"### {r[0]}\n{r[1]}")
    title = conv.get("title") if isinstance(conv.get("title"), str) else ""
    cid = conv.get("id") or conv.get("conversation_id")
    if not isinstance(cid, str) or not cid:
        cid = "h" + hashlib.sha1(f"{title}|{conv.get('create_time')}".encode()).hexdigest()[:16]
    return {"key": f"chatgpt:{cid}", "id": cid, "title": title or "(без названия)",
            "text": "\n\n".join(lines), "create_time": conv.get("create_time"),
            "update_time": conv.get("update_time")}
