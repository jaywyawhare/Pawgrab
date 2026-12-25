from __future__ import annotations

import base64
import importlib
import os
import sys
from dataclasses import asdict
from functools import partial

import orjson

from pawgrab.engine.documents.base import MAX_HTML_CHARS, Document, DocumentError, Limits, Section
from pawgrab.engine.documents.detect import FORMATS

_MEMORY_LIMIT = 3 * 1024**3
_PACKAGE = "pawgrab.engine.documents"
_CONVERTERS = {
    "pdf": ("pdf", "convert_pdf", {}),
    "image": ("pdf", "convert_image", {}),
    "docx": ("office", "convert_docx", {}),
    "pptx": ("office", "convert_pptx", {}),
    "xlsx": ("sheets", "convert_xlsx", {}),
    "xls": ("sheets", "convert_xls", {}),
    "csv": ("sheets", "convert_csv", {}),
    "tsv": ("sheets", "convert_csv", {"delimiter": "\t"}),
    "odt": ("opendocument", "convert_opendocument", {}),
    "ods": ("opendocument", "convert_opendocument", {}),
    "odp": ("opendocument", "convert_opendocument", {}),
    "epub": ("textual", "convert_epub", {}),
    "rtf": ("rtf", "convert_rtf", {}),
    "markdown": ("textual", "convert_markdown", {}),
    "text": ("textual", "convert_text", {}),
    "html": ("textual", "convert_html", {}),
    "json": ("textual", "convert_code", {"language": "json"}),
    "xml": ("textual", "convert_code", {"language": "xml"}),
    "ipynb": ("textual", "convert_notebook", {}),
    "eml": ("textual", "convert_email", {}),
}


def convert_data(data: bytes, fmt: str, limits: Limits) -> Document:
    """Convert a file of a known format. Raises DocumentError when it cannot be read."""
    module, name, options = _CONVERTERS[fmt]
    try:
        converter = partial(getattr(importlib.import_module(f"{_PACKAGE}.{module}"), name), **options)
        document = converter(data, limits)
    except DocumentError:
        raise
    except ImportError as exc:
        package = FORMATS[fmt].package or exc.name
        raise DocumentError("missing", f"Reading {fmt} files needs the package '{package}'. Install it with: pip install 'pawgrab[documents]'") from exc
    except MemoryError as exc:
        raise DocumentError("too_large", "The document needs too much memory to convert") from exc
    except Exception as exc:
        raise DocumentError("unreadable", f"The {fmt} file is damaged or not a valid {fmt} file ({type(exc).__name__})") from exc
    if sum(len(section.html) for section in document.sections) > MAX_HTML_CHARS:
        raise DocumentError("too_large", "The document holds too much text to convert at once: ask for fewer pages")
    document.incomplete = limits.expired()
    return document


def dump(document: Document) -> bytes:
    data = asdict(document)
    data["scans"] = [(number, base64.b64encode(picture).decode()) for number, picture in document.scans]
    return orjson.dumps(data)


def load(raw: bytes) -> Document:
    data = orjson.loads(raw)
    data["scans"] = [(number, base64.b64decode(picture)) for number, picture in data["scans"]]
    data["sections"] = [Section(**section) for section in data["sections"]]
    return Document(**data)


def _limit_process(seconds: float) -> None:
    """Cap the memory and CPU time of this process, where the system can."""
    try:
        import resource
    except ImportError:
        return
    for kind, value in ((resource.RLIMIT_AS, _MEMORY_LIMIT), (resource.RLIMIT_CPU, int(seconds) + 30), (resource.RLIMIT_CORE, 0)):
        try:
            resource.setrlimit(kind, (value, value))
        except (ValueError, OSError):
            pass


def main() -> None:
    """Convert the file on stdin and write the result to stdout."""
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    request = orjson.loads(sys.stdin.buffer.readline())
    _limit_process(request["limits"]["seconds"])
    try:
        reply = dump(convert_data(sys.stdin.buffer.read(), request["format"], Limits(**request["limits"])))
    except DocumentError as exc:
        reply = orjson.dumps({"error": exc.kind, "message": str(exc)})
    out.write(reply)
    out.close()


if __name__ == "__main__":
    main()
