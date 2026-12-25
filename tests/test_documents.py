import asyncio
import io
import json
import re
import time
import zipfile
from email.message import EmailMessage

import docx
import fitz
import openpyxl
import pptx
import pytest
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from PIL import Image

from pawgrab.ai import vision
from pawgrab.config import settings
from pawgrab.engine import fetcher
from pawgrab.engine.cleaner import extract_content
from pawgrab.engine.documents import base, service
from pawgrab.engine.documents.base import DocumentError, Limits
from pawgrab.engine.documents.convert import convert_data, dump, load
from pawgrab.engine.documents.detect import detect, is_served_document
from pawgrab.engine.documents.pdf import document_title
from pawgrab.models.document import DocumentOptions
from tests.conftest import LocalHandler

BODY = [(200 + 14 * i, 10, f"Line {i} of ordinary body text that fills the page.") for i in range(12)]


def _pdf(*pages, title="", **save):
    doc = fitz.open()
    for lines in pages:
        page = doc.new_page()
        for top, size, text in lines:
            page.insert_text((72, top), text, fontsize=size)
    if title:
        doc.set_metadata({"title": title, "author": "Jane Doe", "creationDate": "D:20240305101500Z"})
    return doc.tobytes(**save)


def _zip(files, compression=zipfile.ZIP_DEFLATED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return out.getvalue()


def _repack(data, changes):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    return _zip({**files, **{name: change(files.get(name, b"")) for name, change in changes.items()}})


def _saved(document):
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def _docx():
    doc = docx.Document()
    doc.core_properties.title = "Quarterly Plan"
    doc.core_properties.author = "Jane Doe"
    doc.add_heading("Goals", 1)
    paragraph = doc.add_paragraph("Ship the ")
    paragraph.add_run("parser").bold = True
    paragraph.add_run(" & test <it>.")
    doc.add_paragraph("First", style="List Bullet")
    doc.add_paragraph("Nested", style="List Bullet 2")
    doc.add_paragraph("Step", style="List Number")
    table = doc.add_table(rows=3, cols=2)
    for r, row in enumerate([("Item", "Cost"), ("Desk", "200"), ("Chair", "90")]):
        for c, text in enumerate(row):
            table.cell(r, c).text = text
    for tag, text in (("w:ins", "added later"), ("w:del", "struck out")):
        change = OxmlElement(tag)
        run = OxmlElement("w:r")
        node = OxmlElement("w:t" if tag == "w:ins" else "w:delText")
        node.text = text
        run.append(node)
        change.append(run)
        doc.add_paragraph()._p.append(change)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), doc.part.relate_to("https://example.com/spec", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink", is_external=True))
    run = OxmlElement("w:r")
    run.append(node := OxmlElement("w:t"))
    node.text = "the spec"
    link.append(run)
    doc.add_paragraph("See ")._p.append(link)
    return _saved(doc)


def _xlsx():
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Sales"
    for row in (["Region", "Share", "When"], ["North", 0.25, None], ["South", 0.75, None]):
        sheet.append(row)
    sheet["B2"].number_format = sheet["B3"].number_format = "0%"
    sheet["C2"] = __import__("datetime").datetime(2024, 3, 5)
    second = book.create_sheet("Totals")
    second["A1"], second["A2"] = "Sum", "=1+1"
    return _saved(book)


def _pptx():
    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Roadmap"
    frame = slide.placeholders[1].text_frame
    frame.text = "Parser"
    nested = frame.add_paragraph()
    nested.text, nested.level = "Tables", 1
    slide.notes_slide.notes_text_frame.text = "Mention the deadline"
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Budget"
    table = slide.shapes.add_table(2, 2, 0, 3_000_000, 4_000_000, 1_000_000).table
    for r, row in enumerate([("Item", "Cost"), ("Desk", "200")]):
        for c, text in enumerate(row):
            table.cell(r, c).text = text
    return _saved(deck)


_ODF = " ".join(f'xmlns:{name}="urn:oasis:names:tc:opendocument:xmlns:{name}:1.0"' for name in ("office", "text", "table"))


def _odf(kind, body, **extra):
    content = f'<?xml version="1.0"?><office:document-content {_ODF}><office:body>{body}</office:body></office:document-content>'
    return _zip({"mimetype": f"application/vnd.oasis.opendocument.{kind}", "content.xml": content, **extra})


def _odt():
    row = "<table:table-row><table:table-cell><text:p>{}</text:p></table:table-cell><table:table-cell><text:p>{}</text:p></table:table-cell></table:table-row>"
    return _odf(
        "text",
        '<office:text><text:h text:outline-level="2">Minutes</text:h><text:p>We <text:span>met</text:span><text:s text:c="1"/>twice.</text:p>'
        "<text:list><text:list-item><text:p>One</text:p></text:list-item></text:list>"
        f"<table:table>{row.format('Item', 'Cost')}{row.format('Desk', '200')}</table:table></office:text>",
    )


def _epub(chapter="<html><head><title>x</title></head><body><h1>Chapter One</h1><p>It began.</p><script>alert(1)</script></body></html>"):
    return _zip(
        {
            "mimetype": "application/epub+zip",
            "META-INF/container.xml": '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/book.opf"/></rootfiles></container>',
            "OEBPS/book.opf": '<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<metadata><dc:title>The Tale</dc:title><dc:creator>A. Writer</dc:creator>"
            '</metadata><manifest><item id="b" href="two.xhtml"/><item id="a" href="text/one%20a.xhtml"/></manifest>'
            '<spine><itemref idref="a"/><itemref idref="b"/></spine></package>',
            "OEBPS/text/one a.xhtml": chapter,
            "OEBPS/two.xhtml": "<html><body><h1>Chapter Two</h1><p>It ended.</p></body></html>",
        }
    )


def _eml():
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = "Invoice for März", "Ann <ann@example.com>", "bob@example.com"
    message["Date"] = "Tue, 05 Mar 2024 10:15:00 +0000"
    message.set_content("Plain body")
    message.add_alternative("<html><body><p>Please pay <b>now</b>.</p><script>x()</script></body></html>", subtype="html")
    message.add_attachment(b"1234", maintype="application", subtype="pdf", filename="invoice.pdf")
    return message.as_bytes()


NOTEBOOK = json.dumps(
    {
        "nbformat": 4,
        "metadata": {"kernelspec": {"name": "python"}},
        "cells": [
            {"cell_type": "markdown", "source": ["# Analysis\n", "Some *prose*."]},
            {"cell_type": "code", "source": "print(6*7)", "outputs": [{"output_type": "stream", "text": ["42\n"]}, {"output_type": "display_data", "data": {"image/png": "xx"}}]},
        ],
    }
).encode()
RTF = (
    rb"{\rtf1\ansi\ansicpg1252{\fonttbl{\f0 Arial;}}{\info{\title Memo}}{\*\generator Hidden;}\pard Caf\'e9 {\b bold} \u8364?5.\par Second.\par"
    rb"\trowd\cellx100\cellx200\intbl A\cell B\cell\row\trowd\intbl 1\cell 2\cell\row\pard }"
)


async def _post(client, data, name="file", content_type="application/octet-stream", **form):
    return await client.post("/parse/file", files={"file": (name, data, content_type)}, data=form)


def _tables(markdown):
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in markdown.splitlines() if line.startswith("|") and "---" not in line]


async def test_pdf_becomes_headings_paragraphs_and_metadata(client):
    pages = [[(100, 24, "Annual Review"), *BODY], [(100, 16, "Outlook"), *BODY]]
    body = (await _post(client, _pdf(*pages, title="Annual Report"), "r.pdf")).json()
    assert body["success"] and body["title"] == "Annual Report"
    assert body["markdown"].startswith("# Annual Review") and "\n## Outlook" in body["markdown"]
    info = body["document"]
    assert (info["format"], info["page_count"], info["pages_read"], info["author"], info["created"]) == ("pdf", 2, 2, "Jane Doe", "2024-03-05T10:15:00")


async def test_pdf_page_ranges(client):
    data = _pdf(*[[(100, 12, f"Content of sheet number {name}")] for name in ("one", "two", "three", "four")])
    body = (await _post(client, data, pages="2,4-", include_pages="true")).json()
    assert [page["number"] for page in body["document"]["pages"]] == [2, 4]
    assert "two" in body["document"]["pages"][0]["markdown"] and "three" not in body["markdown"]
    assert (await _post(client, data, pages="3-1")).status_code == 422
    empty = (await _post(client, data, pages="9")).json()
    assert empty["success"] and "has 4" in " ".join(empty["warnings"])


def test_pdf_ruled_table_and_link():
    doc = fitz.open()
    page = doc.new_page()
    for r, row in enumerate([("Item", "Cost"), ("Desk", "200"), ("Chair", "90")]):
        for c, text in enumerate(row):
            box = fitz.Rect(72 + c * 120, 200 + r * 24, 192 + c * 120, 224 + r * 24)
            page.draw_rect(box)
            page.insert_text((box.x0 + 4, box.y1 - 8), text)
    page.insert_text((72, 100), "Read the manual before you start any work")
    page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(70, 85, 400, 105), "uri": "https://example.com/manual"})
    html = convert_data(doc.tobytes(), "pdf", Limits()).sections[0].html
    assert html.count("<tr>") == 3 and "<th>Item</th><th>Cost</th>" in html and html.count("Desk") == 1
    assert '<a href="https://example.com/manual">' in html


def test_pdf_running_headers_and_page_numbers_appear_once():
    pages = [[(30, 9, "ACME Confidential"), *BODY, (820, 9, f"Page {n}")] for n in range(1, 5)]
    html = "".join(s.html for s in convert_data(_pdf(*pages), "pdf", Limits()).sections)
    assert html.count("ACME Confidential") == 1 and "Page 2" not in html


def test_pdf_paragraph_lines_are_joined_and_short_lines_kept():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_textbox((72, 72, 400, 160), "The first paragraph runs on for several lines so that it wraps at the right margin of the box, and then it ends here.")
    page.insert_textbox((72, 200, 400, 290), "Jane Doe\n12 High Street\nLondon\nUnited Kingdom of Great Britain")
    first, second = convert_data(doc.tobytes(), "pdf", Limits()).sections[0].html.split("</p>")[:2]
    assert "<br>" not in first and "Jane Doe<br>" in second


def test_one_unreadable_page_does_not_lose_the_others(monkeypatch):
    original = fitz.Page.get_text

    def get_text(page, *args, **kwargs):
        if page.number == 1:
            raise RuntimeError("bad page")
        return original(page, *args, **kwargs)

    data = _pdf(*[[(100, 12, f"The {name} page of text")] for name in ("first", "second", "third")])
    monkeypatch.setattr(fitz.Page, "get_text", get_text)
    document = convert_data(data, "pdf", Limits())
    assert [s.number for s in document.sections] == [1, 3] and "could not be read: 2" in document.warnings[0]


@pytest.mark.parametrize(
    ("metadata", "lines", "expected"),
    [
        ("Annual Report - 2024", BODY, "Annual Report - 2024"),
        ("", [(100, 24, "Attention Is All You Need"), *BODY], "Attention Is All You Need"),
        ("Microsoft Word - draft3.doc", [(100, 24, "Real Heading"), *BODY], "Real Heading"),
        ("untitled", [(60, 40, "7"), (100, 24, "Real Heading"), *BODY], "Real Heading"),
        ("Microsoft Word - Quarterly plan", BODY, "Quarterly plan"),
        ("", BODY, ""),
    ],
)
def test_pdf_title(metadata, lines, expected):
    with fitz.open(stream=_pdf(lines, title=metadata)) as doc:
        assert document_title(doc) == expected


async def test_document_title_reaches_the_page_whole():
    read = await service.convert_document(_pdf(BODY, title="Deep Learning - A Review | Part <2>"), DocumentOptions())
    assert extract_content(read.html).title == "Deep Learning - A Review | Part <2>"


async def test_docx(client):
    body = (await _post(client, _docx(), "plan.docx")).json()
    markdown = body["markdown"]
    assert body["title"] == "Quarterly Plan" and body["document"]["author"] == "Jane Doe"
    assert "# Goals" in markdown and "**parser**" in markdown and "[the spec](https://example.com/spec)" in markdown
    assert "- First\n  - Nested" in markdown and "1. Step" in markdown
    assert ["Desk", "200"] in _tables(markdown)
    assert "added later" in markdown and "struck out" not in markdown


async def test_xlsx_sheets_values_and_missing_results(client):
    body = (await _post(client, _xlsx(), "sales.xlsx", formats="markdown,json,csv")).json()
    assert _tables(body["markdown"])[:2] == [["Region", "Share", "When"], ["North", "25%", "2024-03-05"]]
    assert "## Totals" in body["markdown"] and body["document"]["page_unit"] == "sheet"
    assert "no saved result" in " ".join(body["warnings"])
    assert "North,25%" in body["csv_data"] and body["json_data"]


async def test_pptx_slides_tables_and_notes(client):
    body = (await _post(client, _pptx(), "deck.pptx", include_pages="true")).json()
    markdown = body["markdown"]
    assert "## Roadmap" in markdown and "- Parser\n  - Tables" in markdown and "Mention the deadline" in markdown
    assert ["Desk", "200"] in _tables(markdown)
    assert [page["title"] for page in body["document"]["pages"]] == ["Roadmap", "Budget"]


async def test_open_document_text(client):
    body = (await _post(client, _odt())).json()
    assert body["document"]["format"] == "odt"
    assert "## Minutes" in body["markdown"] and "We met twice." in body["markdown"] and "- One" in body["markdown"]
    assert ["Desk", "200"] in _tables(body["markdown"])


def test_open_document_repeats_are_bounded():
    cell = '<table:table-cell table:number-columns-repeated="999999999"><text:p>x</text:p></table:table-cell>'
    body = f'<office:spreadsheet><table:table table:name="Big"><table:table-row table:number-rows-repeated="999999999">{cell}</table:table-row></table:table></office:spreadsheet>'
    started = time.monotonic()
    document = convert_data(_odf("spreadsheet", body), "ods", Limits())
    assert document.sections[0].html.count("<t") < base.MAX_CELLS * 2 and "too large" in document.warnings[0]
    assert time.monotonic() - started < 10


async def test_epub_in_reading_order(client):
    body = (await _post(client, _epub())).json()
    assert body["title"] == "The Tale" and body["document"]["page_count"] == 2
    assert body["markdown"].index("Chapter One") < body["markdown"].index("Chapter Two") and "alert" not in body["markdown"]


def test_epub_chapters_are_utf8_unless_they_say_otherwise():
    page = '{}<html xmlns="http://www.w3.org/1999/xhtml"><head><title/></head><body><p>Été € ok</p></body></html>'
    for declaration, charset in (("", "utf-8"), ('<?xml version="1.0" encoding="utf-8"?>', "utf-8"), ('<?xml version="1.0" encoding="iso-8859-15"?>', "iso-8859-15")):
        chapter = page.format(declaration).encode(charset)
        assert "<p>Été € ok</p>" in convert_data(_epub(chapter), "epub", Limits()).sections[0].html


async def test_rtf(client):
    body = (await _post(client, RTF, "memo.doc")).json()
    assert body["document"]["format"] == "rtf" and body["title"] == "Memo"
    assert "Café **bold** €5." in body["markdown"] and "Hidden" not in body["markdown"] and "Arial" not in body["markdown"]
    assert ["1", "2"] in _tables(body["markdown"])


async def test_email(client):
    body = (await _post(client, _eml(), "mail", formats="markdown,html")).json()
    assert body["document"]["format"] == "eml" and body["title"] == "Invoice for März"
    assert "Please pay **now**." in body["markdown"] and "invoice.pdf" in body["markdown"] and "x()" not in body["html"]


@pytest.mark.parametrize(
    "body",
    [
        "Content-Type: multipart/mixed; boundary=x\n\nHello there",
        "Content-Type: multipart/mixed; boundary=x\n\n--x\nContent-Type: text/plain\n\nHello there\n--x\nContent-Type: multipart/related; boundary=y\n\ncut",
    ],
)
def test_cut_email_keeps_its_text(body):
    mail = f"From: a@example.com\nTo: b@example.com\nSubject: Hi\n{body}".encode()
    assert "Hello there" in convert_data(mail, "eml", Limits()).sections[0].html


async def test_notebook(client):
    body = (await _post(client, NOTEBOOK, "a.ipynb")).json()
    assert "# Analysis" in body["markdown"] and "```python\nprint(6*7)\n```" in body["markdown"] and "42" in body["markdown"]
    assert "1 picture output" in body["warnings"][0]


@pytest.mark.parametrize(
    ("data", "name", "fmt", "expected"),
    [
        (b'name;city\nAnn;Oslo\nBob;"Rio; BR"\n', "a.csv", "csv", "| Bob | Rio; BR |"),
        (b"name\tcity\nAnn\tOslo\n", "a.tsv", "tsv", "| Ann | Oslo |"),
        ("naïve,café\n1,2\n".encode("cp1252"), "a.csv", "csv", "café"),
        ("Zażółć gęślą jaźń, a potem wróć do domu.\n".encode("cp1250"), "a.txt", "text", "Zażółć gęślą"),
        (b'{"a": [1, 2]}', "a.json", "json", '```json\n{"a": [1, 2]}\n```'),
        (b"# Title\n\n* kept as written\n", "a.md", "markdown", "* kept as written"),
        ("Grüße".encode("utf-16"), "a.txt", "text", "Grüße"),
        (b"plain *text* stays\n", "a.txt", "text", "plain *text* stays"),
        (b"<!doctype html><title>T</title><nav>Menu</nav><article><h1>Hi</h1><p>" + b"Real content here. " * 30 + b"</p></article>", "a.txt", "html", "Real content"),
    ],
)
async def test_text_formats(client, data, name, fmt, expected):
    body = (await _post(client, data, name)).json()
    assert body["document"]["format"] == fmt and expected in body["markdown"]


async def test_markdown_file_as_html_carries_no_script(client):
    body = (await _post(client, b"# Hi\n\n<script>x()</script><a href='javascript:y()' onclick='z()'>go</a>\n", "a.md", formats=["html", "text"])).json()
    assert "<h1>Hi</h1>" in body["html"] and body["title"] == "Hi"
    assert not any(word in body["html"] for word in ("<script", "javascript:", "onclick"))


def test_svg_links_carry_no_script():
    markup = '<svg xmlns:xlink="http://www.w3.org/1999/xlink"><a xlink:href="javascript:x()">a</a></svg><form action="javascript:x()"><button>b</button></form>'
    assert "javascript:" not in base.fragment(markup)


def test_zip_of_countless_members_is_refused_unopened(monkeypatch):
    monkeypatch.setattr("pawgrab.engine.documents.detect.MAX_MEMBERS", 5)
    assert detect(_docx(), "a.docx") == ""


def test_text_box_in_a_word_table_is_read_once():
    box = "<w:p><w:r><w:t>Boxed</w:t></w:r></w:p>"
    run = parse_xml(
        f'<w:r xmlns:w="{qn("w:r")[1:-2]}" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"><mc:AlternateContent>'
        f"<mc:Choice><w:txbxContent>{box}</w:txbxContent></mc:Choice><mc:Fallback><w:txbxContent>{box}</w:txbxContent></mc:Fallback></mc:AlternateContent></w:r>"
    )
    doc = docx.Document()
    doc.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]._p.append(run)
    assert convert_data(_saved(doc), "docx", Limits()).sections[0].html.count("Boxed") == 1


def test_detection_trusts_content_over_the_name():
    assert detect(_pdf(BODY), "photo.png", "image/png") == "pdf"
    assert detect(_docx(), "a.xlsx") == "docx"
    assert detect(_xlsx(), "") == "xlsx"
    assert detect(_zip({"a.txt": "x"}), "a.docx") == ""
    assert detect(b"\0\1\2\3" * 10, "a.txt") == ""
    assert detect(b"A file starts with %PDF-1.7 in its header", "a.txt") == "text"
    assert detect(b"mailer junk\n" + _pdf(BODY), "") == "pdf"
    assert detect(b"[link](x) is not json", "") == "text"


@pytest.mark.parametrize(
    ("mime", "body", "served"),
    [
        ("application/octet-stream", b"%PDF-1.7 x", True),
        ("text/html", b"<html><p>%PDF-1.7 is a header</p></html>", False),
        ("text/plain", b"hello", True),
        ("text/plain", b"<!doctype html><html>", False),
        ("application/json", b"{}", True),
        ("application/xml", b"<rss/>", False),
        ("text/plain", b"A file starts with %PDF-1.7 in its header", True),
        ("application/octet-stream", b"\0\1\2", False),
    ],
)
def test_served_documents(mime, body, served):
    assert is_served_document(mime, "https://example.com/x", body) is served


async def test_unknown_and_legacy_files_are_refused(client):
    legacy = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600 + "WordDocument".encode("utf-16-le")
    for data, word in ((b"\x7fELF\0\0\0", "/parse/formats"), (legacy, ".docx")):
        response = await _post(client, data, "a.docx")
        assert response.status_code == 415 and response.json()["code"] == "unsupported_document" and word in response.json()["error"]


async def test_damaged_and_empty_files(client):
    for data in (b"%PDF-1.7 rubbish", _docx()[:3000], b""):
        response = await _post(client, data, "a.pdf")
        assert response.status_code in (415, 422) and "Traceback" not in response.text


async def test_encrypted_files(client):
    locked = _pdf(BODY, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")
    office = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600 + "EncryptedPackage".encode("utf-16-le")
    for data in (locked, office):
        response = await _post(client, data)
        assert response.status_code == 422 and "password protected" in response.json()["error"]


async def test_zip_bomb_is_refused_before_unpacking(client):
    bomb = _repack(_docx(), {"word/media/pad.xml": lambda _: b"\0" * (40 * 1024 * 1024)})
    assert len(bomb) < 200_000
    response = await _post(client, bomb, "a.docx")
    assert response.status_code == 413 and "ZIP bomb" in response.json()["error"]


async def test_entities_are_never_expanded(client, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET")
    doctype = f'<!DOCTYPE x [<!ENTITY e SYSTEM "file://{secret}"><!ENTITY a "aaaa">]>'.encode()
    hostile = _repack(_docx(), {"word/document.xml": lambda xml: xml.replace(b"<w:document", doctype + b"<w:document", 1).replace(b"First", b"&e;")})
    response = await _post(client, hostile, "a.docx")
    assert response.status_code == 422 and "DOCTYPE" in response.json()["error"]
    chapter = f'<?xml version="1.0"?><!DOCTYPE html [<!ENTITY e SYSTEM "file://{secret}">]><html><body><p>before &e; after</p></body></html>'
    response = await _post(client, _epub(chapter))
    assert response.status_code == 200 and "TOPSECRET" not in response.text


def test_huge_sheet_is_cut_with_a_warning(monkeypatch):
    monkeypatch.setattr("pawgrab.engine.documents.sheets.MAX_CELLS", 100)
    document = convert_data(b"a,b\n" * 500, "csv", Limits())
    assert document.sections[0].html.count("<tr>") == 50 and "rows are missing" in document.warnings[0]


def test_sheet_with_a_wrong_stored_size_is_read_whole():
    data = _repack(_xlsx(), {"xl/worksheets/sheet1.xml": lambda xml: re.sub(rb'<dimension ref="[^"]*"', b'<dimension ref="A1"', xml)})
    assert "<td>75%</td>" in convert_data(data, "xlsx", Limits()).sections[0].html


@pytest.mark.parametrize(
    ("data", "charset", "expected"),
    [
        ("Příliš žluťoučký kůň".encode("cp1250"), "windows-1250", "Příliš žluťoučký kůň"),
        ("こんにちは".encode("iso-2022-jp"), "iso-2022-jp", "こんにちは"),
        ("Žluťoučký".encode(), "iso-8859-1", "Žluťoučký"),
        ("Žluťoučký kůň ".encode() * 20 + b"\xff", "", "Žluťoučký kůň Žluťoučký"),
        (b"plain", "utf-16", "plain"),
        (b"plain", "nonsense", "plain"),
    ],
)
def test_declared_charset_is_used_unless_the_bytes_contradict_it(data, charset, expected):
    assert convert_data(data, "text", Limits(charset=charset)).verbatim["text"].startswith(expected)


async def test_partial_result_is_marked(monkeypatch, no_local_ocr):
    async def transcribe(jpeg):
        raise RuntimeError

    assert convert_data(b"a,b", "csv", Limits(seconds=-1)).incomplete
    monkeypatch.setattr(service, "is_llm_configured", lambda: True)
    monkeypatch.setattr(service, "transcribe", transcribe)
    assert (await service.convert_document(_scan()[0], DocumentOptions(ocr="auto"))).incomplete


async def test_busy_converter_gives_up_in_time(monkeypatch):
    monkeypatch.setattr(service, "_slots", asyncio.Semaphore(0))
    monkeypatch.setattr(service, "_MIN_SECONDS", 0.2)
    document = await service.convert_document(_pdf(BODY), DocumentOptions(), seconds=0)
    assert document.error.kind == "timeout" and "try again later" in str(document.error)


def test_time_limit_stops_a_long_document():
    document = convert_data(_pdf(*[BODY] * 3), "pdf", Limits(seconds=-1))
    assert not document.sections and "too slow" in document.warnings[0]


async def test_macros_are_reported(client):
    main = b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
    changes = {"[Content_Types].xml": lambda xml: xml.replace(main, b"application/vnd.ms-word.document.macroEnabled.main+xml"), "word/vbaProject.bin": lambda _: b"macro"}
    body = (await _post(client, _repack(_docx(), changes), "a.docm")).json()
    assert body["success"] and body["document"]["has_macros"] and "not run" in " ".join(body["warnings"])


async def test_size_caps(client, monkeypatch):
    monkeypatch.setattr(settings, "document_max_bytes", 1024)
    assert (await _post(client, b"x" * 1025)).status_code == 413
    monkeypatch.setattr(settings, "max_request_body_bytes", 500)
    assert (await _post(client, b"x" * 900)).status_code == 413


async def test_bad_options(client):
    assert (await _post(client, b"x", formats="docx")).status_code == 422
    assert (await _post(client, b"x", ocr="maybe")).status_code == 422
    assert (await client.post("/parse/file")).status_code == 422


async def test_missing_package_is_named(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "docx", None)
    monkeypatch.setitem(__import__("sys").modules, "docx.opc.constants", None)
    with pytest.raises(DocumentError, match=r"python-docx.*pawgrab\[documents\]"):
        convert_data(_docx(), "docx", Limits())


async def test_converter_that_dies_is_an_error_not_a_hang(monkeypatch):
    monkeypatch.setattr(service.sys, "executable", "/bin/false")
    read = await service.convert_document(_pdf(BODY), DocumentOptions())
    assert read.error.kind == "unreadable" and not read.html


async def test_converter_gets_no_secrets(monkeypatch):
    monkeypatch.setenv("PAWGRAB_OPENAI_API_KEY", "sk-secret")
    assert "sk-secret" not in str(service._child_env())


def test_result_survives_the_process_boundary():
    document = convert_data(_docx(), "docx", Limits())
    document.scans = [(1, b"\xff\xd8")]
    assert load(dump(document)) == document


async def test_formats_listing(client, monkeypatch):
    monkeypatch.setattr(service, "_local_ocr", lambda: None)
    monkeypatch.setattr(service, "is_llm_configured", lambda: False)
    monkeypatch.setattr(service, "find_spec", lambda name: None if name == "pptx" else object())
    body = (await client.get("/parse/formats")).json()
    formats = {item["format"]: item for item in body["formats"]}
    assert formats["pdf"]["available"] and ".docm" in formats["docx"]["extensions"]
    assert not formats["pptx"]["available"] and "python-pptx" in formats["pptx"]["reason"]
    assert not formats["image"]["available"] and body["ocr"]["local"] is False
    assert body["max_upload_bytes"] == min(settings.document_max_bytes, settings.max_request_body_bytes)


def test_formats_listing_leaves_out_pictures_that_need_a_missing_package(monkeypatch):
    find_spec = service.find_spec
    monkeypatch.setattr(service, "find_spec", lambda name: None if name == "PIL" else find_spec(name))
    image = next(f for f in service.supported_formats().formats if f.format == "image")
    assert ".png" in image.extensions and ".webp" not in image.extensions and "image/avif" not in image.mime_types


def _scan():
    """A PDF whose first page is a picture of text and whose second has real text."""
    with fitz.open(stream=_pdf([(200, 36, "Scanned words")])) as source:
        picture = source[0].get_pixmap(dpi=100).tobytes("png")
    doc = fitz.open(stream=_pdf([], BODY))
    doc[0].insert_image(doc[0].rect, stream=picture)
    return doc.tobytes(), picture


@pytest.fixture
def no_local_ocr(monkeypatch):
    monkeypatch.setattr(service, "_local_ocr", lambda: None)
    monkeypatch.setattr(service, "is_llm_configured", lambda: False)


async def test_scan_without_an_ocr_engine_says_so(client, no_local_ocr):
    scan, picture = _scan()
    body = (await _post(client, scan)).json()
    assert body["success"] and "Line 3" in body["markdown"]
    assert "Pages 1 are pictures" in body["warnings"][0] and "Tesseract" in body["warnings"][0]
    body = (await _post(client, picture, "a.png")).json()
    assert not body["success"] and "no OCR engine" in body["error"] and body["document"]["width"] > 0


async def test_scan_is_read_by_the_configured_llm(client, monkeypatch, no_local_ocr):
    seen = []

    async def transcribe(jpeg):
        with Image.open(io.BytesIO(jpeg)) as image:
            seen.append(image.size)
        return "## Scanned words\n\n<script>x()</script>"

    monkeypatch.setattr(service, "is_llm_configured", lambda: True)
    monkeypatch.setattr(service, "transcribe", transcribe)
    scan, _ = _scan()
    body = (await _post(client, scan, formats=["markdown", "html"])).json()
    assert len(seen) == 1 and max(seen[0]) <= 2000
    assert "## Scanned words" in body["markdown"] and "<script>" not in body["html"]
    assert body["document"]["ocr_pages"] == [1] and body["document"]["ocr_engine"] == "llm"
    body = (await _post(client, scan, ocr="off")).json()
    assert len(seen) == 1 and "OCR is off" in body["warnings"][0]


async def test_llm_that_cannot_see_gives_a_warning(client, monkeypatch, no_local_ocr):
    async def transcribe(jpeg):
        raise RuntimeError("sk-secret is not a vision key")

    monkeypatch.setattr(service, "is_llm_configured", lambda: True)
    monkeypatch.setattr(service, "transcribe", transcribe)
    response = await _post(client, _scan()[0])
    assert "could not read pages 1 (RuntimeError)" in response.text and "sk-secret" not in response.text


class _LLMHandler(LocalHandler):
    def do_POST(self):  # noqa: N802
        self.server.seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        text = "```markdown\n# Read by a model\n```"
        message = {"role": "assistant", "content": text}
        body = {"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": [{"index": 0, "finish_reason": "stop", "message": message}], "message": message}
        self.reply(json.dumps(body), kind="application/json")


async def test_vision_request_reaches_each_kind_of_llm_server(serve, monkeypatch):
    server = serve(_LLMHandler)
    monkeypatch.setattr(settings, "openai_base_url", f"{server.base}/v1")
    monkeypatch.setattr(settings, "openai_api_key", "k")
    monkeypatch.setattr(settings, "ollama_base_url", server.base)
    for provider, path in (("openai", "/v1/chat/completions"), ("ollama", "/api/chat")):
        monkeypatch.setattr(settings, "llm_provider", provider)
        assert vision.is_llm_configured()
        assert await vision.transcribe(b"\xff\xd8picture") == "# Read by a model"
        assert server.seen[-1][0] == path and "/9hwaWN0dXJl" in json.dumps(server.seen[-1][1])


class _FileHandler(LocalHandler):
    def do_GET(self):  # noqa: N802
        content_type, body, status = {
            "/download?id=7": ("application/octet-stream", _docx(), 200),
            "/report.pdf": ("application/pdf", _pdf([(100, 24, "First")] + BODY, [(100, 24, "Second")] + BODY), 200),
            "/notes.txt": ("text/plain; charset=utf-8", b"Short note\n\n* one", 200),
            "/page.md": ("text/html", b"<html><body><article><h1>Web page</h1><p>" + b"It is rendered for people. " * 30 + b"</p></article></body></html>", 200),
            "/locked": ("application/octet-stream", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600 + "EncryptedPackage".encode("utf-16-le"), 200),
            "/missing.pdf": ("application/pdf", _pdf(BODY), 404),
            "/slow.txt": ("text/plain; charset=punycode", b"abc-" + b"a1b2z9" * 100_000, 200),
        }.get(self.path, ("text/html", b"", 404))
        self.reply(body, status, content_type)


@pytest.fixture
async def files(serve, monkeypatch):
    for name, value in (("session_warming", False), ("respect_robots", False)):
        monkeypatch.setattr(settings, name, value)
    fetcher._sessions.clear()
    yield serve(_FileHandler).base
    await fetcher.close_sessions()


async def _scrape(client, url, **fields):
    return (await client.post("/scrape", json={"url": url, "wait_for_js": False, **fields})).json()


async def test_scraped_url_that_returns_a_document(client, files):
    body = await _scrape(client, f"{files}/download?id=7")
    assert body["success"] and "# Goals" in body["markdown"] and ["Desk", "200"] in _tables(body["markdown"])
    assert body["document"]["format"] == "docx" and body["metadata"]["title"] == "Quarterly Plan"


async def test_scraped_pdf_takes_document_options(client, files):
    body = await _scrape(client, f"{files}/report.pdf", document={"pages": "2", "include_pages": True}, formats=["markdown", "text"])
    assert "Second" in body["markdown"] and "First" not in body["markdown"]
    assert body["document"]["pages_read"] == 1 and body["document"]["filename"] == "report.pdf"


async def test_scraped_text_is_kept_verbatim_and_pages_stay_pages(client, files):
    body = await _scrape(client, f"{files}/notes.txt")
    assert body["success"] and body["markdown"] == "Short note\n\n* one"
    body = await _scrape(client, f"{files}/page.md")
    assert body["document"] is None and "rendered for people" in body["markdown"]


async def test_scraped_document_that_cannot_be_read(client, files):
    body = await _scrape(client, f"{files}/locked")
    assert not body["success"] and "password protected" in body["error"]
    body = await _scrape(client, f"{files}/missing.pdf")
    assert not body["success"] and body["document"] is None and "404" in body["error"]


async def test_charset_that_is_a_python_codec_is_ignored(client, files):
    started = time.monotonic()
    body = await _scrape(client, f"{files}/slow.txt")
    assert body["success"] and body["markdown"].startswith("abc-a1b2z9") and time.monotonic() - started < 10
    assert not convert_data(b"C:\\new", "text", Limits(charset="unicode_escape")).verbatim["text"].count("\n")


def test_legacy_workbook():
    pytest.importorskip("xlrd")
    xlwt = pytest.importorskip("xlwt")
    book = xlwt.Workbook()
    sheet = book.add_sheet("Old")
    for r, row in enumerate([("Item", "Cost"), ("Desk", 200)]):
        for c, value in enumerate(row):
            sheet.write(r, c, value)
    data = _saved(book)
    assert detect(data) == "xls"
    assert "<td>Desk</td><td>200</td>" in convert_data(data, "xls", Limits()).sections[0].html


async def test_local_ocr(client):
    service._local_ocr.cache_clear()
    if not service._local_ocr():
        pytest.skip("no local OCR engine")
    scan, picture = _scan()
    body = (await _post(client, scan, ocr="local")).json()
    assert "Scanned words" in body["markdown"] and body["document"]["ocr_engine"] == "local" and body["document"]["ocr_pages"] == [1]
    assert "Scanned words" in (await _post(client, picture, "a.png")).json()["markdown"]
