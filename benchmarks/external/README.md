# External benchmarks

The in-repo `benchmarks/` harness checks extraction quality on a few hand-written HTML fixtures.
This directory adds adapters for two public benchmarks.

## WCXB: extraction quality

[WCXB](https://github.com/Murrough-Foley/web-content-extraction-benchmark) has 2,008 saved HTML pages
of 7 types. Nothing is fetched live, so results are reproducible.

```bash
git clone https://github.com/Murrough-Foley/web-content-extraction-benchmark wcxb
python -m benchmarks.external.wcxb_runner --wcxb-dir wcxb --split dev
python wcxb/evaluate.py --split dev --results wcxb_predictions_dev.json --per-type
```

Word-level scores from WCXB's `evaluate.py`:

| Split | F1 | Precision | Recall |
|---|---:|---:|---:|
| dev (1,497 pages) | **0.849** | 0.845 | 0.904 |
| test (511 pages) | **0.878** | 0.859 | 0.940 |

F1 by page type on the dev split. The other columns are the baselines WCXB publishes:

| Type | Pawgrab | rs-trafilatura | Trafilatura | Readability |
|---|---:|---:|---:|---:|
| article | 0.936 | 0.932 | 0.926 | 0.825 |
| documentation | 0.925 | 0.932 | 0.888 | 0.736 |
| service | 0.822 | 0.844 | 0.763 | 0.604 |
| forum | 0.749 | 0.808 | 0.585 | 0.466 |
| listing | 0.680 | 0.707 | 0.589 | 0.496 |
| collection | 0.671 | 0.716 | 0.553 | 0.445 |
| product | 0.662 | 0.641 | 0.567 | 0.407 |
| **overall** | **0.849** | **0.859** | **0.791** | **0.675** |

## scrape-evals: fetching and extraction

[`scrape-evals`](https://github.com/martynasoxylabs/scrape-evals) scrapes 1,000 live pages and reports:

- **Coverage**: share of pages that returned real content.
- **F1**: extracted text compared with human-checked text.

```bash
git clone https://github.com/martynasoxylabs/scrape-evals
cd scrape-evals
pip install -e /path/to/Pawgrab
pip install typer requests pandas

cp /path/to/Pawgrab/benchmarks/external/pawgrab_scraper.py engines/
cp /path/to/Pawgrab/benchmarks/external/pawgrab_browser_scraper.py engines/

PAWGRAB_RESPECT_ROBOTS=false python run_eval.py \
    --scrape_engine pawgrab_scraper \
    --dataset datasets/1-0-0.csv \
    --output-dir runs/pawgrab --max-workers 24 --rerun
```

`PAWGRAB_RESPECT_ROBOTS=false` matches the other engines, which ignore robots.txt.

Results on `datasets/1-0-0.csv` from July 2026, plain HTTP fetching with no browser, proxies or API keys:

| Engine | Coverage | F1 |
|---|---:|---:|
| Pawgrab | 70.4% | 0.46 |
| Firecrawl (published) | 80.9% | 0.68 |
| Exa (published) | 76.3% | 0.53 |
| Raw HTTP (published) | 50.6% | 0.36 |

Many of these pages need JavaScript or block datacenter IPs. A browser, a residential proxy or a
CAPTCHA solver (`PAWGRAB_CAPTCHA_PROVIDER`) helps with those. Live results change over time.
