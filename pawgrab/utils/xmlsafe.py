from __future__ import annotations

import re

from defusedxml import ElementTree

_DOCTYPE_RE = re.compile(r"<!DOCTYPE", re.IGNORECASE)


def safe_fromstring(xml_text: str):
    """Parse untrusted XML, refusing any DOCTYPE since it can declare entity bombs."""
    if _DOCTYPE_RE.search(xml_text[:4096]):
        raise ValueError("XML declares a DOCTYPE; refusing to parse (XXE/billion-laughs)")
    return ElementTree.fromstring(xml_text)
