import fitz
import pytest

from pawgrab.engine.cleaner import extract_content
from pawgrab.engine.pdf_extractor import (
    _MAX_PDF_SIZE,
    extract_pdf_text,
    is_pdf_content,
    pdf_text_to_html,
    pdf_title,
)


class TestIsPdfContent:
    def test_content_type_application_pdf(self):
        assert is_pdf_content("application/pdf", "https://example.com/doc") is True

    def test_content_type_with_charset(self):
        assert is_pdf_content("application/pdf; charset=utf-8", "https://example.com/doc") is True

    def test_url_extension(self):
        assert is_pdf_content("", "https://example.com/paper.pdf") is True

    def test_url_extension_case_insensitive(self):
        assert is_pdf_content("", "https://example.com/paper.PDF") is True

    def test_not_pdf(self):
        assert is_pdf_content("text/html", "https://example.com/page") is False

    def test_empty_inputs(self):
        assert is_pdf_content("", "") is False


class TestExtractPdfText:
    def test_real_pdf_extraction(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), "Hello PDF World")
        pdf_bytes = doc.tobytes()
        doc.close()
        text, warning = extract_pdf_text(pdf_bytes)
        assert "Hello PDF World" in text
        assert warning is None

    def test_empty_pdf(self):
        doc = fitz.open()
        doc.new_page()
        pdf_bytes = doc.tobytes()
        doc.close()
        text, warning = extract_pdf_text(pdf_bytes)
        assert text == ""
        assert "no extractable text" in warning

    def test_oversized_pdf(self):
        huge = b"%" * (_MAX_PDF_SIZE + 1)
        text, warning = extract_pdf_text(huge)
        assert text == ""
        assert "too large" in warning

    def test_corrupted_pdf(self):
        text, warning = extract_pdf_text(b"not a pdf at all")
        assert text == ""
        assert warning is not None


class TestPdfTextToHtml:
    def test_wraps_paragraphs(self):
        html = pdf_text_to_html("First paragraph\n\nSecond paragraph")
        assert "<p>First paragraph</p>" in html
        assert "<p>Second paragraph</p>" in html
        assert "<html>" in html

    def test_escapes_html(self):
        html = pdf_text_to_html("x < y & z > w")
        assert "&lt;" in html
        assert "&amp;" in html
        assert "&gt;" in html

    def test_empty_text(self):
        html = pdf_text_to_html("")
        assert "<html>" in html
        assert "<body>" in html


def _pdf(*pages):
    doc = fitz.open()
    for boxes in pages:
        page = doc.new_page()
        for top, text in boxes:
            page.insert_textbox((72, top, 400, top + 90), text)
    return doc.tobytes()


def test_paragraphs_and_short_lines_survive_to_html():
    prose = "The first paragraph runs on for several lines so that it wraps at the right margin of the box, and then it ends here."
    text, warning = extract_pdf_text(_pdf([(72, prose), (200, "Jane Doe\n12 High Street\nLondon\nUnited Kingdom of Great Britain")]))
    assert warning is None
    html = pdf_text_to_html(text)
    assert html.count("<p>") == 2
    assert "Jane Doe<br>" in html
    assert "<br>" not in html.split("</p>")[0]


def test_one_unreadable_page_does_not_lose_the_others(monkeypatch):
    original = fitz.Page.get_text

    def get_text(page, *args, **kwargs):
        if page.number == 1:
            raise RuntimeError("bad page")
        return original(page, *args, **kwargs)

    monkeypatch.setattr(fitz.Page, "get_text", get_text)
    text, warning = extract_pdf_text(_pdf([(72, "first")], [(72, "second")], [(72, "third")]))
    assert text == "first\n\nthird"
    assert "2" in warning


def _titled_pdf(metadata_title, *lines):
    doc = fitz.open()
    page = doc.new_page()
    for top, size, text in lines:
        page.insert_text((72, top), text, fontsize=size)
    doc.set_metadata({"title": metadata_title})
    return doc.tobytes()


_BODY = [(200 + 14 * i, 10, f"Line {i} of ordinary body text that fills the page.") for i in range(12)]


@pytest.mark.parametrize(
    ("metadata", "lines", "expected"),
    [
        ("Annual Report - 2024", _BODY, "Annual Report - 2024"),
        ("", [(100, 24, "Attention Is All You Need"), *_BODY], "Attention Is All You Need"),
        ("Microsoft Word - draft3.doc", [(100, 24, "Real Heading"), *_BODY], "Real Heading"),
        ("untitled", [(60, 40, "7"), (100, 24, "Real Heading"), *_BODY], "Real Heading"),
        ("Microsoft Word - Quarterly plan", _BODY, "Quarterly plan"),
        ("", _BODY, ""),
    ],
)
def test_pdf_title(metadata, lines, expected):
    assert pdf_title(_titled_pdf(metadata, *lines)) == expected


def test_pdf_title_of_a_broken_file():
    assert pdf_title(b"not a pdf") == ""


@pytest.mark.parametrize("title", ["Deep Learning - A Review | Part <2>", ""])
def test_pdf_title_reaches_the_result_whole(title):
    assert extract_content(pdf_text_to_html("Some text.", title)).title == (title or "PDF Document")
