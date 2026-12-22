import json
import time

import pytest

from pawgrab.engine import cleaner
from pawgrab.engine.cleaner import extract_content
from pawgrab.engine.converter import html_to_markdown


def test_extract_title():
    html = "<html><head><title>Test Page</title></head><body><p>Hello world</p></body></html>"
    result = extract_content(html)
    assert result.title == "Test Page"


def test_extract_description():
    html = '<html><head><meta name="description" content="A test page"></head><body><p>Content</p></body></html>'
    result = extract_content(html)
    assert result.description == "A test page"


def test_extract_language():
    html = '<html lang="en"><head><title>Test</title></head><body><p>Hello</p></body></html>'
    result = extract_content(html)
    assert result.language == "en"


def test_extract_empty_html():
    result = extract_content("")
    assert result.title == ""
    assert result.content_html is not None


def test_extract_byline_from_meta():
    html = (
        "<html><head>"
        '<meta name="author" content="Jane Doe">'
        '<meta property="article:published_time" content="2025-03-14T09:00:00Z">'
        "</head><body><p>" + "Body text. " * 40 + "</p></body></html>"
    )
    result = extract_content(html)
    assert result.author == "Jane Doe"
    assert result.publish_date.startswith("2025-03-14")


def test_extract_byline_from_json_ld():
    html = (
        '<html><head><script type="application/ld+json">'
        '{"@type":"Article","author":{"name":"John Smith"},"datePublished":"2024-11-02"}'
        "</script></head><body><p>" + "Body text. " * 40 + "</p></body></html>"
    )
    result = extract_content(html)
    assert result.author == "John Smith"
    assert result.publish_date == "2024-11-02"


def test_jsonld_product_description_extracted():
    """Product pages with a JSON-LD description (readability under-extracts) recover it."""

    desc = "A great widget with many useful features. " * 20
    ld = {"@type": "Product", "name": "Widget", "description": desc}
    html = f'<html><body><script type="application/ld+json">{json.dumps(ld)}</script><div>nav junk</div><p>tiny</p></body></html>'
    c = extract_content(html)
    assert "great widget" in c.content_html.lower()


def test_jsonld_does_not_override_full_article():
    """A short JSON-LD summary must not beat the full in-page article body."""

    body = "".join(f"<p>{f'Real article paragraph {i} with substantial content. ' * 5}</p>" for i in range(15))
    ld = {"@type": "NewsArticle", "headline": "Title", "description": "Short blurb."}
    html = f'<html><body><article>{body}</article><script type="application/ld+json">{json.dumps(ld)}</script></body></html>'
    c = extract_content(html)
    assert c.content_html.count("Real article paragraph") > 10


def test_extract_content_handles_xml_declaration():
    """XHTML pages (SEC inline XBRL filings) start with an encoding declaration lxml rejects on str input."""
    body = "<p>" + "Quarterly results were strong across every segment this period. " * 20 + "</p>"
    html = f"<?xml version='1.0' encoding='ASCII'?>\n<html xmlns='http://www.w3.org/1999/xhtml'><head><title>8-K</title></head><body>{body}</body></html>"
    result = extract_content(html, url="https://www.sec.gov/Archives/edgar/data/1/0001/x.htm")
    assert "Quarterly results were strong" in result.content_html


def test_discussion_bodies_survive_form_and_comment_wrappers():
    question = "How should I align the mounting holes when the supplied bracket is narrower than the shelf?"
    answer = "Use the bracket as a template, mark both holes with a pencil, and drill pilot holes before inserting screws."
    html = f"""
        <main><form><div class="comments">
          <article><div data-role="commentContent"><p>{question}</p></div><button>Report</button></article>
          <article><div data-role="commentContent"><p>{answer}</p></div><button>Report</button></article>
        </div></form></main>
    """
    content = extract_content(html).content_html
    assert question in content and answer in content
    assert "Report" not in content


def test_article_body_selection_keeps_separate_sections(monkeypatch):
    first = (
        "The restoration team surveyed the river before removing the barrier. They documented the pools where trout gather "
        "and measured the water depth along both banks to establish a baseline for future surveys."
    )
    second = (
        "After the work, volunteers counted fish above the former barrier. The next survey will measure changes in spawning "
        "habitat and track whether the restored channel remains passable through the summer."
    )
    monkeypatch.setattr(cleaner, "_trafilatura_html", lambda *_args, **_kwargs: f"<p>{first}</p>")
    html = f"""
        <html><head><meta property="og:type" content="article"></head><body>
        <article><div class="article-body"><p>{first}</p></div>
        <div class="article-body"><p>{second}</p></div></article>
        <aside>Subscribe for weather alerts</aside>
        </body></html>
    """
    content = extract_content(html).content_html
    assert first in content and second in content
    assert "weather alerts" not in content


def test_hidden_markup_and_tail_do_not_leak_into_main_content():
    html = "<main><p>Visible <span hidden>Hidden</span>text after the span.</p></main>"
    content = extract_content(html).content_html
    assert "Visible text after the span." in content
    assert "Hidden" not in content


def test_technical_article_keeps_documentation_structure():
    html = """
        <html><head><script type="application/ld+json">{"@type":["Article","TechArticle"]}</script></head>
        <body><main><h1>Configure backups</h1>
        <p>Configure the backup destination before adding a schedule.</p>
        <pre>backup schedule --daily --retain 30</pre>
        <table><tr><th>Parameter</th><th>Purpose</th></tr>
        <tr><td>retain</td><td>Number of previous snapshots to keep for restoring deleted files.</td></tr></table>
        </main></body></html>
    """
    content = extract_content(html).content_html
    assert "Configure backups" in content
    assert "<pre>backup schedule --daily --retain 30</pre>" in content
    assert "Number of previous snapshots" in content


def _markdown(html, **options):
    return html_to_markdown(extract_content(html, "https://e.com/a", **options).content_html)


_PROSE = "".join(f"<p>Paragraph {i} explains the subject at length, with enough words in it to count as the article itself.</p>" for i in range(6))


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("<p>Before the icon <svg><path d='M0'/></svg>and after the icon there is more to say.</p>", "and after the icon there is more to say."),
        ("<p>Press <button>Go</button> and the rest of this sentence stays.</p>", "and the rest of this sentence stays."),
        (
            '<pre><code class="language-js"><span class="token comment">// keep me</span>\nconst x = arr.<span class="token function">filter</span>(f)</code></pre>',
            "// keep me\nconst x = arr.filter(f)",
        ),
        ('<pre><code class="language-python">def f():\n    return 1</code></pre>', "```python\ndef f():\n    return 1\n```"),
        ("<p>Call <code>pip install x</code> before you start working on it.</p>", "Call `pip install x` before"),
        ("<table><tr><th>Name</th><th>Size</th></tr><tr><td>alpha</td><td>10</td></tr><tr><td>beta</td><td>20</td></tr></table>", "| alpha | 10 |"),
        ('<p>Read <a href="/next">the next part</a> of this long series of articles.</p>', "[the next part](https://e.com/next)"),
    ],
)
def test_article_keeps_its_markup(snippet, expected):
    assert expected in _markdown(f"<html><body><article><h1>Title</h1>{_PROSE}{snippet}{_PROSE}</article></body></html>")


def test_comment_does_not_stop_the_glyph_run_filter():
    tree = cleaner.parse_html("<div><!-- c --><p>heart_outlined heart_filled star_border arrow_left</p><p>Some prose.</p></div>")
    cleaner._strip_icon_font_junk(tree)
    assert tree.text_content().strip().endswith("Some prose.")
    assert "heart" not in tree.xpath("string()")


def test_icon_font_ligatures_are_not_words():
    html = f'<html><body><!-- c --><article><h1>Title</h1>{_PROSE}<p>Save it <i class="material-icons">favorite_border</i> for later reading.</p></article></body></html>'
    markdown = _markdown(html)
    assert "Save it for later reading." in markdown
    assert "_border" not in markdown


def test_css_selector_returns_exactly_what_was_selected():
    html = f'<html lang="de"><head><title>T</title></head><body><nav id="n"><a href="/a">A</a> <a href="/b">B</a></nav><article>{_PROSE}</article></body></html>'
    result = extract_content(html, "https://e.com/", css_selector="nav, nav a")
    assert result.content_html.count(">A</a>") == 1
    assert "Paragraph" not in result.content_html
    assert result.title == "T"


def test_word_count_threshold_leaves_inline_text_and_cells():
    table = "<table><tr><th>k</th><th>v</th></tr><tr><td>one</td><td>1</td></tr></table>"
    html = f"<html><body><article>{_PROSE}<p>tiny</p><p>This one <b>bold</b> word belongs to the sentence.</p>{table}</article></body></html>"
    markdown = _markdown(html, word_count_threshold=4)
    assert "tiny" not in markdown
    assert "**bold** word" in markdown
    assert "| one | 1 |" in markdown


def test_title_is_the_page_name_not_the_longest_part():
    html = f"<html><head><title>Functions - JavaScript | MDN</title></head><body><article><h1>Functions</h1>{_PROSE}</article></body></html>"
    assert extract_content(html, "https://e.com/").title.startswith("Functions")


def test_deeply_nested_page_is_not_cut_off():
    html = f"<html><body>{'<div>' * 300}<article>{_PROSE}<p>The very last sentence.</p></article>{'</div>' * 300}</body></html>"
    assert "The very last sentence." in _markdown(html)


def test_removing_furniture_leaves_sentences_and_code_whole():
    assert "I like it a lot." in cleaner.parse_html(cleaner._strip_ui_chrome("<div><p>I <em>like</em> it a lot.</p></div>")).text_content()
    code = '<pre>x = arr.<span class="hljs-title">filter</span>(f) <span class="token comment"># note</span></pre>'
    assert "x = arr.filter(f) # note" in cleaner.parse_html(cleaner._strip_ui_chrome(f"<div>{code}</div>")).text_content()
    tree = cleaner.parse_html(f'<html><body><div>{code}<p>{"words " * 400}</p><div class="comment-form">Leave a reply</div>tail text</div></body></html>')
    cleaner._strip_noise_by_class(tree)
    text = tree.text_content()
    assert "# note" in text and "tail text" in text and "Leave a reply" not in text


_SELECTOR_PAGE = '<main><div class="price"><p>Total: $42</p></div><p>Plenty of other text on the page.</p></main>'


@pytest.mark.parametrize(
    ("selector", "match"),
    [(".price", "exact"), ("div.price > p.lead", "relaxed"), ("#absent", "none"), (None, None)],
)
def test_selector_match_is_reported(selector, match):
    result = extract_content(_SELECTOR_PAGE, css_selector=selector)
    assert result.selector_match == match
    assert "Total: $42" in result.content_html


@pytest.mark.parametrize("unit", ["<div>word ", "<ul><li>item text here ", "<span>x y "])
def test_deeply_nested_page_is_fast_and_keeps_its_text(unit):
    depth = 4000
    extract_content("<p>warm up</p>")
    started = time.process_time()
    result = extract_content(f"<html><body><p>Start.</p>{unit * depth}</body></html>")
    assert time.process_time() - started < 3
    assert len(result.content_html) > 5000


def test_ordinary_nesting_still_uses_readability(monkeypatch):
    used = []
    real = cleaner.ReadabilityDocument
    monkeypatch.setattr(cleaner, "ReadabilityDocument", lambda *a, **k: used.append(1) or real(*a, **k))
    prose = "<p>A paragraph with a comma, and enough words to be counted as prose by every extractor.</p>" * 8
    extract_content("<div>" * 100 + prose + "</div>" * 100)
    assert used
