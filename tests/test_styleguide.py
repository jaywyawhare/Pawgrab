from pawgrab.engine.css import StyleSheets, media_applies
from pawgrab.engine.styleguide import Facts, build_styleguide, read_measured, read_stylesheets
from pawgrab.utils.color import find_color, parse_color, to_hex
from pawgrab.utils.text import make_soup

HTML = """<html class="light"><body><h1>Title of the page</h1><p class="lead">A paragraph long enough to count as body text.</p>
<p>Another paragraph long enough to count as body text.</p><a class="btn btn-main">Buy</a><a class="btn">Read more</a>
<input type="email"><input type="hidden"><div class="card">Something worth twenty letters or more</div></body></html>"""


def _sheets(*css):
    sheets = StyleSheets()
    for text in css:
        sheets.add(text, "https://a.test/css/site.css")
    return sheets


def _guide(css, html=HTML):
    sheets = _sheets(css)
    return build_styleguide(read_stylesheets(html, sheets), sheets)


def _style(css, html, selector):
    return _sheets(css).computed(make_soup(html).select_one(selector))


def test_guide_from_stylesheets():
    guide = _guide(
        """@font-face{font-family:Inter;src:url("../f/inter.woff2") format("woff2"),url(../f/inter.ttf);font-weight:100 900}
        html{font-size:62.5%} body{font:400 1.6rem/1.5 Inter,sans-serif;color:#222;background:#fff} h1{font-size:4rem;letter-spacing:-.02em}
        .btn{padding:1rem 2rem;border:1px solid #0d9488;border-radius:4px;background:#fff;color:#0d9488} .btn-main{background:#0d9488;color:#fff} .btn:hover{background:red}
        input{border:1px solid #ccc;padding:8px} .card{box-shadow:0 1px 2px rgb(0 0 0/.2);border-radius:12px;padding:24px}"""
    )
    h1, body = guide["typography"]["h1"], guide["typography"]["body"]
    assert (h1.font_size, h1.letter_spacing, body.font_size, body.line_height, body.font_family) == ("40px", "-0.8px", "16px", "24px", "Inter")
    parts = guide["components"]
    assert (parts.button_primary.background_color, parts.button_primary.padding, parts.button_primary.border) == ("#0d9488", "10px 20px", "1px solid #0d9488")
    assert parts.button_secondary.color == "#0d9488" and parts.input.border == "1px solid #cccccc"
    assert parts.card.box_shadow and "border-radius: 12px;" in parts.card.css
    assert {"primary": "#0d9488", "background": "#ffffff", "text": "#222222"}.items() <= {c.role: c.hex for c in guide["colors"]}.items()
    assert [(f.family, f.source, f.faces[0].url, f.faces[0].weight) for f in guide["fonts"]] == [("Inter", "hosted", "https://a.test/f/inter.woff2", "100 900")]
    assert guide["mode"] == "light" and {r.value for r in guide["radii"]} == {"4px", "12px"}


def test_nothing_is_reported_for_an_unstyled_page():
    guide = _guide("")
    assert guide["colors"] == guide["fonts"] == guide["radii"] == guide["shadows"] == guide["spacing"] == [] and guide["mode"] is None
    assert guide["typography"] == {} and not any(dict(guide["components"]).values())


def test_cascade_follows_specificity_layers_importance_and_media():
    html = "<html><body><p id='x' class='a'>t</p></body></html>"
    css = "@layer base,theme; @layer theme{p{color:#111}} @layer base{#x{color:#222}}"
    assert _style(css, html, "p")["color"] == "#111"
    assert _style("p{color:#111!important} #x{color:#222}", html, "p")["color"] == "#111"
    assert _style("p{color:#111} @media (max-width:600px){p{color:#222}} @media (prefers-color-scheme:dark){p{color:#333}}", html, "p")["color"] == "#111"
    assert _style("p{color:var(--b,#444)} body{--a:#123456;--b:var(--a)}", html, "p")["color"] == "#123456"
    assert "color" not in _style("p{color:var(--a)} body{--a:var(--b);--b:var(--a)}", html, "p")
    assert media_applies("screen and (min-width: 768px)") and not media_applies("print")


def test_damaged_css_does_not_stop_the_rest():
    assert _style("p{color:#111} } {{ @media{ ; .x:::y{} p>>>q{} }} p{font-weight:bold", "<html><body><p>t</p></body></html>", "p").items() >= {"color": "#111"}.items()


def test_colors_in_every_notation():
    same = ("#ff0000", "#f00", "red", "rgb(255, 0, 0)", "rgb(100% 0% 0% / 1)", "hsl(0 100% 50%)", "oklch(0.62796 0.25768 29.234)", "color(srgb 1 0 0)")
    assert {to_hex(parse_color(value)) for value in same} == {"#ff0000"}
    assert to_hex(parse_color("rgba(0,0,0,.5)")) == "#00000080"
    assert [parse_color(v) for v in (None, "", "inherit", "var(--x)", "rgb()", "#12", "color(display-p3 1 0 0)")] == [None] * 7
    assert find_color("url(red.png) no-repeat #abcdef") == "#abcdef"


def test_measurements_of_an_unexpected_shape_are_ignored():
    assert [read_measured(raw) for raw in (None, [], {"roles": 1}, {"roles": {}})] == [None] * 4
    facts = read_measured(
        {
            "roles": {"h1": [{"style": {"color": "rgb(1, 2, 3)", "font-size": 4}}, 7]},
            "tallies": {"radius": [["4px", 2], ["x"]]},
            "logos": [{"value": 1}],
            "background": "rgb(0, 0, 0)",
        }
    )
    assert facts.roles["h1"] == [{"style": {"color": "rgb(1, 2, 3)"}, "count": 1, "weight": 1.0}]
    assert facts.tallies == {"radius": [("4px", 2.0)]} and facts.logos == []
    assert build_styleguide(facts, StyleSheets())["mode"] == "dark"


def test_unpainted_background_is_marked_as_the_browser_default():
    guide = build_styleguide(Facts("computed", (255, 255, 255, 1.0), background_stated=False), StyleSheets())
    background = guide["colors"][0]
    assert background.role == "background" and background.sources == ["browser default"] and background.confidence < 0.6


def test_modern_font_file_is_preferred_over_a_legacy_one():
    from pawgrab.engine.styleguide import _font_age

    sources = [("https://a.com/f.eot?#iefix", "embedded-opentype"), ("https://a.com/f.woff", "woff"), ("https://a.com/f.ttf", None)]
    assert min(sources, key=_font_age)[0].endswith(".woff")
    assert min([*sources, ("https://a.com/f.woff2", None)], key=_font_age)[0].endswith(".woff2")
