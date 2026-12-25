from __future__ import annotations

import re
from dataclasses import dataclass, replace

from pawgrab.engine.documents.base import MAX_CHARS, Document, Limits, Section, emphasis, escape_text, one_line, table_html

_TOKEN = re.compile(rb"\\([a-z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-fA-F]{2})|\\([^a-z])|([{}])|[\r\n]+|([^\\{}\r\n]+)")
_HIDDEN = frozenset(
    b"fonttbl colortbl stylesheet listtable listoverridetable revtbl rsidtbl generator pict object themedata colorschememapping latentstyles datastore "
    b"header headerl headerr headerf footer footerl footerr footerf footnote xmlnstbl mmathpr fldinst filetbl nonshppict bkmkstart bkmkend shpinst wgrffmtfilter "
    b"annotation atnid atnauthor atrfstart atrfend pntext pntxta pntxtb".split()
)
_SYMBOLS = {
    b"tab": "\t",
    b"line": "\n",
    b"emdash": "\u2014",
    b"endash": "\u2013",
    b"lquote": "\u2018",
    b"rquote": "\u2019",
    b"ldblquote": "\u201c",
    b"rdblquote": "\u201d",
    b"bullet": "\u2022",
}
_CHARSETS = {
    0: "cp1252",
    77: "mac_roman",
    128: "cp932",
    129: "cp949",
    134: "gb18030",
    136: "cp950",
    161: "cp1253",
    162: "cp1254",
    177: "cp1255",
    178: "cp1256",
    186: "cp1257",
    204: "cp1251",
    238: "cp1250",
}
_INFO = {b"title": "title", b"author": "author", b"subject": "subject", b"keywords": "keywords"}
_MAX_DEPTH = 5_000
_CHECK_EVERY = 20_000


@dataclass(slots=True)
class _State:
    hidden: bool = False
    info: str = ""
    bold: bool = False
    italic: bool = False
    skip: int = 1
    encoding: str = ""
    fonts: bool = False


class _RtfReader:
    def __init__(self, data: bytes, limits: Limits):
        self._data = data
        self._limits = limits
        self._codepage = "cp1252"
        self._fonts: dict[int, str] = {}
        self._font = 0
        self._bytes = bytearray()
        self._runs: list[tuple[bool, bool, str]] = []
        self._cells: list[str] = []
        self._rows: list[list[str]] = []
        self._in_table = False
        self._state = _State()
        self._pending = 0
        self.parts: list[str] = []
        self.info: dict[str, str] = {}
        self.stopped = False

    def _flush_bytes(self) -> None:
        if self._bytes:
            text = bytes(self._bytes).decode(self._state.encoding or self._codepage, "replace")
            self._bytes.clear()
            self._add(text)

    def _add(self, text: str) -> None:
        state = self._state
        if state.info:
            self.info[state.info] = self.info.get(state.info, "") + text
        elif not state.hidden:
            if self._runs and self._runs[-1][:2] == (state.bold, state.italic):
                text = self._runs.pop()[2] + text
            self._runs.append((state.bold, state.italic, text))

    def _take(self) -> str:
        """HTML of the paragraph read so far."""
        parts = []
        for bold, italic, text in self._runs:
            markup = escape_text(text).replace("\n", "<br>").replace("\t", " ")
            if text.strip():
                markup = emphasis(markup, bold=bold, italic=italic)
            parts.append(markup)
        self._runs.clear()
        return "".join(parts).strip()

    def _end_paragraph(self) -> None:
        text = self._take()
        if not text:
            return
        self._end_table()
        self.parts.append(f"<p>{text}</p>")

    def _end_table(self) -> None:
        if self._rows:
            self.parts.append(table_html(self._rows))
            self._rows = []

    def _word(self, word: bytes, number: int | None) -> int:
        """Apply a control word. @return int - how many fallback characters to skip"""
        state = self._state
        if word == b"u" and number is not None:
            code = number % 65536
            if 0xD800 <= code < 0xDC00:
                self._pending = code
            else:
                if 0xDC00 <= code < 0xE000 and self._pending:
                    code = 0x10000 + ((self._pending - 0xD800) << 10) + (code - 0xDC00)
                self._pending = 0
                self._add(chr(code))
            return state.skip
        if word == b"uc" and number is not None:
            state.skip = min(max(number, 0), 10)
        elif word == b"ansicpg" and number:
            self._codepage = _known_codec(f"cp{number}", "cp1252")
        elif word == b"fonttbl":
            state.hidden = state.fonts = True
        elif word == b"fcharset" and state.fonts:
            self._fonts[self._font] = _CHARSETS.get(number or 0, "")
        elif word == b"f" and number is not None:
            if state.fonts:
                self._font = number
            else:
                state.encoding = self._fonts.get(number, "") if self._fonts.get(number) != "cp1252" else ""
        elif word in _HIDDEN:
            state.hidden = True
        elif word == b"info":
            state.hidden = True
        elif word in _INFO and state.hidden:
            state.info = _INFO[word]
        elif word == b"b":
            state.bold = number != 0
        elif word == b"i":
            state.italic = number != 0
        elif word == b"plain":
            state.bold = state.italic = False
        elif state.hidden:
            pass
        elif word in _SYMBOLS:
            self._add(_SYMBOLS[word])
        elif word == b"intbl":
            self._in_table = True
        elif word == b"pard":
            self._in_table = False
        elif word in (b"par", b"sect", b"page"):
            if self._in_table:
                self._add("\n")
            else:
                self._end_paragraph()
        elif word == b"cell":
            self._cells.append(self._take())
        elif word == b"row":
            if any(self._cells):
                self._rows.append(self._cells)
            self._cells = []
        return 0

    def read(self) -> str:
        stack: list[_State] = []
        skip = 0
        for count, match in enumerate(_TOKEN.finditer(self._data)):
            if count % _CHECK_EVERY == 0 and self._limits.expired():
                self.stopped = True
                break
            word, number, code, symbol, brace, text = match.groups()
            if code:
                if skip:
                    skip -= 1
                else:
                    self._bytes.append(int(code, 16))
                continue
            if text:
                if skip:
                    text, skip = text[skip:], max(skip - len(text), 0)
                self._bytes += text
                continue
            self._flush_bytes()
            if brace == b"{":
                skip = 0
                if len(stack) >= _MAX_DEPTH:
                    self.stopped = True
                    break
                stack.append(replace(self._state))
            elif brace == b"}":
                skip = 0
                if stack:
                    self._state = stack.pop()
            elif word:
                skip = self._word(word, int(number) if number else None)
                if word == b"bin" and number:
                    self.stopped = True
                    break
            elif symbol == b"*":
                self._state.hidden = True
            elif symbol in (b"\\", b"{", b"}"):
                self._add(symbol.decode())
            elif symbol == b"~":
                self._add("\u00a0")
            elif symbol == b"_":
                self._add("-")
            elif symbol in (b"\r", b"\n") and not self._state.hidden:
                self._end_paragraph()
        self._flush_bytes()
        if any(self._cells):
            self._rows.append(self._cells)
        self._end_table()
        self._end_paragraph()
        return "\n".join(self.parts)


def _known_codec(name: str, default: str) -> str:
    try:
        b"".decode(name)
    except LookupError:
        return default
    return name


def convert_rtf(data: bytes, limits: Limits) -> Document:
    """Convert rich text: paragraphs, bold and italic runs, and tables."""
    document = Document()
    if len(data) > MAX_CHARS * 4:
        data = data[: MAX_CHARS * 4]
        document.warnings.append("The document is too large to read whole: the end is missing")
    reader = _RtfReader(data, limits)
    document.sections.append(Section(1, reader.read()))
    document.info = {key: one_line(value) for key, value in reader.info.items()}
    if reader.stopped:
        document.warnings.append("The document could not be read to its end")
    return document
