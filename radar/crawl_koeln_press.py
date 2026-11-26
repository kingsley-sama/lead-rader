"""Crawl Cologne city press releases and keep the ones about building projects.

Press releases have sequential numeric IDs:
  https://www.stadt-koeln.de/politik-und-verwaltung/presse/mitteilungen/<id>/index.html
so we walk an ID range instead of relying on the site search. IDs 27000-28750
cover roughly Sep 2024 - Oct 2026.

A release is kept when its category or text mentions planning / housing terms.
One release can cover several plans (e.g. a weekly "Aktuelle Verfahren" digest).

Usage:  python3 radar/crawl_koeln_press.py [--start 27000] [--end 28750]
Output: data/koeln_press/releases.json (relevant only), releases.csv, crawl.log
"""

import argparse
import csv
import html
import json
import logging
import re
from pathlib import Path

from crawl_koeln_index import fetch, strip_tags

URL = "https://www.stadt-koeln.de/politik-und-verwaltung/presse/mitteilungen/{}/index.html"
OUT = Path(__file__).resolve().parent.parent / "data" / "koeln_press"
RELEVANT = re.compile(
    r"Bebauungsplan|Bauleitplan|Flächennutzungsplan|Vorhabenträger|Projektentwickler|Investor|"
    r"Wohneinheiten|\d+\s+(neue\s+)?Wohnungen|Wohnquartier|Stadtquartier|Neubauprojekt|Baugenehmigung",
    re.I)

log = logging.getLogger("press")


def parse(release_id, page):
    category = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    published = re.search(r'itemprop="datePublished"\s+datetime="([^"]+)"', page)
    body = re.search(r'<div itemprop="text">(.*?)</main>', page, re.S)
    text = strip_tags(body.group(1)) if body else ""
    headline = re.search(r"<p>\s*<b>(.*?)</b>", body.group(1)) if body else None
    return {
        "id": release_id,
        "url": URL.format(release_id),
        "category": strip_tags(category.group(1)) if category else "",
        "headline": strip_tags(headline.group(1)) if headline else text.split("\n")[0][:200],
        "published_at": published.group(1) if published else None,
        "text": text,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=27000)
    ap.add_argument("--end", type=int, default=28750)
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(OUT / "crawl.log"), logging.StreamHandler()])

    kept, seen, missing = [], 0, 0
    for rid in range(args.start, args.end + 1):
        page = fetch(URL.format(rid), retries=2)
        if page is None or 'itemprop="datePublished"' not in page:
            missing += 1
            continue
        seen += 1
        r = parse(rid, page)
        if RELEVANT.search(r["category"] + " " + r["text"]):
            kept.append(r)
            log.info("[%s] KEEP %s | %s", rid, r["published_at"], r["headline"][:80])
        if rid % 100 == 0:
            log.info("progress id=%s seen=%s kept=%s missing=%s", rid, seen, len(kept), missing)

    (OUT / "releases.json").write_text(json.dumps(kept, ensure_ascii=False, indent=2))
    with open(OUT / "releases.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["id", "published_at", "category", "headline", "url"],
                           extrasaction="ignore")
        w.writeheader()
        w.writerows(kept)
    log.info("done: %s releases seen, %s relevant kept, %s ids missing", seen, len(kept), missing)


if __name__ == "__main__":
    main()
