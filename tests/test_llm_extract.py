import time
from unittest.mock import AsyncMock

from pawgrab.ai.output import strict_compatible
from pawgrab.engine.llm_extract import KEEP_SCHEMA, listing, llm_content_html, parse_keep, render, segment


def test_huge_range_is_clamped():
    started = time.monotonic()
    assert parse_keep(["1-99999999999999999999"], 4) == [1, 2, 3]
    assert parse_keep(["9999999999"], 4) == []
    assert parse_keep(["3-1", "0"], 4) == [0, 1, 2, 3]
    assert time.monotonic() - started < 1


def test_keep_schema_is_accepted_by_strict_mode():
    assert strict_compatible(KEEP_SCHEMA)


def test_line_breaks_and_code_survive():
    blocks = segment("<body><p>one<br>two</p><pre>def f():\n    return 1</pre></body>")
    assert blocks[0].text == "one two"
    assert "def f():\n    return 1" in render(blocks, [1])
    assert len(listing(blocks).splitlines()) == 2


async def test_keeps_only_selected_blocks():
    provider = AsyncMock()
    provider.extract = AsyncMock(return_value={"keep": ["1"]})
    html = await llm_content_html("<body><nav>Menu</nav><p>Story</p></body>", provider)
    assert "Story" in html and "Menu" not in html
