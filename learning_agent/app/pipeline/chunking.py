from __future__ import annotations


def _hard_split(par: str, size: int, overlap: int) -> list[str]:
    out, step, i = [], size - overlap, 0
    while i < len(par):
        piece = par[i:i + size].strip()
        if piece:
            out.append(piece)
        if i + size >= len(par):
            break
        i += step
    return out


def chunk_text(text: str, size: int = 1500, overlap: int = 150) -> list[str]:
    """Абзацное разбиение: абзацы группируются до size; слишком длинные режутся с перекрытием.
    Каждый чанк непуст и не длиннее size."""
    chunks: list[str] = []
    cur = ""
    for par in (p.strip() for p in text.split("\n\n")):
        if not par:
            continue
        if len(par) > size:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.extend(_hard_split(par, size, overlap))
            continue
        if cur and len(cur) + 2 + len(par) > size:
            chunks.append(cur)
            cur = par
        else:
            cur = f"{cur}\n\n{par}" if cur else par
    if cur:
        chunks.append(cur)
    return chunks
