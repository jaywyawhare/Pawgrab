from pawgrab.engine.converter import convert, html_to_markdown, html_to_text
from pawgrab.models.common import OutputFormat
from pawgrab.utils.text import word_count


def test_html_to_markdown():
    html = "<h1>Title</h1><p>Some paragraph text.</p>"
    md = html_to_markdown(html)
    assert "# Title" in md
    assert "Some paragraph text." in md


def test_markdown_link_label_keeps_card_text_separated():
    html = '<a href="/item"><h2>Lightweight tent</h2><div>Three-season shelter</div></a>'
    assert html_to_markdown(html) == "[Lightweight tent Three-season shelter](/item)"


def test_html_to_text():
    html = "<h1>Title</h1><p>Some paragraph text.</p>"
    text = html_to_text(html)
    assert "Title" in text
    assert "Some paragraph text." in text
    assert "<" not in text


def test_html_to_text_preserves_block_boundaries_and_inline_text():
    html = (
        "<h1>Specifications</h1><p>Water<strong>proof</strong><!-- note --> shell<br>Air vents</p>"
        "<table><tr><td>Capacity</td><td>10 L</td></tr></table><script>hiddenData()</script>"
    )
    assert html_to_text(html) == "Specifications\nWaterproof shell\nAir vents\nCapacity\n10 L"


def test_convert_markdown():
    html = "<p>Hello world</p>"
    result = convert(html, OutputFormat.MARKDOWN)
    assert "Hello world" in result


def test_convert_html_passthrough():
    html = "<p>Hello world</p>"
    result = convert(html, OutputFormat.HTML)
    assert result == html


def test_convert_text():
    html = "<p>Hello world</p>"
    result = convert(html, OutputFormat.TEXT)
    assert "Hello world" in result
    assert "<p>" not in result


def test_convert_json():
    html = "<h1>Heading</h1><p>Content here</p>"
    result = convert(html, OutputFormat.JSON)
    assert "Heading" in result
    assert "Content here" in result


def test_word_count():
    assert word_count("hello world foo bar") == 4
    assert word_count("") == 0
