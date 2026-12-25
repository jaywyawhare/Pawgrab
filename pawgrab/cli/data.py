from __future__ import annotations

import sys
from enum import StrEnum
from io import BytesIO
from pathlib import Path

import typer

from pawgrab.cli.common import build, choices, emit, errors, fail, print_content, print_table, read_json, run
from pawgrab.cli.remote import write
from pawgrab.models.answer import AnswerRequest
from pawgrab.models.brand import BrandLogo, BrandRequest, StyleguideRequest
from pawgrab.models.common import OutputFormat
from pawgrab.models.crawl import SitemapMode
from pawgrab.models.document import DocumentOptions, OcrMode
from pawgrab.models.map import MapRequest
from pawgrab.models.product import ProductRequest
from pawgrab.models.search import SearchRequest
from pawgrab.models.sites import SiteRequest

app = typer.Typer()
Vertical = choices(SearchRequest, "vertical")
DeveloperType = choices(SearchRequest, "developer_types")
TimeRange = choices(SearchRequest, "time_range")
Sort = choices(SearchRequest, "sort")
Depth = choices(AnswerRequest, "depth")
LogoType = choices(BrandLogo, "type")
Relation = StrEnum("Relation", ["SIMILAR", "CITATIONS", "REFERENCES"])
Background = StrEnum("Background", ["LIGHT", "DARK"])

_INCLUDE = typer.Option(None, "--include-domain", help="Only use this domain and its subdomains; repeatable")
_EXCLUDE = typer.Option(None, "--exclude-domain", help="Leave out this domain and its subdomains; repeatable")
_REGION = typer.Option("us-en", "--region", help="Region and language of the search, e.g. uk-en")
_SITE_TIMEOUT = typer.Option(60_000, "--timeout", min=5_000, max=120_000, help="Timeout in milliseconds")
_FRESH = typer.Option(False, "--fresh", help="Skip the stored answer and read the site again")


def _target(value: str) -> dict[str, str]:
    """Whether a brand target is a page, an email address or a domain."""
    if value.startswith(("http://", "https://")):
        return {"url": value}
    return {"email": value} if "@" in value else {"domain": value}


@app.command()
def search(
    query: str = typer.Argument(..., help="Search query"),
    also: list[str] = typer.Option(None, "--also", help="Another query to run and merge into the results; repeatable, up to 4"),
    vertical: Vertical = typer.Option("web", "--vertical", "-v", help="What to search"),
    developer_type: list[DeveloperType] = typer.Option(None, "--type", help="With --vertical developer, the kinds to search; repeatable (default: all)"),
    limit: int = typer.Option(5, "--limit", "-n", min=1, max=10, help="Number of results"),
    page: int = typer.Option(1, "--page", min=1, max=20, help="Result page"),
    time_range: TimeRange | None = typer.Option(None, "--time-range", "-t", help="Only recent results"),
    from_date: str | None = typer.Option(None, "--from", help="Earliest publication date, YYYY-MM-DD; for news, papers and government"),
    to_date: str | None = typer.Option(None, "--to", help="Latest publication date, YYYY-MM-DD; for news, papers and government"),
    sort: Sort = typer.Option("relevance", "--sort", help="Order of the results; date is not for --vertical web"),
    region: str = _REGION,
    include_domain: list[str] = _INCLUDE,
    exclude_domain: list[str] = _EXCLUDE,
    highlights: bool = typer.Option(False, "--highlights", help="Read each result and add the passages that match best"),
    scrape: bool = typer.Option(False, "--scrape", help="Also return the markdown of each result page"),
):
    """Search the web, news, papers, developer sources or government sites and print the results as JSON."""
    from pawgrab.api.search import search as handler

    request = build(
        SearchRequest,
        query=query,
        queries=also,
        vertical=vertical,
        developer_types=developer_type,
        num_results=limit,
        page=page,
        time_range=time_range,
        from_date=from_date,
        to_date=to_date,
        sort=sort,
        region=region,
        include_domains=include_domain,
        exclude_domains=exclude_domain,
        highlights=highlights,
        scrape=scrape,
    )
    emit(run(lambda: handler(request)))


@app.command()
def answer(
    question: str = typer.Argument(..., help="What to find out"),
    url: list[str] = typer.Option(None, "--url", "-u", help="Page to read before any search result; repeatable, up to 10"),
    schema: str | None = typer.Option(None, "--schema", help="JSON schema for a structured answer, as JSON or @file; prints JSON"),
    depth: Depth = typer.Option("standard", "--depth", "-d", help="How much to read: up to 4, 8 or 16 pages"),
    time_range: TimeRange | None = typer.Option(None, "--time-range", "-t", help="Only search recent pages"),
    region: str = _REGION,
    include_domain: list[str] = _INCLUDE,
    exclude_domain: list[str] = _EXCLUDE,
    timeout: int | None = typer.Option(None, "--timeout", min=5_000, max=300_000, help="Deadline in milliseconds (default: 30000, 60000 or 150000 by depth)"),
    json_output: bool = typer.Option(False, "--json", help="Print the whole response as JSON"),
):
    """Answer a question from web pages, with numbered citations. Needs a language model."""
    from pawgrab.api.answer import answer as handler

    request = build(
        AnswerRequest,
        question=question,
        urls=url,
        json_schema=read_json(schema, "--schema"),
        depth=depth,
        time_range=time_range,
        region=region,
        include_domains=include_domain,
        exclude_domains=exclude_domain,
        timeout=timeout,
    )
    response = run(lambda: handler(request))
    if json_output or schema or not response.answer:
        emit(response)
        return
    typer.echo(response.answer)
    if response.citations:
        typer.echo("\n" + "\n".join(f"[{c.number}] {c.title} - {c.url}" if c.title else f"[{c.number}] {c.url}" for c in response.citations))
    for statement in response.unsupported:
        typer.echo(f"Not backed by a source: {statement}", err=True)
    for warning in response.warnings:
        typer.echo(f"Warning: {warning}", err=True)


@app.command()
def paper(
    id: str = typer.Argument(..., help="arxiv:1706.03762, doi:10.1038/x, pmid:34265844, pmcid:PMC8371605, openalex:W3177828909, or a link to the paper"),
    query: str | None = typer.Option(None, "--query", "-q", help="Return the passages of the paper that match, or rank related papers by this"),
    related: Relation | None = typer.Option(None, "--related", "-r", help="List papers similar to it, citing it, or cited by it"),
    limit: int | None = typer.Option(None, "--limit", "-n", min=1, max=50, help="Most passages (default 5, up to 20) or related papers (default 10, up to 50)"),
):
    """Look up a research paper, search inside its text, or list related papers."""
    from pawgrab.api.papers import read_paper
    from pawgrab.api.papers import related as related_papers

    if related:
        emit(run(lambda: related_papers(id, related.value, query, limit or 10)))
        return
    if limit and limit > 20:
        raise typer.BadParameter("--limit is at most 20 without --related")
    emit(run(lambda: read_paper(id, query, limit or 5)))


@app.command()
def brand(
    target: str = typer.Argument(..., help="Domain, page URL or work email address"),
    timeout: int = _SITE_TIMEOUT,
    fresh: bool = _FRESH,
):
    """Print a brand's name, logos, colors, fonts, social profiles and contact details as JSON."""
    from pawgrab.api.brand import brand as handler

    request = build(BrandRequest, **_target(target), timeout=timeout, cache_ttl=0 if fresh else None)
    emit(run(lambda: handler(request)))


@app.command()
def styleguide(
    target: str = typer.Argument(..., help="Domain or page URL"),
    timeout: int = _SITE_TIMEOUT,
    fresh: bool = _FRESH,
):
    """Print a page's typography, colors, spacing, shadows and component styles as JSON."""
    from pawgrab.api.brand import styleguide as handler

    kind = "url" if "url" in _target(target) else "domain"
    request = build(StyleguideRequest, **{kind: target}, timeout=timeout, cache_ttl=0 if fresh else None)
    emit(run(lambda: handler(request)))


@app.command()
def logo(
    domain: str = typer.Argument(..., help="Domain, e.g. example.com"),
    out: str | None = typer.Option(None, "--out", "-o", help="Output path, or '-' for stdout (default: the domain with the image's extension)"),
    type: LogoType | None = typer.Option(None, "--type", help="Only the site's logo or only its icon (default: the best of both)"),
    background: Background = typer.Option("light", "--background", "-b", help="Background the image will be shown on"),
):
    """Save the image that best represents a domain."""
    from pawgrab.api.brand import logo as handler
    from pawgrab.models.brand import normalize_domain

    response = run(lambda: handler(domain, type and type.value, background.value))
    kind = response.media_type.partition("/")[2]
    write(response.body, out or f"{normalize_domain(domain)}.{ {'svg+xml': 'svg', 'x-icon': 'ico'}.get(kind, kind) }")


@app.command()
def product(
    url: str = typer.Argument(..., help="URL of a product page"),
    js: bool | None = typer.Option(None, "--js/--no-js", help="Force or skip JavaScript rendering (default: auto-detect)"),
    language: str | None = typer.Option(None, "--language", help="Accept-Language to send, which some shops use to choose the market, e.g. de-DE"),
    timeout: int = typer.Option(30_000, "--timeout", min=1_000, max=120_000, help="Timeout in milliseconds"),
):
    """Print a product page's name, price, stock, rating, identifiers, images and variants as JSON."""
    from pawgrab.api.product import product as handler

    request = build(ProductRequest, url=url, wait_for_js=js, timeout=timeout, headers={"Accept-Language": language} if language else None)
    emit(run(lambda: handler(request)))


@app.command()
def site(
    url: str = typer.Argument(..., help="URL of a page listed by `pawgrab sites`"),
    limit: int = typer.Option(50, "--limit", "-n", min=1, max=500, help="Most items where the page has a list, such as reviews or comments"),
    parser: str | None = typer.Option(None, "--parser", help="Parser name from `pawgrab sites` (default: the best match)"),
):
    """Print a known public page, such as an app, package, question or post, as structured JSON."""
    from pawgrab.api.sites import extract_site

    request = build(SiteRequest, url=url, limit=limit, parser=parser)
    emit(run(lambda: extract_site(request)))


@app.command()
def sites(json_output: bool = typer.Option(False, "--json", help="Print the list as JSON")):
    """List the pages that `pawgrab site` can read."""
    from pawgrab.api.sites import list_sites

    found = run(list_sites)
    if json_output:
        emit(found)
        return
    print_table(("Parser", "Reads", "Example"), ((entry.name, entry.description, entry.example) for entry in found.parsers))


@app.command()
def parse(
    file: str = typer.Argument(..., help="Document to read, or '-' for stdin"),
    format: OutputFormat = typer.Option("markdown", "--format", "-f", help="Output format"),
    pages: str | None = typer.Option(None, "--pages", help="Pages, slides or sheets to read, e.g. 1-5,8,12-"),
    ocr: OcrMode = typer.Option("auto", "--ocr", help="Reading of scans: off, the local engine, auto (local, else the language model) or force (every page)"),
    whole_page: bool = typer.Option(False, "--whole-page", help="For HTML files, keep everything, not only the main content"),
    json_output: bool = typer.Option(False, "--json", help="Print the whole response, with each page on its own, as JSON"),
):
    """Convert a document on disk: PDF, Office, OpenDocument, e-book, spreadsheet, e-mail, notebook, image, HTML or text."""
    from fastapi import UploadFile

    from pawgrab.api.documents import parse_file

    options = build(DocumentOptions, pages=pages, ocr=ocr, include_pages=json_output)
    try:
        data = sys.stdin.buffer.read() if file == "-" else Path(file).read_bytes()
    except OSError as exc:
        raise typer.BadParameter(f"{file} is not readable: {exc.strerror}") from None
    upload = UploadFile(BytesIO(data), filename="" if file == "-" else Path(file).name)
    response = run(lambda: parse_file(upload, [format.value], options.pages, options.ocr, options.include_pages, not whole_page))
    if json_output:
        emit(response)
        return
    for warning in response.warnings:
        typer.echo(f"Warning: {warning}", err=True)
    if not response.success:
        raise fail(response.error or "the document could not be read")
    print_content(response, format)


@app.command()
def formats(json_output: bool = typer.Option(False, "--json", help="Print the list, the OCR engines and the limits as JSON")):
    """List the file formats that `pawgrab parse` can read here."""
    from pawgrab.engine.documents.service import supported_formats

    found = supported_formats()
    if json_output:
        emit(found)
        return
    print_table(("Format", "Extensions", "Available"), ((entry.format, " ".join(entry.extensions), entry.reason or "yes") for entry in found.formats))


@app.command("map")
def map_site(
    url: str = typer.Argument(..., help="URL of the site"),
    limit: int = typer.Option(5_000, "--limit", "-n", min=1, max=10_000, help="Most URLs to print"),
    search: str | None = typer.Option(None, "--search", "-s", help="Rank the URLs by relevance to this text"),
    sitemap: SitemapMode | None = typer.Option(
        None, "--sitemap", help="Use the sitemap and page links, page links only, or the sitemap only (default: page links if there is no sitemap)"
    ),
    include_path: list[str] = typer.Option(None, "--include-path", help="Only paths matching this regular expression; repeatable"),
    exclude_path: list[str] = typer.Option(None, "--exclude-path", help="Leave out paths matching this regular expression; repeatable"),
    subdomains: bool = typer.Option(False, "--subdomains", help="Include URLs of subdomains"),
    ignore_query: bool = typer.Option(False, "--ignore-query", help="Drop query strings and print each path once"),
    details: bool = typer.Option(False, "--details", help="Add the title, description and modification date known for each URL; prints JSON"),
    json_output: bool = typer.Option(False, "--json", help="Print the whole response as JSON"),
):
    """List the URLs of a site, one per line, from its sitemap or page links."""
    from pawgrab.api.map import map_site as handler

    request = build(
        MapRequest,
        url=url,
        limit=limit,
        search=search,
        sitemap=sitemap,
        include_path_patterns=include_path,
        exclude_path_patterns=exclude_path,
        include_subdomains=subdomains,
        ignore_query_parameters=ignore_query,
        include_metadata=details,
    )
    response = run(lambda: handler(request))
    if json_output or details:
        emit(response)
        return
    if not response.urls:
        errors.print("[dim]No URLs found.[/dim]")
    for found in response.urls:
        typer.echo(found)
