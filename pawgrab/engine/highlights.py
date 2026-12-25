from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right

from pawgrab.engine.ranking import bm25_scores
from pawgrab.utils.text import _UNSPACED, tokenize

_PASSAGE_CHARS = 600
_MIN_WORDS = 4
_SHORT_LINE = 80
_MAX_TEXT = 1_000_000
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[^\sa-z])|(?<=[。！？])")
_WORD_TOKEN = re.compile(rf"\d+(?:[.,:]\d+)*|[{_UNSPACED}]|(?:(?![{_UNSPACED}])[^\W\d_])+|[%$€£¥₹]|-(?=[\d$€£¥₹])")
_DASHES = str.maketrans(dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2212", "-"))
_ELLIPSIS = re.compile(r"\s*(?:\[\s*(?:\.{3}|…)\s*\]|\.{3,}|…)\s*")
_MIN_QUOTE_CHARS = 8
_MAX_QUOTE_CHARS = 2_000
_MIN_EVIDENCE_CHARS = 60


def split_passages(text: str, max_chars: int = _PASSAGE_CHARS) -> list[str]:
    """Cut text into passages of whole paragraphs or sentences, keeping headings and list items with what follows them."""
    passages: list[str] = []
    lead = ""
    for paragraph in filter(None, map(str.strip, re.split(r"\n\s*\n", text[:_MAX_TEXT]))):
        if lead and len(lead) + len(paragraph) + 2 > max_chars:
            passages.append(lead)
            lead = ""
        paragraph = f"{lead}\n\n{paragraph}" if lead else paragraph
        lead = ""
        if len(paragraph.rsplit("\n", 1)[-1]) < _SHORT_LINE and len(paragraph) <= max_chars and paragraph[-1] not in ".!?。！？":
            lead = paragraph
            continue
        if len(paragraph) <= max_chars:
            passages.append(paragraph)
            continue
        current = ""
        for sentence in _SENTENCE_END.split(paragraph):
            if current and len(current) + len(sentence) >= max_chars:
                passages.append(current)
                current = ""
            while len(sentence) > max_chars:
                cut = sentence.rfind(" ", max_chars // 2, max_chars)
                cut = cut if cut > 0 else max_chars
                passages.append(sentence[:cut])
                sentence = sentence[cut:].lstrip()
            current = f"{current} {sentence}" if current else sentence
        passages.append(current)
    return [p for p in [*passages, lead] if p]


def best_passages(query: str, text: str, max_chars: int = 1000, limit: int = 5) -> list[tuple[str, float]]:
    """The passages that match the query best, best first.
    @param max_chars int - combined length allowed
    """
    passages = list(dict.fromkeys(p for p in split_passages(text) if len(tokenize(p)) >= _MIN_WORDS))
    scores = bm25_scores(query, passages)
    ranked = sorted((i for i, score in enumerate(scores) if score > 0), key=lambda i: -scores[i])
    best: list[tuple[str, float]] = []
    room = max_chars
    for i in ranked:
        if len(best) >= limit:
            break
        if len(passages[i]) <= room:
            best.append((passages[i], round(scores[i], 4)))
            room -= len(passages[i])
        elif not best:
            cut = passages[i].rfind(" ", 0, room)
            best.append((passages[i][: cut if cut > 0 else room], round(scores[i], 4)))
            break
    return best


def excerpt(query: str, text: str, max_chars: int) -> str:
    """The text itself when it fits, else its best passages in reading order with gaps marked."""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    passages = split_passages(text)
    scores = bm25_scores(query, passages)
    kept: set[int] = set()
    room = max_chars
    for i in sorted(range(len(passages)), key=lambda i: (-scores[i], i)):
        cost = len(passages[i]) + 9
        if cost <= room:
            kept.add(i)
            room -= cost
    parts: list[str] = []
    last = -1
    for i in sorted(kept):
        if i != last + 1:
            parts.append("[...]")
        parts.append(passages[i])
        last = i
    return "\n\n".join(parts)


def _fold(word: str) -> str:
    """A word as it is compared; signs that stand for a whole phrase stay one word."""
    return "".join(unicodedata.normalize("NFKC", word).casefold().split())


class QuoteFinder:
    def __init__(self, text: str):
        self.text = text
        self._spans: list[tuple[int, int]] = []
        self._starts: list[int] = []
        words: list[str] = []
        at = 1
        for m in _WORD_TOKEN.finditer(text.translate(_DASHES)):
            word = _fold(m[0])
            words.append(word)
            self._spans.append(m.span())
            self._starts.append(at)
            at += len(word) + 1
        self._joined = f" {' '.join(words)} "

    def _span(self, quote: str, after: int) -> tuple[int, int] | None:
        """Character span of a quote in the text, comparing words, numbers and signs but not punctuation."""
        words = [_fold(w) for w in _WORD_TOKEN.findall(quote.translate(_DASHES))]
        if not words:
            return None
        needle = f" {' '.join(words)} "
        found = self._joined.find(needle, after)
        if found < 0:
            return None
        first = bisect_right(self._starts, found + 1) - 1
        return first, first + len(words) - 1

    def find(self, quote: str) -> str | None:
        """The passage of the text that a quote was copied from, or None when any part of the quote is not there."""
        quote = " ".join(quote.split())
        if len(quote) > _MAX_QUOTE_CHARS:
            return None
        parts = [p for p in _ELLIPSIS.split(quote) if p.strip()]
        if not parts or len(tokenize(quote)) < (2 if sum(map(len, parts)) >= _MIN_QUOTE_CHARS else 3):
            return None
        after, first, last = 0, None, 0
        for part in parts:
            span = self._span(part, after)
            if span is None:
                return None
            first = span[0] if first is None else first
            last = span[1]
            after = self._starts[last]
        start, end = self._spans[first][0], self._spans[last][1]
        if end - start > 2 * len(quote) + 500:
            return None
        return self._widen(start, end)

    def _widen(self, start: int, end: int) -> str:
        """Grow a very short passage to its line, and include closing punctuation."""
        text = self.text
        if end - start < _MIN_EVIDENCE_CHARS:
            line_start = text.rfind("\n", 0, start) + 1
            line_end = text.find("\n", end)
            line_end = len(text) if line_end < 0 else line_end
            start, end = max(line_start, start - 200), min(line_end, end + 200)
            if start > line_start:
                start = text.find(" ", start) + 1
            if end < line_end:
                end = text.rfind(" ", 0, end)
        while end < len(text) and text[end] in ".!?)\"'”’。！？":
            end += 1
        return text[start:end].strip()
