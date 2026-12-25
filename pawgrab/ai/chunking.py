from __future__ import annotations


def split_by_chars(text: str, limit: int) -> list[str]:
    """Split *text* into pieces of at most *limit* characters, at paragraph or line breaks where possible."""
    pieces: list[str] = []
    while len(text) > limit:
        cut = next((at for sep in ("\n\n", "\n", " ") if (at := text.rfind(sep, limit // 2, limit)) > 0), limit)
        pieces.append(text[:cut])
        text = text[cut:].lstrip()
    return [piece for piece in (*pieces, text) if piece.strip()]
