import json

from pawgrab.engine import cleaner
from pawgrab.engine.converter import html_to_text


def test_catalog_copy_requires_prose_and_a_catalog_signal(monkeypatch):
    paragraphs = [
        "A fixed focal length lens is typically smaller and lighter than a zoom lens. Its wider maximum aperture can help when photographing in low light.",
        "A wide-angle lens keeps more of the surrounding area in view. This is useful in cramped interiors where you cannot step farther away from the subject.",
        "For wildlife at a distance, a telephoto lens narrows the field of view. Look for an optical stabilizer when you intend to shoot without a tripod.",
    ]
    copy = "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
    schema = json.dumps({"@type": "ItemList", "itemListElement": []})
    monkeypatch.setattr(cleaner, "_trafilatura_html", lambda *_args, **_kwargs: "")
    html = f"""
        <script type="application/ld+json">{schema}</script>
        <main><h1>Camera lenses</h1><ul><li>Compare prices</li></ul></main>
        <section class="seo-text"><h2>Choosing a lens</h2>{copy}</section>
    """

    text = html_to_text(cleaner.extract_content(html).content_html)

    assert "Choosing a lens" in text
    assert all(paragraph in text for paragraph in paragraphs)
    assert "Compare prices" not in text


def test_native_prose_recovers_sibling_sections(monkeypatch):
    paragraphs = [
        "Residents start by collecting fallen branches and leaves from the paths. The material is sorted beside the tool shed before the volunteer crew opens the composting bays. "
        "They set aside any woody material that needs to be chipped.",
        "A layer of dry material goes into each empty bay. The volunteers break larger branches into pieces and fill the spaces between the pieces "
        "with leaves collected from the paths.",
        "The crew checks the moisture after rain and turns the pile when the center gets warm. Finished compost is screened and spread on the community garden beds "
        "the following spring.",
    ]
    short = f"<p>{paragraphs[0]}</p>"
    monkeypatch.setattr(cleaner, "_trafilatura_html", lambda *_args, **_kwargs: short)
    monkeypatch.setattr(cleaner.ReadabilityDocument, "summary", lambda *_args, **_kwargs: short)
    sections = "".join(f"<div><p>{paragraph}</p></div>" for paragraph in paragraphs)
    html = f"<html><body><nav>Community production directory</nav><div>{sections}</div></body></html>"

    text = html_to_text(cleaner.extract_content(html).content_html)

    assert all(paragraph in text for paragraph in paragraphs)
    assert "Community production directory" not in text


def test_article_body_metadata_recovers_prose_omitted_by_first_candidate(monkeypatch):
    paragraphs = [
        "At the start of the survey, the researchers drew a map of the salt marsh. They marked channels where the spring tide had carried new sediment inland. "
        "Volunteers then set numbered stakes along the banks and measured their distance from the channel.",
        "After three months, the researchers returned to measure the new shoreline. The survey showed that sediment had built up near narrow bends in the channel. "
        "The team measured the depth next to each stake and entered the readings on a paper field sheet. "
        "Volunteers photographed the marsh from the same lookout as the spring survey.",
        "Next season the team will repeat the measurements after the autumn storms. They will compare the results with "
        "the original survey to estimate how much of the sediment remains. "
        "They will also share the maps and field notes with local conservation groups so volunteers can continue the comparison in future seasons.",
    ]
    short = f"<p>{paragraphs[0]}</p>"
    monkeypatch.setattr(cleaner, "_trafilatura_html", lambda *_args, **_kwargs: short)
    body = "\n\n".join(paragraphs)
    schema = json.dumps({"@type": "Article", "articleBody": body})
    visible = "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
    html = f'<html><head><script type="application/ld+json">{schema}</script></head><body><article>{visible}</article></body></html>'

    assert html_to_text(cleaner.extract_content(html).content_html).split() == body.split()


def test_short_precision_candidate_keeps_other_sections_of_a_modular_page(monkeypatch):
    intro = (
        "The garden team restores corners of the neighborhood that have lost their tree cover. "
        "Volunteers identify spots that get enough rain and leave space for people to use the footpaths. "
        "They visit each location twice before planting. The crew keeps a record of soil compaction and traffic at each corner. "
        "The final planting plan is shared with residents at an open meeting so they can raise concerns before work begins."
    )
    detail = (
        "The team picks native trees that can tolerate the salt used in winter. "
        "In spring, the crew measures the width of each planting strip and checks for utilities before digging. "
        "After planting, nearby residents share watering duties for the first two summers."
    )
    precision_html = f"<p>{intro}</p>"
    balanced = precision_html + f"<p>{detail}</p>"
    monkeypatch.setattr(cleaner, "_trafilatura_html", lambda *_args, precision=False, **_kwargs: precision_html if precision else balanced)
    html = f'<meta property="og:type" content="article"><article><h1>Neighborhood tree planting</h1>{balanced}</article>'

    text = html_to_text(cleaner.extract_content(html).content_html)

    assert intro in text and detail in text


def test_product_description_can_replace_a_long_store_fragment(monkeypatch):
    description = (
        "The utility rack bolts to standard wall studs and holds four garden tools. "
        "Its steel brackets are powder coated for sheds and unheated garages. "
        "The mounting holes are spaced sixteen inches apart. A detachable tray catches water and dirt below the tools."
    )
    sales = "Sign up for exclusive member discounts and browse customer reviews of our popular kitchen storage accessories. " * 25
    monkeypatch.setattr(cleaner, "_trafilatura_html", lambda *_args, **_kwargs: f"<p>{sales}</p>")
    html = f"""
        <meta property="og:type" content="product">
        <div class="product-description"><p>{description}</p></div>
        <div>{sales}</div>
    """

    text = html_to_text(cleaner.extract_content(html).content_html)

    assert text == description
