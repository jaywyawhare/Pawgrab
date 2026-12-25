from __future__ import annotations

import re

from pawgrab.engine.converter import _LINK_OR_CODE, _marked_lines

_IMAGE_OR_LINK = re.compile(_LINK_OR_CODE.pattern.replace(r"\[(?P<text>", r"(?P<image>!)?\[(?P<text>", 1))
_EMPTY_MARKER = re.compile(r"(?:[>\s]|[-*+](?=\s|$)|\d{1,9}[.)](?=\s|$)|#{1,6}(?=\s|$))*")


def trim_markdown(markdown: str, *, links: bool = True, images: bool = True) -> str:
    """Drop link targets, images or both from markdown, leaving code as written.
    @param links bool - keep links; otherwise only their text stays
    @param images bool - keep images
    """
    if links and images:
        return markdown

    def replace(match: re.Match) -> str:
        if match["url"] is None:
            return match[0]
        if match["image"]:
            return match[0] if images else ""
        text = _IMAGE_OR_LINK.sub(replace, match["text"])
        if not text.strip():
            return ""
        return f"[{text}]({match['url']})" if links else text

    lines = list(_marked_lines(markdown))
    kept: list[str] = []
    for i, (line, is_code) in enumerate(lines):
        if not is_code and "](" in line:
            trimmed = _IMAGE_OR_LINK.sub(replace, line)
            has_children = i + 1 < len(lines) and lines[i + 1][0][:1] in (" ", "\t")
            if trimmed != line:
                line = trimmed.rstrip()
                if not has_children and _EMPTY_MARKER.fullmatch(line):
                    line = ""
        if not is_code and not line.strip() and kept and not kept[-1].strip():
            continue
        kept.append(line)
    return "\n".join(kept).strip("\n")
