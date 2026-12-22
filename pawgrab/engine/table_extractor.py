from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup, Tag

from pawgrab.engine.markdown import expand_spans, spanning_cell
from pawgrab.utils.text import element_text

_FORMULA = re.compile(r"\s*(?:=.|[+\-@].*[A-Za-z]\w*[(|!'])", re.S)


def csv_safe(value: str) -> str:
    """Quote a cell that a spreadsheet would run as a formula."""
    return f"'{value}" if _FORMULA.match(value) else value


def _own_rows(table):
    return [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]


def _own_cells(tr):
    return [c for c in tr.find_all(["td", "th"]) if c.find_parent("tr") is tr]


def _build_grid(own_rows: list[Tag]) -> list[list[str]]:
    rows = [[spanning_cell(cell, element_text(cell)) for cell in _own_cells(tr)] for tr in own_rows]
    return expand_spans([row for row in rows if row], repeat=True)


def extract_tables(html: str, *, table_index: int | None = None) -> list[dict[str, Any]]:
    """Extract HTML tables as dicts of index, caption, headers, rows, raw_rows and counts.
    @param table_index int - return only this table
    """
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []
    tables = soup.find_all("table")
    if table_index is not None:
        if 0 <= table_index < len(tables):
            tables = [tables[table_index]]
        else:
            return []
    results = []
    for idx, table in enumerate(tables):
        caption_tag = table.find("caption")
        caption = element_text(caption_tag) if caption_tag else None
        own_rows = _own_rows(table)
        grid = _build_grid(own_rows)
        has_header = bool(grid) and (table.find("thead") is not None or any(cell.name == "th" for cell in _own_cells(own_rows[0])))
        headers, body = (grid[0], grid[1:]) if has_header else ([], grid)
        keys = [header or f"column_{i}" for i, header in enumerate(headers)]
        results.append(
            {
                "index": table_index if table_index is not None else idx,
                "caption": caption,
                "headers": headers,
                "rows": [dict(zip(keys, row, strict=True)) for row in body] if headers else [],
                "raw_rows": body,
                "row_count": len(body),
                "column_count": max(map(len, grid), default=0),
            }
        )
    return results
