from __future__ import annotations

import re


class FixedLengthChunker:
    def __init__(self, chunk_size: int = 1000, overlap: int = 0):
        self.chunk_size = chunk_size
        self.overlap = min(overlap, chunk_size // 2)

    def chunk(self, text: str) -> list[str]:
        sentences = [part for s in _split_sentences(text) for part in _split_oversized(s, self.chunk_size)]
        if not sentences:
            return [text] if text.strip() else []

        chunks: list[str] = []
        current: list[str] = []
        current_words = 0

        for sentence in sentences:
            words = len(sentence.split())
            if current_words + words > self.chunk_size and current:
                chunks.append(" ".join(current))
                overlap_sentences: list[str] = []
                current_words = 0
                for s in reversed(current) if self.overlap > 0 else ():
                    sw = len(s.split())
                    if current_words + sw > self.overlap:
                        break
                    overlap_sentences.insert(0, s)
                    current_words += sw
                current = overlap_sentences
            current.append(sentence)
            current_words += words

        if current:
            chunks.append(" ".join(current))

        return chunks


class SlidingWindowChunker:
    def __init__(self, chunk_size: int = 1000, overlap: int = 200):
        self.chunk_size = chunk_size
        self.overlap = min(overlap, chunk_size // 2)

    def chunk(self, text: str) -> list[str]:
        words = list(re.finditer(r"\S+", text))
        if len(words) <= self.chunk_size:
            return [text] if text.strip() else []

        step = max(self.chunk_size - self.overlap, 1)
        chunks: list[str] = []
        for i in range(0, len(words), step):
            chunks.append(text[words[i].start() : words[min(i + self.chunk_size, len(words)) - 1].end()])
            if i + self.chunk_size >= len(words):
                break

        return chunks


class SemanticChunker:
    def __init__(self, chunk_size: int = 1000):
        self.chunk_size = chunk_size

    def chunk(self, text: str) -> list[str]:
        paragraphs = re.split(r"\n\s*\n|(?=^#{1,6}\s)", text, flags=re.MULTILINE)
        paragraphs = [part for p in paragraphs if p.strip() for part in _split_oversized(p.strip(), self.chunk_size)]

        if not paragraphs:
            return [text] if text.strip() else []

        chunks: list[str] = []
        current: list[str] = []
        current_words = 0

        for para in paragraphs:
            words = len(para.split())
            if current and (re.match(r"#{1,6}\s", para) or current_words + words > self.chunk_size):
                chunks.append("\n\n".join(current))
                current = []
                current_words = 0

            current.append(para)
            current_words += words

        if current:
            chunks.append("\n\n".join(current))

        return chunks


def pack_chunks(chunks: list[str], chunk_size: int) -> list[str]:
    """Join neighbouring chunks that fit into *chunk_size* words together."""
    packed: list[str] = []
    last_words = 0
    for chunk in chunks:
        words = len(chunk.split())
        if packed and last_words + words <= chunk_size:
            packed[-1] += "\n\n" + chunk
            last_words += words
        else:
            packed.append(chunk)
            last_words = words
    return packed


def split_by_chars(text: str, limit: int) -> list[str]:
    """Split *text* into pieces of at most *limit* characters, at paragraph or line breaks where possible."""
    pieces: list[str] = []
    while len(text) > limit:
        cut = next((at for sep in ("\n\n", "\n", " ") if (at := text.rfind(sep, limit // 2, limit)) > 0), limit)
        pieces.append(text[:cut])
        text = text[cut:].lstrip()
    return [piece for piece in (*pieces, text) if piece.strip()]


def get_chunker(
    strategy: str,
    chunk_size: int = 1000,
    overlap: int = 200,
):
    match strategy:
        case "fixed":
            return FixedLengthChunker(chunk_size=chunk_size, overlap=overlap)
        case "sliding":
            return SlidingWindowChunker(chunk_size=chunk_size, overlap=overlap)
        case "semantic":
            return SemanticChunker(chunk_size=chunk_size)
        case _:
            raise ValueError(f"Unknown chunking strategy: {strategy}")


def _split_oversized(text: str, max_words: int) -> list[str]:
    """Cut a passage longer than *max_words*, at line breaks where possible."""
    if len(text.split()) <= max_words:
        return [text]
    parts: list[str] = []
    current: list[str] = []
    count = 0
    for line in text.splitlines():
        words = line.split()
        if count + len(words) > max_words and current:
            parts.append("\n".join(current))
            current, count = [], 0
        if len(words) > max_words:
            parts.extend(" ".join(words[i : i + max_words]) for i in range(0, len(words), max_words))
            continue
        current.append(line)
        count += len(words)
    if current:
        parts.append("\n".join(current))
    return parts


def _split_sentences(text: str) -> list[str]:
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text)
    return [s.strip() for s in sentences if s.strip()]
