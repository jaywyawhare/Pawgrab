# Documents

Pawgrab converts files to Markdown, HTML, text, JSON, CSV or XML. Upload one to `POST /parse/file`, or give `/scrape` a URL that returns a file.

## Upload a file

```bash
curl -X POST http://localhost:8000/parse/file \
  -F file=@report.pdf \
  -F formats=markdown,text \
  -F pages=1-5
```

The request is a form (`multipart/form-data`), not JSON:

| Field | Default | Description |
|---|---|---|
| `file` | required | The document |
| `formats` | `markdown` | `markdown`, `html`, `text`, `json`, `csv`, `xml`; repeat the field or separate with commas |
| `pages` | all | Pages, slides or sheets to read, such as `1-5,8,12-` |
| `ocr` | `auto` | How to read scans and images, see [below](#scans-and-images) |
| `include_pages` | `false` | Also return each page, slide, sheet or chapter as its own Markdown |
| `only_main_content` | `true` | For HTML files, keep only the main content |

```json
{
  "success": true,
  "markdown": "# Quarterly report\n\n...",
  "text": "Quarterly report\n\n...",
  "title": "Quarterly report",
  "warnings": [],
  "error": null,
  "document": {
    "format": "pdf",
    "filename": "report.pdf",
    "size_bytes": 48213,
    "title": "Quarterly report",
    "author": "Finance",
    "created": "2026-04-02T09:30:00",
    "page_unit": "page",
    "page_count": 12,
    "pages_read": 5,
    "ocr_pages": [],
    "ocr_engine": null,
    "has_macros": false,
    "pages": null
  }
}
```

The example is shortened. The other formats arrive in `html`, `json_data`, `csv_data` and `xml_data`. `document` also has `subject`, `keywords`, `language`, `modified`, and `width` and `height` for images. `page_unit` tells what the page numbers count: `page`, `slide`, `sheet` or `chapter`. With `include_pages=true`, `document.pages` lists `number`, `title`, `ocr` and `markdown` for each.

## Scrape a URL that returns a file

`/scrape` converts files without any option. `document` sets how:

```bash
curl -X POST http://localhost:8000/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://arxiv.org/pdf/1706.03762", "document": {"pages": "1-3", "ocr": "local", "include_pages": true}}'
```

`document` takes `pages`, `ocr` and `include_pages`. `ocr` is `local` by default here, so a scrape never spends language model tokens unless you ask for `auto` or `force`. The response has the same `document` object; it is `null` for ordinary web pages. Crawls and batches take the option in `scrape_options`.

- Plain text, JSON, CSV and Markdown URLs are files too. Their text is kept as written, and JSON becomes a code block.
- A file served with an HTTP error is not converted, and one without readable text returns `success: false` with the reason in `error`.
- A file that was read only in part, because time ran out or a page could not be read by OCR, is not cached.

## Formats

| Kind | Extensions |
|---|---|
| PDF | `.pdf` |
| Word processing | `.docx`, `.docm`, `.dotx`, `.odt`, `.rtf` |
| Spreadsheets | `.xlsx`, `.xlsm`, `.xltx`, `.xls`, `.ods`, `.csv`, `.tsv`, `.tab` |
| Presentations | `.pptx`, `.pptm`, `.ppsx`, `.potx`, `.odp` |
| E-books, e-mail, notebooks | `.epub`, `.eml`, `.ipynb` |
| Text | `.md`, `.markdown`, `.html`, `.htm`, `.xhtml`, `.json`, `.xml`, `.txt`, `.text`, `.log` |
| Images, by OCR | `.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff`, `.gif`, `.bmp`, `.jp2`, `.webp`, `.avif` |

The type is found from the content; the name and MIME type only tell text formats apart. The older `.doc` and `.ppt` files are not supported: save them as `.docx` or `.pptx`.

DOCX, XLSX, XLS and PPTX files, and WebP and AVIF images, need more packages. The Docker image has them. In your own environment:

```bash
pip install "pawgrab[documents]"
```

`GET /parse/formats` shows what this server can read, and why a format is unavailable:

```bash
curl http://localhost:8000/parse/formats
```

```json
{
  "formats": [
    {"format": "pdf", "extensions": [".pdf"], "mime_types": ["application/pdf"], "available": true, "reason": null}
  ],
  "ocr": {"local": true, "llm": false, "languages": ["eng"], "max_pages": 20},
  "max_upload_bytes": 26214400,
  "max_pages": 1000
}
```

## Scans and images

Pages without text are read by OCR. There are two engines: Tesseract on the server (`local`), and the configured [language model](configuration.md#language-models) (`llm`), whose model must accept images.

| `ocr` | Engine |
|---|---|
| `off` | None |
| `local` | Tesseract only. Default for `/scrape` |
| `auto` | Tesseract, or the language model when Tesseract is not available. Default for uploads |
| `force` | Like `auto`, but reads every page this way, even those that have text |

PyMuPDF, which Pawgrab installs, includes Tesseract but not its language data. The Docker image has English. Elsewhere, set `TESSDATA_PREFIX` to a folder with `.traineddata` files; on Debian, `apt install tesseract-ocr-eng` puts them in `/usr/share/tesseract-ocr/5/tessdata`. `PAWGRAB_DOCUMENT_OCR_LANGUAGES` chooses the languages, for example `eng+deu`, and every one of them needs its file.

Without an engine, a scanned document returns `success: false` with the reason, or the pages that do have text with a warning. `document.ocr_pages` and `document.ocr_engine` show what was read by OCR.

## Limits

| Limit | Value |
|---|---|
| Upload size | The smaller of `PAWGRAB_MAX_REQUEST_BODY_BYTES` (25 MiB) and `PAWGRAB_DOCUMENT_MAX_BYTES` (50 MiB). Raise both for larger uploads |
| Pages, slides, sheets or chapters | `PAWGRAB_DOCUMENT_MAX_PAGES` (1000) |
| Pages read by OCR | `PAWGRAB_DOCUMENT_OCR_MAX_PAGES` (20) |
| Time per file | `PAWGRAB_DOCUMENT_TIMEOUT` (60 seconds), OCR included |
| Files converted at once | `PAWGRAB_DOCUMENT_CONCURRENCY` (2) in each process |
| Table cells | About 200,000 per file |
| Text files | 10 million characters |
| ZIP-based files | 256 MB unpacked, 10,000 parts |

Reaching a page, cell or text limit cuts the result and adds a warning. A `/scrape` of a slow file can run some seconds past its own `timeout`.

Macros are reported in `has_macros` and never run. Everything except plain text, JSON, XML, CSV, TSV and HTML is converted in a separate process, with a memory limit and without the server's keys.

## Errors

| Status | Code | Reason |
|---|---|---|
| 413 | `validation_error` | The file is too large, or unpacks to too much |
| 415 | `unsupported_document` | The type is not supported |
| 422 | `document_unreadable` | The file is damaged or password protected |
| 422 | `validation_error` | A bad `pages`, `ocr` or `formats` value |
| 501 | `unsupported_document` | This server lacks the package the format needs |
| 504 | `timeout` | The conversion took too long, or all converters were busy |

These belong to `/parse/file`. `/scrape` reports a file it cannot convert as `success: false` with `error`.
