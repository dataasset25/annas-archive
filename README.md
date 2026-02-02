# Anna's Archive Direct PDF URL Extraction

This workflow extracts **direct PDF download URLs** from [Anna's Archive](https://annas-archive.org) search results. Anna's Archive provides intermediate "slow download" pages; these scripts visit those pages (and Sci-Hub when needed) to obtain the actual direct PDF URLs.

## Overview

| Script | Purpose |
|--------|---------|
| `enrich_metadata_slow_urls.py` | Phase 1: Fetch detail pages, collect slow_download_page_url and sci_hub_url. Phase 2: Run extraction. |
| `extract_direct_urls_from_page_urls.py` | Visit slow_download or Sci-Hub pages in a browser and extract the direct PDF URL. |

## Prerequisites

- **Python 3.8+**
- **Chrome** (for Selenium/undetected-chromedriver)
- **Dependencies**: `requests`, `beautifulsoup4`, `selenium`, `undetected-chromedriver`

```bash
pip install requests beautifulsoup4 selenium undetected-chromedriver
```

## Input

- `data/raw/{domain}/metadata/all_results.json` — Search results from Anna's Archive with `url` (detail page), `title`, `search_query`, `category`, etc.

## Output

- `all_results.json` — Updated with `slow_download_url` (direct PDF URL)
- `direct_pdf_urls.json` — Dedicated file with `url`, `title`, `direct_pdf_url`
- Category files (`*_results.json`) — Updated with direct URLs where applicable

---

## Workflow

### Step 1: Enrich metadata (Phase 1 + Phase 2)

```bash
python scripts/enrich_metadata_slow_urls.py --domain womens-health --fast --visible
```

**Phase 1 (parallel, no browser):**
1. Fetches each result’s Anna’s Archive detail page
2. Extracts `slow_download_page_url` (Slow Partner links)
3. If none found, extracts `sci_hub_url` (Sci-Hub links)
4. Builds slow_download URLs from MD5 hash when the detail page has no links
5. Uses a browser fallback if requests hit DDoS-Guard

**Phase 2 (browser):**
1. Calls `extract_direct_urls_from_page_urls.py` as a subprocess
2. Uses multiple browser workers to visit pages and extract direct PDF URLs

### Step 2: Extract direct URLs (standalone)

If you already have `slow_download_page_url` or `sci_hub_url` in your results and only need extraction:

```bash
python scripts/extract_direct_urls_from_page_urls.py --domain womens-health --workers 4 --visible
```

This script:
1. Reads `all_results.json`
2. For each result with `slow_download_page_url` or `sci_hub_url` but no `slow_download_url`:
   - Opens the slow_download page in Chrome
   - Extracts the direct PDF URL (e.g. `http://93.123.118.12:6060/d3/.../file.pdf`)
   - If that fails and `sci_hub_url` exists, visits Sci-Hub and extracts the PDF URL
3. Writes `slow_download_url` back to `all_results.json` and `direct_pdf_urls.json`

---

## Options

### enrich_metadata_slow_urls.py

| Option | Default | Description |
|--------|---------|-------------|
| `--domain` | both | `womens-health`, `mental-health`, or `both` |
| `--fast` | — | Use fast mode: parallel Phase 1 + Phase 2 |
| `--visible` | — | Use visible browser (helps bypass DDoS-Guard) |
| `--workers` | 10 | Parallel workers for Phase 1 |
| `--browser-workers` | 4 | Parallel browsers for Phase 2 |
| `--limit N` | — | Process only first N results (for testing) |
| `--dry-run` | — | Count missing URLs only, no fetching |

### extract_direct_urls_from_page_urls.py

| Option | Default | Description |
|--------|---------|-------------|
| `--domain` | both | `womens-health`, `mental-health`, or `both` |
| `--workers` | 1 | Parallel browser processes (e.g. 4 for faster runs) |
| `--visible` | — | Use visible browser |
| `--limit N` | — | Process only first N results |

---

## Quick start

```bash
# Full pipeline (recommended)
python scripts/enrich_metadata_slow_urls.py --domain womens-health --fast --visible

# Test with 10 results
python scripts/enrich_metadata_slow_urls.py --domain womens-health --fast --visible --limit 10
```

---

## Notes

- **DDoS-Guard**: Anna’s Archive uses DDoS-Guard. Use `--visible` if headless mode is blocked.
- **Sci-Hub fallback**: For items without Slow Partner links, the workflow tries Sci-Hub (DOI-based).
- **Progress**: Results are saved every 50 items during extraction.
- **Rate limiting**: Brief delays are used between requests to reduce blocking.
