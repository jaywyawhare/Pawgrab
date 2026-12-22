from __future__ import annotations


def _is_cjk(ch: str) -> bool:
    """Whether a character is Chinese, Japanese or Korean, where a token is only 1 or 2 characters."""
    o = ord(ch)
    return 0x3040 <= o <= 0x30FF or 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF or 0xAC00 <= o <= 0xD7AF or 0xF900 <= o <= 0xFAFF


def estimate_tokens(text: str) -> int:
    """Estimate the token count of a text, counting CJK characters separately from the rest."""
    if not text:
        return 0
    cjk_chars = sum(1 for ch in text if _is_cjk(ch))
    latin_len = len(text) - cjk_chars
    tokens = cjk_chars / 1.5
    if latin_len > 0:
        code_chars = sum(map(text.count, "{}()"))
        code_ratio = code_chars / len(text)
        chars_per_token = 3.5 if code_ratio > 0.05 else 4.0
        tokens += latin_len / chars_per_token
    return int(tokens)
