#!/usr/bin/env python3
"""
Convert slow_download_page_url to slow_download_url by visiting each page
in the browser and extracting the direct PDF URL.

Use after enrich_metadata_slow_urls.py --fast when many results have page URLs.
Reads all_results.json, visits each slow_download_page_url, extracts direct URL, saves back.

Usage:
  python scripts/extract_direct_urls_from_page_urls.py --domain womens-health
  python scripts/extract_direct_urls_from_page_urls.py --domain womens-health --workers 4
  python scripts/extract_direct_urls_from_page_urls.py --domain womens-health --limit 50
"""

import json
import logging
import multiprocessing
import sys
import threading
import time
from pathlib import Path

# Reduce urllib3 connection-pool spam
logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src" / "scrapers"))

from annas_archive_scraper import AnnasArchiveScraper


def _save_progress(data, results, metadata_dir, all_results_path):
    """Save all_results.json, direct_pdf_urls.json, and category files."""
    data["results"] = results
    with open(all_results_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    with_direct = [
        {"url": r.get("url"), "title": r.get("title"), "direct_pdf_url": r.get("slow_download_url")}
        for r in results if r.get("slow_download_url")
    ]
    direct_urls_path = metadata_dir / "direct_pdf_urls.json"
    with open(direct_urls_path, "w", encoding="utf-8") as f:
        json.dump(
            {"domain": metadata_dir.parent.name, "total_with_direct_url": len(with_direct), "entries": with_direct},
            f, indent=2, ensure_ascii=False,
        )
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


def _extract_chunk(args):
    """Worker: process a chunk of results, return list of (idx, slow_download_url or None)."""
    chunk, domain, pdf_dir, headless = args
    sys.path.insert(0, str(PROJECT_ROOT / "src" / "scrapers"))
    from annas_archive_scraper import AnnasArchiveScraper

    scraper = AnnasArchiveScraper(domain=domain, output_dir=pdf_dir)
    driver = scraper.create_browser_driver(headless=headless)
    if not driver:
        return [(i, None) for i, _ in chunk]
    results = []
    try:
        for idx, result in chunk:
            referer = result.get("url", "")
            page_urls = result.get("slow_download_page_urls")
            if not page_urls:
                page_urls = [result.get("slow_download_page_url")] if result.get("slow_download_page_url") else []
            direct = None
            for page_url in page_urls:
                if not page_url:
                    continue
                direct = scraper._get_direct_url_from_slow_download_page_browser(
                    page_url, referer, reusable_driver=driver
                )
                if direct:
                    break
            if not direct and result.get("sci_hub_url"):
                scihub_urls = result.get("sci_hub_urls") or [result.get("sci_hub_url")]
                for scihub_url in scihub_urls:
                    if scihub_url:
                        direct = scraper._get_direct_url_from_scihub_page_browser(
                            scihub_url, reusable_driver=driver
                        )
                        if direct:
                            break
            results.append((idx, direct))
    finally:
        try:
            driver.quit()
        except Exception:
            pass
    return results


def main():
    import argparse
    p = argparse.ArgumentParser(description="Extract direct PDF URLs from slow_download_page_url")
    p.add_argument("--domain", choices=["womens-health", "mental-health", "both"], default="both")
    p.add_argument("--limit", type=int, default=None, help="Max results to process per file")
    p.add_argument("--workers", type=int, default=1, help="Parallel browser processes (default 1, try 4 for ~4x speed)")
    p.add_argument("--visible", action="store_true", help="Use visible browser (headless=False) - helps bypass DDoS-Guard")
    args = p.parse_args()

    domains = ["womens-health", "mental-health"] if args.domain == "both" else [args.domain]
    total_extracted = 0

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

        need_extract = [
            r for r in results
            if r.get("slow_download_page_url") and not r.get("slow_download_url")
        ]
        if args.limit is not None:
            need_extract = need_extract[: args.limit]

        if not need_extract:
            print(f"{domain}: no results need extraction (all have direct URL or no page URL)")
            continue

        n = len(need_extract)
        workers = min(args.workers, n)

        if workers > 1:
            # Parallel: chunks of 10 so progress prints every ~10 min
            chunk_size = 10
            chunks = []
            for start in range(0, n, chunk_size):
                end = min(start + chunk_size, n)
                chunk = [(i, need_extract[i]) for i in range(start, end)]
                chunks.append((chunk, domain, str(pdf_dir), not args.visible))
            print(f"  {domain}: {n} results, {workers} parallel browsers, {len(chunks)} chunks (~{chunk_size} each). First progress in ~10 min...", flush=True)
            done = 0
            extracted = 0
            stop_heartbeat = threading.Event()

            def heartbeat():
                start = time.time()
                while not stop_heartbeat.wait(120):
                    mins = int((time.time() - start) / 60)
                    print(f"  [{domain}] Still running... {mins} min elapsed (waiting for chunks)", flush=True)

            hb = threading.Thread(target=heartbeat, daemon=True)
            hb.start()
            try:
                with multiprocessing.Pool(workers) as pool:
                    for chunk_res in pool.imap_unordered(_extract_chunk, chunks):
                        for idx, direct in chunk_res:
                            if direct:
                                need_extract[idx]["slow_download_url"] = direct
                                extracted += 1
                                total_extracted += 1
                        done += len(chunk_res)
                        print(f"  {domain}: {done}/{n} done, {extracted} direct URLs so far", flush=True)
                        if done % 50 == 0 or done == n:
                            _save_progress(data, results, metadata_dir, all_results_path)
                            print(f"  --- Saved progress at {done}/{n} ---", flush=True)
            finally:
                stop_heartbeat.set()
            print(f"  {domain}: extracted {extracted} direct URLs", flush=True)
        else:
            # Sequential (original flow)
            scraper = AnnasArchiveScraper(domain=domain, output_dir=str(pdf_dir))
            driver = scraper.create_browser_driver(headless=not args.visible)
            if not driver:
                print(f"{domain}: Chrome/Selenium not available, cannot extract")
                continue

            scraper.set_reusable_browser_driver(driver)
            extracted = 0
            try:
                for i, result in enumerate(need_extract):
                    k = i + 1
                    page_urls = result.get("slow_download_page_urls")
                    if not page_urls:
                        page_urls = [result.get("slow_download_page_url")] if result.get("slow_download_page_url") else []
                    referer = result.get("url", "")
                    print(f"  [{k}/{n}] Extracting from page URL or Sci-Hub...", flush=True)
                    direct = None
                    for page_url in page_urls:
                        if not page_url:
                            continue
                        direct = scraper._get_direct_url_from_slow_download_page_browser(
                            page_url, referer, reusable_driver=driver
                        )
                        if direct:
                            break
                    if not direct and result.get("sci_hub_url"):
                        scihub_urls = result.get("sci_hub_urls") or [result.get("sci_hub_url")]
                        for scihub_url in scihub_urls:
                            if scihub_url:
                                direct = scraper._get_direct_url_from_scihub_page_browser(
                                    scihub_url, reusable_driver=driver
                                )
                                if direct:
                                    break
                    if direct:
                        result["slow_download_url"] = direct
                        extracted += 1
                        total_extracted += 1
                        print(f"  [{k}/{n}] OK (direct URL)", flush=True)
                    else:
                        print(f"  [{k}/{n}] skipped (could not extract)", flush=True)
                    # Brief pause between results to avoid rate limiting
                    if k < n:
                        time.sleep(1)
                    if k % 20 == 0:
                        print(f"  --- {domain}: {k}/{n} done, {extracted} direct URLs so far ---", flush=True)
                    if k % 50 == 0:
                        _save_progress(data, results, metadata_dir, all_results_path)
                        print(f"  --- Saved progress at {k}/{n} ---", flush=True)
            finally:
                scraper.clear_reusable_browser_driver()
                try:
                    driver.quit()
                except Exception:
                    pass

        _save_progress(data, results, metadata_dir, all_results_path)
        with_direct_count = sum(1 for r in results if r.get("slow_download_url"))
        print(f"{domain}: extracted {extracted} direct URLs, saved to {all_results_path}")
        print(f"{domain}: {with_direct_count} direct PDF URLs in {metadata_dir / 'direct_pdf_urls.json'}")

    print(f"Total direct URLs extracted: {total_extracted}")


if __name__ == "__main__":
    main()
