import csv
import io
import json
import time
import xml.etree.ElementTree as ET

import pytest

from pawgrab.engine.converter import convert, fit_markdown, html_to_csv, html_to_json, html_to_markdown, html_to_text, html_to_xml, markdown_with_citations
from pawgrab.models.common import OutputFormat


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ('<pre><code class="language-python">def f():\n    return 1\n</code></pre>', "```python\ndef f():\n    return 1\n```"),
        ('<div class="highlight-source-go"><pre>x := 1</pre></div>', "```go\nx := 1\n```"),
        ("<pre>```\na\n```</pre>", "````\n```\na\n```\n````"),
        ('<pre><button>Copy</button><code><span class="hljs-comment"># note</span>\nrun()</code></pre>', "```\n# note\nrun()\n```"),
        ('<pre><code><span class="line">a = 1</span><span class="line">b = 2</span></code></pre>', "```\na = 1\nb = 2\n```"),
        ('<pre><span class="gatsby-highlight-code-line">a {</span><span class="gatsby-highlight-code-line">  b</span>}</pre>', "```\na {\n  b\n}\n```"),
        ('<pre><code><span class="highlight-line">a</span><br><span class="highlight-line">b</span></code></pre>', "```\na\nb\n```"),
        ("<p>Use <code>a`b</code> here</p>", "Use ``a`b`` here"),
        ("<p>Use <code>*args</code></p>", "Use `*args`"),
        ("<ul><li>a<ul><li>b</li></ul></li><li>c</li></ul>", "- a\n  - b\n- c"),
        ("<ol start=3><li>x</li><li>y</li></ol>", "3. x\n4. y"),
        ('<ul><li><input type="checkbox" checked> done</li><li><input type="checkbox"> todo</li></ul>', "- [x] done\n- [ ] todo"),
        ("<ul><li><p>one</p><pre>code</pre></li></ul>", "- one\n\n  ```\n  code\n  ```"),
        ("<table><tr><th>a</th><th>b</th></tr><tr><td>1|2</td><td>x<br>y</td></tr></table>", "| a | b |\n| --- | --- |\n| 1\\|2 | x<br>y |"),
        ("<p>un<b>believ</b>able</p>", "un**believ**able"),
        ("<p>a<b> bold </b>c</p>", "a **bold** c"),
        ("<h2>See <a href='/x'>the <em>docs</em></a></h2>", "## See [the *docs*](https://e.com/x)"),
        ('<p><a href="b.html">rel</a></p>', "[rel](https://e.com/b.html)"),
        ("<p>5 * 3 * 2 and snake_case and [x]</p>", "5 * 3 * 2 and snake_case and [x]"),
        ("<p>*not emphasis*</p>", "\\*not emphasis\\*"),
        ("<p># not a heading</p>", "\\# not a heading"),
        ("<p>1. not a list</p>", "1\\. not a list"),
        ('<img src="data:image/gif;base64,AAAA" data-src="/real.png" alt="Pic">', "![Pic](https://e.com/real.png)"),
        ('<a href="/p"><h3>Title</h3></a>', "### [Title](https://e.com/p)"),
        ('<h2>Install<a class="headerlink" href="#install">¶</a></h2>', "## Install"),
        ("<blockquote><p>a</p><blockquote><p>b</p></blockquote></blockquote>", "> a\n>\n> > b"),
        ("<p>So <math><mfrac><mi>a</mi><mi>b</mi></mfrac></math>.</p>", "So $\\frac{a}{b}$."),
    ],
)
def test_markdown(html, expected):
    assert convert(html, OutputFormat.MARKDOWN, base_url="https://e.com/a.html").strip() == expected


def test_base_url_is_optional_and_honours_base_tag():
    assert html_to_markdown('<p><a href="/x">a</a></p>').strip() == "[a](/x)"
    html = '<html><head><base href="https://cdn.e.com/v2/"></head><body><p><a href="x">a</a></p></body></html>'
    assert html_to_markdown(html, "https://e.com/").strip() == "[a](https://cdn.e.com/v2/x)"


@pytest.mark.parametrize("html", ["", "   ", "<!-- only a comment -->", "<script>x</script>", "\ufeff", "\ud800", "<table></table>", "<ul></ul>", "<p>a<", "</div></div>"])
@pytest.mark.parametrize("fmt", [OutputFormat.MARKDOWN, OutputFormat.TEXT, OutputFormat.JSON, OutputFormat.CSV, OutputFormat.XML])
def test_no_format_raises_on_degenerate_html(html, fmt):
    assert isinstance(convert(html, fmt), str)


def test_text_after_400_nested_elements_survives():
    html = "<div>" * 400 + "<p>deep</p>" + "</div>" * 400 + "<p>after</p>"
    assert html_to_markdown(html).split() == ["deep", "after"]


@pytest.mark.parametrize("html", ["<p>" + "[" * 60_000 + "</p>", "<p>" + "*a_" * 30_000 + "</p>", "<p>" + "<b>x</b>" * 15_000 + "</p>", "<pre>" + "`" * 60_000 + "</pre>"])
def test_hostile_input_converts_in_linear_time(html):
    started = time.process_time()
    markdown_with_citations(html_to_markdown(html))
    assert time.process_time() - started < 5


def test_text_keeps_words_and_code_lines():
    assert html_to_text("<p>un<b>believ</b>able\nprose</p><pre>a\n    b</pre>") == "unbelievable prose\na\n    b"


def test_each_text_appears_once_in_structured_formats():
    html = "<ul><li><p>Alpha</p><ul><li>Beta</li></ul></li></ul><pre>Gamma</pre><dl><dt>Delta</dt></dl><div>Epsilon</div>"
    for output in (html_to_json(html), html_to_csv(html), html_to_xml(html)):
        assert [output.count(word) for word in ("Alpha", "Beta", "Gamma", "Delta", "Epsilon")] == [1] * 5
    json.loads(html_to_json(html))


def test_xml_is_well_formed_with_control_characters():
    root = ET.fromstring(html_to_xml("<p>a\x0bb &amp; é</p>").encode())
    assert "é" in "".join(root.itertext())


def test_csv_neutralises_formulas_but_not_numbers():
    rows = list(csv.reader(io.StringIO(html_to_csv('<table><tr><th>n</th><th>v</th></tr><tr><td>=HYPERLINK("x")</td><td>-5.2</td></tr></table>'))))
    assert rows[1] == ['\'=HYPERLINK("x")', "-5.2"]


def test_citations_keep_parenthesised_urls_and_code():
    markdown = "See [Rust](https://en.wikipedia.org/wiki/Rust_(language)).\n\n```\n[a](b)\n```"
    cited = markdown_with_citations(markdown)
    assert "See [Rust][1]." in cited
    assert "[1]: https://en.wikipedia.org/wiki/Rust_(language)" in cited
    assert "\n[a](b)\n" in cited


def test_fit_markdown_keeps_document_order_and_whole_code_blocks():
    markdown = "# One\n\napple\n\n# Two\n\n```\n# apple comment\nrun\n```\n\n# Three\n\napple apple apple"
    fitted = fit_markdown(markdown, "apple", top_k=3)
    assert fitted.index("# One") < fitted.index("# Two") < fitted.index("# Three")
    assert "```\n# apple comment\nrun\n```" in fitted
