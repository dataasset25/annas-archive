#!/usr/bin/env python3
"""
Re-enrich existing all_results.json with slow_download_url by visiting each
result's detail page and slow_download page. Run after full collection so
slow_download_url appears in metadata without re-running the full pipeline.

Usage:
  python scripts/enrich_metadata_slow_urls.py
  python scripts/enrich_metadata_slow_urls.py --domain womens-health --limit 50
"""

import json
import logging
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Reduce urllib3 connection-pool spam when Selenium talks to ChromeDriver
logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src" / "scrapers"))

from annas_archive_scraper import AnnasArchiveScraper


def is_real_detail_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    if re.search(r"/(md5|book)/[a-f0-9]+", url, re.I):
        return True
    if re.search(r"/(account|search|donate|#)", url, re.I):
        return False
    return False


def main():
    import argparse
    p = argparse.ArgumentParser(description="Enrich all_results.json with slow_download_url")
    p.add_argument("--domain", choices=["womens-health", "mental-health", "both"], default="both")
    p.add_argument("--limit", type=int, default=None, help="Max results to enrich per file (for testing)")
    p.add_argument("--dry-run", action="store_true", help="Only count missing slow_download_url, do not fetch")
    p.add_argument(
        "--fast",
        action="store_true",
        help="Phase 1: parallel fetch detail pages, store slow_download_page_url. "
        "Phase 2: extract direct PDF URLs from page URLs (browser). One command gets direct URLs.",
    )
    p.add_argument("--workers", type=int, default=10, help="Parallel workers for fetch phase (default 10)")
    p.add_argument("--browser-workers", type=int, default=4, help="Parallel browsers for extract phase when --fast (default 4)")
    p.add_argument("--visible", action="store_true", help="Use visible browser (helps bypass DDoS-Guard)")
    args = p.parse_args()

    domains = ["womens-health", "mental-health"] if args.domain == "both" else [args.domain]
    total_enriched = 0
    total_skipped = 0
    total_missing = 0

    for domain in domains:
        metadata_dir = PROJECT_ROOT / "data" / "raw" / domain / "metadata"
        pdf_dir = PROJECT_ROOT / "data" / "raw" / domain / "pdfs"
        all_results_path = metadata_dir / "all_results.json"
        if not all_results_path.exists():
            print(f"Skip (not found): {all_results_path}")
            continue

        with open(all_results_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        results = data.get("results", [])

        need_enrich = [
            r for r in results
            if is_real_detail_url(r.get("url")) and not r.get("slow_download_url")
        ]
        total_missing += len(need_enrich)
        if args.limit is not None:
            need_enrich = need_enrich[: args.limit]

        if args.dry_run:
            print(f"{domain}: {len(need_enrich)} need enrichment (total missing: {len([r for r in results if is_real_detail_url(r.get('url')) and not r.get('slow_download_url')])})")
            continue

        if args.fast:
            # Phase 1: parallel fetch detail pages only, store slow_download_page_url (no browser)
            scraper = AnnasArchiveScraper(domain=domain, output_dir=str(pdf_dir))
            n = len(need_enrich)
            workers = min(args.workers, n)
            print(f"  {domain}: fast mode — fetching {n} detail pages with {workers} parallel workers...")
            done = 0

            def fetch_one(result):
                url = result.get("url")
                if not url:
                    return result, None, [], []
                slow_urls = scraper.fetch_detail_page_slow_urls(url, skip_rate_limit=True)
                # Prefer no-waitlist (5,6,7) then others; store up to 6 for retry
                order = [5, 4, 6, 0, 1, 2]
                page_urls = [slow_urls[i] for i in order if i < len(slow_urls)][:6]
                primary = page_urls[0] if page_urls else None
                scihub_urls = []
                if not page_urls:
                    scihub_urls = scraper.fetch_detail_page_scihub_urls(url, skip_rate_limit=True)
                return result, primary, page_urls, scihub_urls

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futures = {ex.submit(fetch_one, r): r for r in need_enrich}
                for future in as_completed(futures):
                    result, primary, page_urls, scihub_urls = future.result()
                    if primary:
                        result["slow_download_page_url"] = primary
                    if page_urls:
                        result["slow_download_page_urls"] = page_urls
                    if scihub_urls:
                        result["sci_hub_url"] = scihub_urls[0]
                        result["sci_hub_urls"] = scihub_urls
                    done += 1
                    if done % 50 == 0 or done == n:
                        print(f"  {domain}: {done}/{n} detail pages fetched", flush=True)

            # Build slow_download URLs from md5 for results that got empty (detail page has no Slow Partner links)
            built_from_md5 = 0
            for r in need_enrich:
                if r.get("slow_download_page_urls"):
                    continue
                url = r.get("url", "")
                m = re.search(r"/(?:md5|book)/([a-f0-9]{32})", url, re.I)
                if m:
                    md5 = m.group(1)
                    base = "https://annas-archive.li"
                    if url.startswith("http"):
                        from urllib.parse import urlparse
                        p = urlparse(url)
                        base = f"{p.scheme}://{p.netloc}"
                    page_urls = [f"{base}/slow_download/{md5}/0/{i}" for i in (5, 4, 6, 0, 1, 2)]
                    r["slow_download_page_urls"] = page_urls
                    r["slow_download_page_url"] = page_urls[0]
                    built_from_md5 += 1
            if built_from_md5:
                print(f"  {domain}: built slow_download URLs from md5 for {built_from_md5} results (detail page had no links)")

            # Browser fallback for results that STILL got empty (non-md5 URLs or DDoS-Guard)
            need_browser = [r for r in need_enrich if not r.get("slow_download_page_url")]
            if need_browser:
                print(f"  {domain}: {len(need_browser)} results got empty from requests, trying browser...", flush=True)
                driver = scraper.create_browser_driver(headless=not args.visible)
                if driver:
                    for i, result in enumerate(need_browser):
                        url = result.get("url")
                        if not url:
                            continue
                        slow_urls = scraper.fetch_detail_page_slow_urls_browser(url, reusable_driver=driver)
                        order = [5, 4, 6, 0, 1, 2]
                        page_urls = [slow_urls[j] for j in order if j < len(slow_urls)][:6]
                        primary = page_urls[0] if page_urls else None
                        if primary:
                            result["slow_download_page_url"] = primary
                        if page_urls:
                            result["slow_download_page_urls"] = page_urls
                        if (i + 1) % 10 == 0 or i + 1 == len(need_browser):
                            print(f"  {domain}: browser fetched {i + 1}/{len(need_browser)}", flush=True)
                    try:
                        driver.quit()
                    except Exception:
                        pass

            data["results"] = results
            with open(all_results_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            page_count = sum(1 for r in need_enrich if r.get("slow_download_page_url"))
            print(f"{domain}: stored slow_download_page_url for {page_count}/{n} results.")

            # Phase 2: extract direct PDF URLs from page URLs or Sci-Hub (browser)
            need_extract = [
                r for r in need_enrich
                if not r.get("slow_download_url")
                and (r.get("slow_download_page_url") or r.get("sci_hub_url"))
            ]
            if need_extract:
                extract_count = len(need_extract)
                bw = min(args.browser_workers, extract_count)
                print(f"  {domain}: Phase 2 — extracting direct URLs from {extract_count} page URLs ({bw} parallel browsers)...")
                script = PROJECT_ROOT / "scripts" / "extract_direct_urls_from_page_urls.py"
                cmd = [
                    sys.executable,
                    str(script),
                    "--domain", domain,
                    "--workers", str(bw),
                ]
                if args.limit is not None:
                    cmd.extend(["--limit", str(args.limit)])
                if args.visible:
                    cmd.append("--visible")
                subprocess.run(cmd, cwd=str(PROJECT_ROOT), check=False)
            else:
                print(f"  {domain}: no page URLs to extract (all already have direct URL)")
            continue

        scraper = AnnasArchiveScraper(domain=domain, output_dir=str(pdf_dir))
        driver = scraper.create_browser_driver(headless=not args.visible)
        if driver:
            scraper.set_reusable_browser_driver(driver)
            print(f"  {domain}: reusing one browser for all {len(need_enrich)} results (faster)")
        enriched = 0
        n = len(need_enrich)
        try:
            for i, result in enumerate(need_enrich):
                k = i + 1
                print(f"  [{k}/{n}] Processing...", flush=True)
                url = scraper.enrich_result_with_slow_download_url(result)
                if url:
                    enriched += 1
                    total_enriched += 1
                    print(f"  [{k}/{n}] OK (direct URL)", flush=True)
                else:
                    total_skipped += 1
                    has_page = " (page URL stored)" if result.get("slow_download_page_url") else ""
                    print(f"  [{k}/{n}] skipped{has_page}", flush=True)
                if k % 20 == 0:
                    print(f"  --- {domain}: {k}/{n} done, {enriched} with direct URL so far ---", flush=True)
        finally:
            if driver:
                scraper.clear_reusable_browser_driver()
                try:
                    driver.quit()
                except Exception:
                    pass

        data["results"] = results
        with open(all_results_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print(f"{domain}: enriched {enriched}, saved to {all_results_path}")

        # Save direct PDF URLs to dedicated file for each result
        with_direct = [
            {"url": r.get("url"), "title": r.get("title"), "direct_pdf_url": r.get("slow_download_url")}
            for r in results if r.get("slow_download_url")
        ]
        if with_direct:
            direct_urls_path = metadata_dir / "direct_pdf_urls.json"
            with open(direct_urls_path, "w", encoding="utf-8") as f:
                json.dump(
                    {"domain": domain, "total_with_direct_url": len(with_direct), "entries": with_direct},
                    f, indent=2, ensure_ascii=False,
                )
            print(f"{domain}: saved {len(with_direct)} direct PDF URLs to {direct_urls_path.name}")

        # Also update category files that reference the same result objects
        for cat_file in metadata_dir.glob("*_results.json"):
            if cat_file.name == "all_results.json":
                continue
            with open(cat_file, "r", encoding="utf-8") as f:
                cat_data = json.load(f)
            cat_results = cat_data.get("results", [])
            url_to_result = {r.get("url"): r for r in results if r.get("url")}
            for r in cat_results:
                u = r.get("url")
                if u and u in url_to_result and url_to_result[u].get("slow_download_url"):
                    r["slow_download_url"] = url_to_result[u]["slow_download_url"]
            cat_data["results"] = cat_results
            with open(cat_file, "w", encoding="utf-8") as f:
                json.dump(cat_data, f, indent=2, ensure_ascii=False)

    if not args.dry_run:
        print(f"Total enriched: {total_enriched}, still missing: {total_skipped}")
    else:
        print(f"Total missing slow_download_url: {total_missing}")


if __name__ == "__main__":
    main()
