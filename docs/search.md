# Search and answers

- `POST /search` searches the web, news, papers, developer sources or government sites, and scrapes the results
- `POST /answer` researches a question and answers it with checked citations. It needs a language model
- `GET /papers` and `GET /papers/related` look up research papers

Only `/answer` needs a language model.

## Web search

```bash
curl -X POST http://localhost:8000/search \
  -H 'Content-Type: application/json' \
  -d '{"query": "python web scraping", "num_results": 5, "time_range": "year"}'
```

`results` holds the scraped pages and `search_results` the titles, links and snippets. `"scrape": false` returns only the latter and is much faster.

`include_domains` and `exclude_domains` (up to 50 each, subdomains included) are also passed on to the engine, so a scoped search still fills `num_results` when it can.

The engine is set with `PAWGRAB_SEARCH_PROVIDER`. Public engines sometimes block or limit a server's address; `unresponsive_engines` lists those that returned nothing.

### Search with GET

Put the words after `/s/` to get the results as a Markdown list:

```bash
curl "http://localhost:8000/s/fastapi+tutorial?num=3&site=github.com&read=true"
```

| Option | Default | Description |
|---|---|---|
| `num` | `5` | Results, 1 to 10 |
| `page` | `1` | Page of results |
| `site` | any | Only this domain; repeat it for several |
| `time_range` | any | `day`, `week`, `month` or `year` |
| `region` | `us-en` | As in `/search` |
| `read` | `false` | Also read each page and add its Markdown |

With the header `Accept: application/json` you get the same JSON as from `POST /search`.

## Several queries at once

`queries` adds up to 4 more queries. They run together, and the results are merged by rank without duplicates. Each result lists the `queries` that found it.

```json
{
  "query": "python retry library",
  "queries": ["tenacity alternatives", "python exponential backoff"],
  "scrape": false
}
```

## Highlights

`highlights: true` reads each result page and adds the passages that match the query best to its entry in `search_results`. It uses keyword ranking, not a language model.

```bash
curl -X POST http://localhost:8000/search \
  -H 'Content-Type: application/json' \
  -d '{"query": "drone registration fee", "highlights": true, "highlight_chars": 800, "scrape": false}'
```

`highlight_chars` limits the combined length for one result (default 1000, 100 to 5000), with at most 5 passages. With `scrape: false` the pages are still read, but only the passages are returned and `results` stays empty.

## Verticals

`vertical` chooses what to search. The default is `web`.

| `vertical` | Sources | Extra fields in `search_results` |
|---|---|---|
| `news` | Bing News feed, GDELT | `source`, `published_at`, `thumbnail` |
| `papers` | OpenAlex, Crossref, arXiv, Europe PMC | `paper_id`, `ids`, `authors`, `abstract`, `citation_count`, `full_text_url`, `source`, `published_at` |
| `developer` | GitHub, Stack Overflow, npm, crates.io, PyPI, documentation sites | By kind, see below |
| `government` | Official sites of the country in `region`; for the US also the Federal Register, for the UK also GOV.UK | `source`, `document_type`, `published_at` where the source gives them |

```bash
curl -X POST http://localhost:8000/search \
  -H 'Content-Type: application/json' \
  -d '{"query": "fusion energy", "vertical": "news", "time_range": "week", "sort": "date", "scrape": false}'
```

`developer_types` limits a developer search:

| Value | Finds | Extra fields |
|---|---|---|
| `repos` | GitHub repositories | `stars`, `language`, `license` |
| `issues` | GitHub issues | `source`, `state`, `comments` |
| `questions` | Stack Overflow questions | `votes`, `answers`, `answered`, `tags` |
| `packages` | npm and crates.io packages, and PyPI packages whose name is in the query | `version`, `license`, `downloads`, `homepage` |
| `docs` | Documentation pages, through the web engine | none |

### Dates and order

| Option | Works with |
|---|---|
| `time_range` | All verticals |
| `from_date`, `to_date` (`YYYY-MM-DD`) | `news`, `papers`, `government` |
| `sort: "date"` (newest first) | All except `web` |
| `category` | Only `web` |

Other combinations are refused with `422`. `from_date` and `to_date` leave out results without a date. With `time_range` alone, undated pages that the web engine found are kept in `government` and `docs`.

### Limits

- `num_results` is at most 10.
- The sources are public APIs and are used without a key. `PAWGRAB_GITHUB_TOKEN` and `PAWGRAB_OPENALEX_API_KEY` raise two of the limits. GitHub allows only about 10 anonymous searches a minute, and only public content is searched, also with a token.
- A source gets at most 10 seconds. One that fails or finds nothing is listed in `unresponsive_engines`. The search fails with `502` only when none of them answers.
- Domain lists apply to the result links. For papers those are mostly `arxiv.org` and `doi.org` addresses, not the publisher's site.
- `government` knows the US, UK, Canada, Australia, New Zealand, India, Ireland, Singapore, South Africa, France, Germany, Spain, Italy, the Netherlands, Switzerland, Brazil, Mexico, Japan, South Korea and the EU (`eu-en`). Any other country searches US sites. With `include_domains`, your domains are used as given and are not limited to official sites.

## Answers

```bash
curl -X POST http://localhost:8000/answer \
  -H 'Content-Type: application/json' \
  -d '{
    "question": "How long is a US drone registration valid, and what does it cost?",
    "include_domains": ["faa.gov"],
    "schema": {
      "type": "object",
      "properties": {"valid_years": {"type": "number"}, "fee_usd": {"type": "number"}}
    }
  }'
```

```json
{
  "success": true,
  "question": "How long is a US drone registration valid, and what does it cost?",
  "answer": "A registration costs $5 and is valid for three years. [1]",
  "citations": [
    {
      "number": 1,
      "url": "https://www.faa.gov/uas/getting_started/register_drone",
      "title": "How to Register Your Drone",
      "published_at": null,
      "passage": "Registration costs $5 and is valid for three years."
    }
  ],
  "data": {"valid_years": 3, "fee_usd": 5},
  "field_sources": {"valid_years": [1], "fee_usd": [1]},
  "unsupported": [],
  "dropped_citations": 0,
  "sources": [{"url": "https://www.faa.gov/uas/getting_started/register_drone", "title": "How to Register Your Drone", "published_at": null, "cited": true, "highlights": []}],
  "queries": ["How long is a US drone registration valid, and what does it cost?"],
  "partial": false,
  "warnings": [],
  "error": null
}
```

The example shows the shape of a response, not the output of a particular model.

| Option | Default | Description |
|---|---|---|
| `question` | required | Up to 2000 characters |
| `schema` | none | JSON schema for a structured answer in `data`, next to the written one. At most 20,000 bytes |
| `urls` | `[]` | Up to 10 pages to read before any search result |
| `include_domains`, `exclude_domains` | none | Use only, or never, these domains and their subdomains. Up to 50 each |
| `time_range` | none | `day`, `week`, `month` or `year` |
| `region` | `us-en` | Region of the search |
| `depth` | `standard` | See below |
| `timeout` | by depth | Milliseconds, 5000 to 300000 |

| `depth` | Pages read | Searches | Default `timeout` |
|---|---|---|---|
| `fast` | up to 4 | the question | 30000 |
| `standard` | up to 8 | the question and up to 3 planned by the model | 60000 |
| `deep` | up to 16 | the same with up to 4, and a second round for what is missing | 150000 |

### How citations are checked

The model has to quote the page for each statement. Every quote is compared with the text of the page, word by word and number by number. `passage` is cut from the page itself.

- A quote that is not on the page is dropped and counted in `dropped_citations`.
- `unsupported` lists statements, and paths in `data`, that no checked passage backs. They stay in the answer, so look at this field before you rely on it.
- A checked quote proves that the page says it, not that the page is right.

Images, active HTML and links to pages that were not read are removed from `answer`. Values in `data`, passages and page titles are not filtered. Escape them before you show them as HTML.

### Partial and failed answers

At the deadline you get what is ready, with `partial: true`. When there was no time to write an answer, `success` is `false` and each entry of `sources` has the best passages in `highlights`.

`success: false` with status `200` and a message in `error` also means that no readable page was found, that the pages do not answer the question, or that `data` does not match the schema.

A schema may only use a `$ref` that starts with `#`, and no `patternProperties`. Otherwise it is refused with `422`.

**Errors:** 422 `validation_error`, 502 `search_failed` (every search failed), 502 `agent_failed` (the model failed), 503 `llm_unavailable` (no language model configured).

## Papers

```bash
curl "http://localhost:8000/papers?id=arxiv:1706.03762"
```

`id` is `arxiv:`, `doi:`, `pmid:`, `pmcid:` or `openalex:` followed by the ID, or a link to the paper. `paper` has the fields of a `papers` search result.

Add `query` to search inside the paper:

```bash
curl -G http://localhost:8000/papers \
  --data-urlencode "id=arxiv:1706.03762" \
  --data-urlencode "query=how many attention heads" \
  -d limit=3
```

`passages` holds the best matches as `text` and `score`, up to `limit` (default 5, max 20). `full_text` is `true` when the open full text was searched, and `false` when only the abstract was available. Papers behind a paywall give only the abstract.

### Related papers

```bash
curl "http://localhost:8000/papers/related?id=doi:10.1038/s41586-021-03819-2&mode=citations&limit=10"
```

`mode` is `similar` (default), `citations` (papers citing it) or `references` (papers it cites). An optional `query` ranks them by what you are looking for and leaves out those that do not match. `limit` is 10 by default and at most 50. Relations come from OpenAlex, so a paper it does not know has no citations or references here.

**Errors:** 404 `resource_not_found`, 422 (unrecognized ID), 502 `search_failed` (the paper indexes cannot be reached).
