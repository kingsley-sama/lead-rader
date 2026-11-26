"""Crawl the Cologne planning index (aktuelle Bauleitpläne).

For every project on the index:
  - fetch the detail page and extract title, description, planning stage,
    chronology, location/goal text, image credits (often name architects)
  - collect PDF links and links to related sources (council system,
    participation portal, press releases)
  - download PDFs, extract text with pdftotext, flag image-only PDFs

Stdlib only (plus the `pdftotext` CLI from poppler-utils).

Usage:  python3 radar/crawl_koeln_index.py [--limit N] [--no-pdfs]
Output: data/koeln/projects.json, data/koeln/projects.csv,
        data/koeln/pdfs/<slug>/*.pdf (+ .txt), data/koeln/crawl.log
"""

import argparse
import csv
import hashlib
import html
import json
import logging
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://www.stadt-koeln.de"
INDEX = BASE + "/leben-in-koeln/planen-bauen/bauleitplanung/aktuelle-bauleitplaene"
OUT = Path(__file__).resolve().parent.parent / "data" / "koeln"
UA = "Mozilla/5.0 (compatible; ExposeprofiLeadRadar/0.1; research pilot)"
DELAY = 1.0  # seconds between requests, be polite

log = logging.getLogger("crawl")


# ---------------------------------------------------------------- fetching

def fetch(url, binary=False, retries=3):
    url = urllib.parse.quote(url, safe=":/?&=%#+~")  # paths contain umlauts
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
            time.sleep(DELAY)
            return data if binary else data.decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            log.warning("fetch failed (%s/%s) %s: %s", attempt, retries, url, e)
            time.sleep(2 * attempt)
    log.error("GIVING UP %s", url)
    return None


def absolute(href):
    return urllib.parse.urljoin(BASE + "/", html.unescape(href))


# ---------------------------------------------------------------- parsing

def strip_tags(fragment):
    fragment = re.sub(r"<(script|style).*?</\1>", " ", fragment, flags=re.S)
    fragment = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", fragment)
    text = html.unescape(re.sub(r"<[^>]+>", " ", fragment))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*", "\n", text).strip()


def main_block(page):
    m = re.search(r'<main[^>]*>(.*?)</main>', page, re.S)
    return m.group(1) if m else page


class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self._href, self._text = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            a = dict(attrs)
            self._href, self._title, self._text = a.get("href"), a.get("title") or "", []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href:
            text = " ".join(t.strip() for t in self._text if t.strip())
            self.links.append((self._href, text or self._title))
            self._href = None


def links_in(fragment):
    p = LinkParser()
    p.feed(fragment)
    return p.links


def index_projects():
    """Return [(title, url)] across all index pages."""
    projects, seen, page_no = [], set(), 1
    while True:
        page = fetch(f"{INDEX}?page={page_no}")
        if page is None:
            break
        found = 0
        for href, text in links_in(main_block(page)):
            url = absolute(href).split("#")[0]
            if "/planen-bauen/bauleitplanung/" not in url or "?page=" in url:
                continue
            if url.rstrip("/") == INDEX or url in seen:
                continue
            seen.add(url)
            projects.append((text.strip('" '), url))
            found += 1
        log.info("index page %s: %s projects", page_no, found)
        if found == 0 or f"page={page_no + 1}" not in page:
            break
        page_no += 1
    return projects


SECTION_RE = re.compile(r'<h[23][^>]*class="flexheadline"[^>]*>(.*?)</h[23]>', re.S)
GERMAN_DATE = re.compile(
    r"\b(\d{1,2})\.\s*(Januar|Februar|März|April|Mai|Juni|Juli|August|September|"
    r"Oktober|November|Dezember)\s+(\d{4})")
MONTHS = {m: i for i, m in enumerate(
    "Januar Februar März April Mai Juni Juli August September Oktober November Dezember".split(), 1)}


def iso_dates(text):
    return sorted({f"{y}-{MONTHS[m]:02d}-{int(d):02d}" for d, m, y in GERMAN_DATE.findall(text)})


def sections(main):
    """Split the main block at h2/h3 headlines -> {headline: text}."""
    parts = SECTION_RE.split(main)
    out = {"_intro": strip_tags(parts[0])}
    for i in range(1, len(parts) - 1, 2):
        head = strip_tags(parts[i]) or f"_untitled_{i}"
        body = strip_tags(parts[i + 1])
        out[head] = (out.get(head, "") + "\n" + body).strip() if head in out else body
    return out


def classify_link(url):
    host = urllib.parse.urlparse(url).netloc
    if url.lower().split("?")[0].endswith(".pdf"):
        return "pdf"
    if "ratsinformation.stadt-koeln.de" in host or "buergerinfo.stadt-koeln.de" in host:
        return "council"
    if "bauleitplanung-online.de" in host:
        return "participation"
    if "/presse/mitteilungen/" in url or "/artikel/" in url:
        return "press"
    if "/amtsblatt/" in url or "/bekanntmachungen/" in url:
        return "notice"
    return None


def parse_project(title, url, page):
    main = main_block(page)
    secs = sections(main)
    chrono = secs.get("Chronologie") or secs.get("Chronlogie", "")  # typo exists on site
    credits = sorted({html.unescape(c).strip() for c in
                      re.findall(r'class="copyright">\s*&copy;\s*([^<]+)<', main)
                      if "Stadt Köln" not in html.unescape(c)})
    links = {"pdf": [], "council": [], "participation": [], "press": [], "notice": []}
    for href, text in links_in(main):
        u = absolute(href)
        kind = classify_link(u)
        if kind and u not in [l["url"] for l in links[kind]]:
            links[kind].append({"url": u, "text": text})
    full_text = strip_tags(main)
    return {
        "slug": url.rstrip("/").rsplit("/", 1)[-1],
        "title": title,
        "url": url,
        "description": secs.get("_intro", ""),
        # newer pages have a "Verfahrensstand" section, older ones open with the stage
        "planning_stage": secs.get("Verfahrensstand") or secs.get("_intro", "").split("\n")[0],
        "project_text": secs.get("Projekt", ""),
        "chronology": [l.strip() for l in chrono.split("\n") if l.strip()],
        "dates_found": iso_dates(full_text),
        "image_credits": credits,
        "links": links,
        "sections": list(secs.keys()),
        "text": full_text,
        "content_hash": hashlib.sha256(full_text.encode()).hexdigest()[:16],
        "first_seen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------- PDFs

def download_pdfs(project):
    results = []
    for link in project["links"]["pdf"]:
        name = re.sub(r"[^\w.-]", "_", urllib.parse.unquote(link["url"].rsplit("/", 1)[-1]))
        dest = OUT / "pdfs" / project["slug"] / name
        if not dest.exists():
            data = fetch(link["url"], binary=True)
            if data is None:
                results.append({**link, "status": "fetch_failed"})
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        txt = dest.with_suffix(".txt")
        subprocess.run(["pdftotext", "-layout", str(dest), str(txt)], capture_output=True)
        chars = len(txt.read_text(errors="replace").strip()) if txt.exists() else 0
        info = subprocess.run(["pdfinfo", str(dest)], capture_output=True, text=True).stdout
        pages = int(m.group(1)) if (m := re.search(r"Pages:\s+(\d+)", info)) else None
        # under ~100 chars per page is almost certainly scanned / a plan drawing
        image_only = pages is not None and chars < 100 * pages
        results.append({**link, "file": str(dest.relative_to(OUT)), "pages": pages,
                        "text_chars": chars, "image_only": image_only, "status": "ok"})
    project["pdfs"] = results


# ---------------------------------------------------------------- main

def write_csv(projects, path):
    cols = ["slug", "title", "url", "description", "planning_stage_short", "latest_date",
            "image_credits", "n_pdfs", "n_pdfs_image_only", "n_council_links",
            "has_participation_link", "n_press_links", "council_links"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for p in projects:
            pdfs = p.get("pdfs", [])
            w.writerow({
                "slug": p["slug"], "title": p["title"], "url": p["url"],
                "description": p["description"][:500],
                "planning_stage_short": p["planning_stage"].split("\n")[0][:200],
                "latest_date": p["dates_found"][-1] if p["dates_found"] else "",
                "image_credits": "; ".join(p["image_credits"]),
                "n_pdfs": len(p["links"]["pdf"]),
                "n_pdfs_image_only": sum(1 for d in pdfs if d.get("image_only")),
                "n_council_links": len(p["links"]["council"]),
                "has_participation_link": bool(p["links"]["participation"]),
                "n_press_links": len(p["links"]["press"]),
                "council_links": " ".join(l["url"] for l in p["links"]["council"]),
            })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, help="only crawl the first N projects")
    ap.add_argument("--no-pdfs", action="store_true")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(OUT / "crawl.log"), logging.StreamHandler()])

    listing = index_projects()
    log.info("index total: %s projects", len(listing))
    if args.limit:
        listing = listing[: args.limit]

    projects, failed = [], []
    for i, (title, url) in enumerate(listing, 1):
        page = fetch(url)
        if page is None:
            failed.append(url)
            continue
        p = parse_project(title, url, page)
        if not args.no_pdfs:
            download_pdfs(p)
        projects.append(p)
        log.info("[%s/%s] %s  pdfs=%s council=%s", i, len(listing), p["slug"],
                 len(p["links"]["pdf"]), len(p["links"]["council"]))

    (OUT / "projects.json").write_text(json.dumps(projects, ensure_ascii=False, indent=2))
    write_csv(projects, OUT / "projects.csv")
    log.info("done: %s projects, %s failed fetches %s", len(projects), len(failed), failed)


if __name__ == "__main__":
    main()
