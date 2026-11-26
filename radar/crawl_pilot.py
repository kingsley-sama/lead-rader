"""Crawl the pilot cities' sources listed in config/pilot_cities.json.

Adapters (the "adapter" field of each source):
  pages     entry pages -> project pages (by URL pattern or link text) -> page text + linked PDFs
            ("entry_is_project": true also stores the entry page itself, re-read every run;
             "entry_section": a regex that limits link discovery to one part of the entry page)
  gazette   official-journal index page -> issue PDFs from the last max_age_days
  pdf_list  fixed list of PDF URLs
  oparl     council papers through the city's OParl API (open standard): papers from the last max_age_days
            whose title is about development plans, with their main documents
  manual    PDFs someone downloaded by hand into "folder" (for sites that block crawlers)
  planas    Frankfurt planAS map service: every plan on "layers" (default bplan_iv, plans in progress)
            with its title, status and procedure dates; no developer, so leads arrive as D
  existing  city already has its own crawlers (Köln); skipped here
  none      listed for reference only

Incremental: a URL fetched before is skipped unless --refresh. Each document is stored once
with a content hash, so re-runs only add new or changed documents.
We never try to get past bot protection (403 / Cloudflare checks are logged and skipped).

Stdlib only (plus the `pdftotext` / `pdfinfo` CLIs from poppler-utils).

Usage:  python3 radar/crawl_pilot.py [--city darmstadt ...] [--limit N] [--refresh] [--no-pdfs]
Output: data/pilot/<city>/documents.json, data/pilot/<city>/files/*, data/pilot/<city>/crawl.log
"""

import argparse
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
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "pilot_cities.json"
OUT = ROOT / "data" / "pilot"
UA = "Mozilla/5.0 (compatible; ExposeprofiLeadRadar/0.1; research pilot)"
DELAY = 1.0  # seconds between requests, be polite
MAX_PDF_MB = 25
# expert reports (soil, noise, traffic, species ...) are long and never name the developer; skip them
SKIP_PDF = re.compile(r"Gutachten|Umweltbericht|Altlast|Schall|L(ä|ae)rm|Verkehrs(untersuchung|gutachten)|Artenschutz|"
                      r"Baugrund|Boden|Klima|Entw(ä|ae)sserung|Hydro|FFH|Kampfmittel|Luftschadstoff|Besonnung|"
                      r"Verschattung|Erschütterung|Faunist|Biotop|Vermessung|Kartierung|Stellungnahme", re.I)

MONTHS = {m: i for i, m in enumerate(["januar", "februar", "märz", "april", "mai", "juni", "juli", "august",
                                      "september", "oktober", "november", "dezember"], 1)}
log = logging.getLogger("crawl_pilot")


# ---------------------------------------------------------------- fetching

class Blocked(Exception):
    pass


def fetch(url, binary=False, retries=3, max_mb=None):
    url = urllib.parse.quote(url, safe=":/?&=%#+~")
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=90) as r:
                size = int(r.headers.get("Content-Length") or 0)
                if max_mb and size > max_mb * 1_000_000:
                    log.info("skipped, %.0f MB: %s", size / 1e6, url)
                    return None
                data = r.read()
            time.sleep(DELAY)
            return data if binary else data.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                raise Blocked(f"HTTP {e.code}") from e
            log.warning("fetch failed (%s/%s) %s: %s", attempt, retries, url, e)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            log.warning("fetch failed (%s/%s) %s: %s", attempt, retries, url, e)
        time.sleep(2 * attempt)
    log.error("GIVING UP %s", url)
    return None


# ---------------------------------------------------------------- parsing

def strip_tags(fragment):
    fragment = re.sub(r"<(script|style|nav|header|footer).*?</\1>", " ", fragment, flags=re.S | re.I)
    fragment = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>|</tr>", "\n", fragment)
    text = html.unescape(re.sub(r"<[^>]+>", " ", fragment))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*", "\n", text).strip()


def main_block(page):
    for pat in (r"<main[^>]*>(.*?)</main>", r'<div[^>]+id="(?:content|main|inhalt)"[^>]*>(.*)'):
        m = re.search(pat, page, re.S | re.I)
        if m:
            return m.group(1)
    return page


def links(page, base):
    """[(absolute url, link text)] in page order, without fragments."""
    out = []
    for _, href, text in re.findall(r"""<a[^>]+href=(["'])([^"'#][^"']*)\1[^>]*>(.*?)</a>""", page, re.S | re.I):
        url = urllib.parse.urljoin(base, html.unescape(href)).split("#")[0]
        out.append((url, re.sub(r"\s+", " ", strip_tags(text)).strip()))
    return out


def title_of(page):
    m = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S | re.I) or re.search(r"<title>(.*?)</title>", page, re.S | re.I)
    return re.sub(r"\s+", " ", strip_tags(m.group(1))).strip() if m else None


def german_date(s):
    m = re.match(r"(\d{1,2})\.\s*(\w+)\s+(\d{4})", s or "")
    if not m or m.group(2).lower() not in MONTHS:
        return None
    return date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))


def dates_in(text):
    found = set(re.findall(r"\b(20\d\d-\d\d-\d\d)\b", text))
    for d, mth, y in re.findall(r"\b(\d{1,2})\.\s?(\d{1,2})\.\s?(20\d\d)\b", text):
        if 1 <= int(mth) <= 12 and 1 <= int(d) <= 31:
            found.add(f"{y}-{int(mth):02d}-{int(d):02d}")
    for m in re.finditer(r"\b\d{1,2}\.\s*(?:%s)\s+20\d\d\b" % "|".join(MONTHS), text, re.I):
        dt = german_date(m.group(0))
        if dt:
            found.add(dt.isoformat())
    return sorted(found)


# ---------------------------------------------------------------- PDFs

def pdf_text(path):
    try:
        info = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, timeout=60).stdout
        pages = int(re.search(r"Pages:\s+(\d+)", info).group(1)) if "Pages:" in info else None
        subprocess.run(["pdftotext", "-layout", str(path), str(path.with_suffix(".txt"))],
                       check=True, capture_output=True, timeout=300)
        text = path.with_suffix(".txt").read_text(errors="replace")
    except (subprocess.SubprocessError, OSError, AttributeError) as e:
        log.warning("pdftotext failed for %s: %s", path, e)
        return None, None, True
    image_only = len(re.sub(r"\s", "", text)) < 20 * max(1, pages or 1)   # almost no text layer
    return text, pages, image_only


def safe_name(url):
    name = urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1]) or "index"
    name = re.sub(r"[^\w.\-]+", "_", name)[:80]
    return f"{hashlib.sha1(url.encode()).hexdigest()[:8]}_{name}"


# ---------------------------------------------------------------- store

class Store:
    def __init__(self, city):
        self.dir = OUT / city
        (self.dir / "files").mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "documents.json"
        self.docs = json.loads(self.path.read_text()) if self.path.exists() else []
        self.by_url = {d["url"]: d for d in self.docs}

    def known(self, url):
        return url in self.by_url

    def add(self, doc):
        doc["content_hash"] = hashlib.sha256(doc.pop("_text").encode()).hexdigest()
        old = self.by_url.get(doc["url"])
        if old and old["content_hash"] == doc["content_hash"]:
            old["last_checked_at"] = doc["fetched_at"]
            return False
        if old:
            self.docs.remove(old)
        self.docs.append(doc)
        self.by_url[doc["url"]] = doc
        return True

    def save(self):
        self.path.write_text(json.dumps(self.docs, ensure_ascii=False, indent=1))


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save_text(store, url, text, suffix=".txt"):
    path = store.dir / "files" / (safe_name(url) + suffix)
    path.write_text(text)
    return str(path.relative_to(ROOT))


def store_pdf(store, src, url, title, parent=None, published=None, refresh=False, data=None):
    if store.known(url) and not refresh:
        return 0
    label = urllib.parse.unquote(url.rsplit("/", 1)[-1]) + " " + (title or "")
    if src["adapter"] in ("pages", "oparl") and SKIP_PDF.search(label):
        log.info("skipped expert report: %s", url)
        return 0
    if data is None:
        data = fetch(url, binary=True, max_mb=MAX_PDF_MB)
    if not data or not data.startswith(b"%PDF"):
        log.warning("not a PDF: %s", url)
        return 0
    path = store.dir / "files" / (safe_name(url) if url.lower().endswith(".pdf") else safe_name(url) + ".pdf")
    path.write_bytes(data)
    text, pages, image_only = pdf_text(path)
    added = store.add({
        "source": src["name"], "adapter": src["adapter"], "kind": "pdf", "url": url, "title": title,
        "parent_url": parent, "published_at": published, "pages": pages, "image_only": image_only,
        "file": str(path.relative_to(ROOT)), "text_file": str(path.with_suffix(".txt").relative_to(ROOT)) if text else None,
        "dates_found": dates_in(text or ""), "fetched_at": now(), "_text": text or data.hex()[:2000]})
    log.info("pdf %s %s (%s pages%s)", "added" if added else "unchanged", url, pages, ", image only" if image_only else "")
    store.save()
    return int(added)


# ---------------------------------------------------------------- adapters

def crawl_pages(store, src, limit, refresh, pdfs):
    project_urls = []
    for entry in src["entry_urls"]:
        page = fetch(entry)
        if not page:
            continue
        if src.get("entry_section"):   # only the part of the entry page that lists plans in progress
            m = re.search(src["entry_section"], page, re.S | re.I)
            if not m:
                log.warning("%s: entry_section not found on %s, page layout may have changed", src["name"], entry)
                continue
            page = m.group(0)
        for url, text in links(page, entry):
            ok = (re.search(src["include"], url) if src.get("include") else False) or \
                 (re.search(src["include_link_text"], text) if src.get("include_link_text") else False)
            if ok and not (src.get("exclude") and re.search(src["exclude"], url)) and url not in project_urls \
                    and url.rstrip("/") not in [e.rstrip("/") for e in src["entry_urls"]]:
                project_urls.append(url)
    if src.get("entry_is_project"):   # e.g. Hanau: the participation page itself holds the plan and its PDFs
        project_urls = [e for e in src["entry_urls"] if e not in project_urls] + project_urls
    log.info("%s: %d project pages", src["name"], len(project_urls))
    added = 0
    for url in project_urls[:limit]:
        if store.known(url) and not refresh and not (src.get("entry_is_project") and url in src["entry_urls"]):
            continue
        page = fetch(url)
        if not page:
            continue
        body = main_block(page)
        text = strip_tags(body)
        pdf_links = [(u, t) for u, t in links(body, url) if re.search(r"\.pdf($|\?)", u, re.I)]
        added += store.add({
            "source": src["name"], "adapter": "pages", "kind": "page", "url": url, "title": title_of(page),
            "text_file": save_text(store, url, text), "pdf_links": [u for u, _ in pdf_links],
            "dates_found": dates_in(text), "fetched_at": now(), "_text": text})
        store.save()
        if pdfs and src.get("follow_pdfs"):
            for pu, pt in pdf_links:
                added += store_pdf(store, src, pu, pt or None, parent=url, refresh=refresh)
    return added


def crawl_gazette(store, src, limit, refresh, pdfs):
    page = fetch(src["url"])
    if not page:
        return 0
    cutoff = date.today() - timedelta(days=src.get("max_age_days", 365))
    issues, seen = [], set()
    for url, text in links(page, src["url"]):
        m = re.search(src["link_text"], text)
        if not m or not url.lower().split("?")[0].endswith(".pdf") or url in seen:
            continue
        published = german_date(m.group("date"))
        if published and published >= cutoff:
            seen.add(url)
            issues.append((published, url, text))
    issues.sort(reverse=True)   # newest first
    log.info("%s: %d issues since %s", src["name"], len(issues), cutoff)
    if not pdfs:
        return 0
    return sum(store_pdf(store, src, url, text, published=published.isoformat(), refresh=refresh)
               for published, url, text in issues[:limit])


PLANNING_PAPER = re.compile(r"Bebauungsplan|B-Plan|vorhabenbezogen|Aufstellungsbeschluss|Satzungsbeschluss|Offenlage|"
                            r"öffentliche Auslegung|Bauleitplan|städtebaulicher Vertrag|Wohnquartier|Wohnbebauung|"
                            r"Baugebiet|Rahmenplan|Quartiersentwicklung|Konversion", re.I)
PLAN_DRAWING = re.compile(r"Plan(zeichnung|darstellung|entwurf)|Karte|Lageplan|Geltungsbereich|Übersichtsplan|Luftbild|"
                          r"Foto|Abgrenzung|Visualisierung", re.I)


def get_json(url):
    data = fetch(url)
    try:
        return json.loads(data) if data else None
    except ValueError:
        log.warning("not JSON: %s", url)
        return None


def crawl_oparl(store, src, limit, refresh, pdfs):
    """src: papers_url (the body's paper list), max_age_days, optional title_pattern / skip_paper_types / max_files.
    Lists are walked newest first and stop after two pages that are entirely older than the cutoff."""
    cutoff = (date.today() - timedelta(days=src.get("max_age_days", 730))).isoformat()
    title_re = re.compile(src["title_pattern"], re.I) if src.get("title_pattern") else PLANNING_PAPER
    skip_types = re.compile(src.get("skip_paper_types", r"Anfrage"), re.I)
    url, old_pages, pages, papers = src["papers_url"], 0, 0, []
    while url and old_pages < 2 and pages < src.get("max_pages", 400):
        page = get_json(url)
        if not page:
            break
        pages += 1
        rows = page.get("data", [])
        dates = [(p.get("date") or p.get("created") or "")[:10] for p in rows]
        old_pages = old_pages + 1 if rows and all(d and d < cutoff for d in dates) else 0
        for p in rows:
            d = (p.get("date") or p.get("created") or "")[:10]
            if d and d >= cutoff and title_re.search(p.get("name") or "") and not skip_types.search(p.get("paperType") or ""):
                papers.append(p)
        url = (page.get("links") or {}).get("next")
    log.info("%s: %d planning papers since %s (%d list pages)", src["name"], len(papers), cutoff, pages)
    added = 0
    for p in papers[:limit]:
        if store.known(p["id"]) and not refresh:
            continue
        files = [f for f in [p.get("mainFile")] + (p.get("auxiliaryFile") or []) if isinstance(f, dict)]
        files = [f for f in files if "pdf" in (f.get("mimeType") or "pdf") and not PLAN_DRAWING.search(f.get("name") or "")]
        meta = f"{p.get('name')}\nDrucksache {p.get('reference') or ''} ({p.get('paperType') or ''}), {p.get('date') or ''}"
        added += store.add({
            "source": src["name"], "adapter": "oparl", "kind": "page", "url": p["id"], "title": p.get("name"),
            "published_at": p.get("date"), "text_file": save_text(store, p["id"], meta),
            "pdf_links": [f.get("accessUrl") for f in files], "dates_found": dates_in(meta), "fetched_at": now(),
            "web": p.get("web"), "_text": meta})
        store.save()
        if pdfs:
            for f in files[: src.get("max_files", 4)]:
                u = f.get("downloadUrl") or f.get("accessUrl")
                if u:
                    added += store_pdf(store, src, u, f.get("name"), parent=p["id"], published=p.get("date"),
                                       refresh=refresh)
    return added


def crawl_pdf_list(store, src, limit, refresh, pdfs):
    return sum(store_pdf(store, src, url, None, refresh=refresh) for url in src["pdf_urls"][:limit]) if pdfs else 0


def crawl_manual(store, src, limit, refresh, pdfs):
    folder = ROOT / src["folder"]
    folder.mkdir(parents=True, exist_ok=True)
    added = 0
    for path in sorted(folder.glob("*.pdf"))[:limit]:
        url = "file://" + str(path.relative_to(ROOT))
        added += store_pdf(store, src, url, path.stem, refresh=refresh, data=path.read_bytes())
    log.info("%s: %d PDFs in %s", src["name"], len(list(folder.glob('*.pdf'))), src["folder"])
    return added


def planas_search(base, query):
    url = base + "search/search?" + urllib.parse.urlencode({"datasets": "satzung", "searchtext": query})
    data = fetch(url)
    groups = json.loads(data) if data else []
    return groups[0]["items"] if groups else []


def planas_attributes(src, item):
    """{attribute: value} of the plan, or {}. The search point can fall outside an odd-shaped plan,
    so the bbox centre and four inner points are tried after it."""
    x0, y0, x1, y1 = item.get("bbox") or [item["x"], item["y"]] * 2
    points = [(item["x"], item["y"]), ((x0 + x1) / 2, (y0 + y1) / 2)]
    points += [(x0 + (x1 - x0) * fx, y0 + (y1 - y0) * fy) for fx in (0.3, 0.7) for fy in (0.3, 0.7)]
    for x, y in points:
        attrs = planas_feature_info(src, item, x, y)
        if attrs:
            return attrs
    return {}


def planas_feature_info(src, item, x, y):
    """WMS GetFeatureInfo at (x, y) -> attributes of the feature whose plan number matches, or {}."""
    r = 50
    params = {"SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetFeatureInfo", "CRS": "EPSG:25832",
              "LAYERS": item["layer"], "QUERY_LAYERS": item["layer"], "BBOX": f"{x - r},{y - r},{x + r},{y + r}",
              "WIDTH": 101, "HEIGHT": 101, "I": 50, "J": 50, "INFO_FORMAT": "text/xml", "FEATURE_COUNT": 20,
              "WITH_GEOMETRY": "false", "FI_POINT_TOLERANCE": 10}
    xml = fetch(src["ows_url"] + "?" + urllib.parse.urlencode(params)) or ""
    number = item["text"].split(":", 1)[0].strip()
    for feature in re.findall(r"<Feature\b.*?</Feature>", xml, re.S):
        attrs = {html.unescape(k): html.unescape(v)
                 for k, v in re.findall(r'<Attribute name="([^"]*)" value="([^"]*)"', feature)}
        if attrs.get("Bebauungsplan") == number:
            return {k: v for k, v in attrs.items() if v != "NULL" and not k.startswith("label_")}
    return {}


def crawl_planas(store, src, limit, refresh, pdfs):
    """Frankfurt planAS (QWC2 / QGIS Server): development plans in progress, one record per plan.

    The plan search returns at most 100 hits, so it is walked by plan-number prefix (B0 ... B9),
    splitting any prefix that hits the cap. Every plan on the configured layers is then looked up
    with WMS GetFeatureInfo for its title, status and procedure dates. Plans are re-read every run
    (one small request each), so status and Offenlage changes show up as changed documents.
    """
    base, layers, cap = src["url"], set(src.get("layers", ["bplan_iv"])), 100
    plans, queue = {}, [f"B{d}" for d in range(10)]
    while queue:
        prefix = queue.pop(0)
        items = planas_search(base, prefix)
        if len(items) >= cap and len(prefix) < 6:
            queue.extend(prefix + str(d) for d in range(10))
        for it in items:
            if it.get("layer") in layers:
                plans.setdefault(it["id"], it)
    log.info("%s: %d plans on %s", src["name"], len(plans), ", ".join(sorted(layers)))
    added = 0
    for item in sorted(plans.values(), key=lambda i: i["text"])[:limit]:
        attrs = planas_attributes(src, item)
        number, _, name = item["text"].partition(":")
        # built from the search point, not the feature's own link, so the URL (the store key) stays the same
        # whether or not the feature info was found this run
        url = f"{base}?t=bau_planungsrecht&l={item['layer']}&c={item['x']:.0f},{item['y']:.0f}&s=5000"
        link = re.search(r'href="([^"]+)"', attrs.pop("kurzlink_planas", ""))
        if link:
            attrs["planas_link"] = html.unescape(link.group(1))
        title = f"Bebauungsplan {number.strip()}: {attrs.get('Titel') or name.strip()}"
        lines = [title, f"Stadt Frankfurt am Main, planAS layer {item['layer']}"]
        lines += [f"{k}: {v}" for k, v in attrs.items() if k not in ("Bebauungsplan", "Titel", "planas_link")]
        if not attrs:
            log.warning("no feature info for %s, storing search hit only", number.strip())
        text = "\n".join(lines)
        added += store.add({
            "source": src["name"], "adapter": "planas", "kind": "page", "url": url, "title": title,
            "plan_number": number.strip(), "layer": item["layer"], "attributes": attrs,
            "coordinates_epsg25832": [round(item["x"]), round(item["y"])],
            "text_file": save_text(store, url, text), "pdf_links": [],
            "dates_found": dates_in(text), "fetched_at": now(), "_text": text})
        store.save()
    return added


ADAPTERS = {"pages": crawl_pages, "gazette": crawl_gazette, "pdf_list": crawl_pdf_list, "manual": crawl_manual,
            "planas": crawl_planas, "oparl": crawl_oparl}


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", nargs="*", help="city keys from config/pilot_cities.json (default: all)")
    ap.add_argument("--limit", type=int, default=None, help="max project pages / issues per source")
    ap.add_argument("--refresh", action="store_true", help="re-fetch URLs seen before")
    ap.add_argument("--no-pdfs", action="store_true")
    ap.add_argument("--skip-adapters", nargs="*", default=[], help="adapter names to leave out, e.g. planas")
    args = ap.parse_args()

    cities = json.loads(CONFIG.read_text())["cities"]
    for c in cities:
        if args.city and c["key"] not in args.city:
            continue
        store = Store(c["key"])
        handler = logging.FileHandler(store.dir / "crawl.log")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
        log.addHandler(handler)
        added = 0
        for src in c["sources"]:
            fn = ADAPTERS.get(src["adapter"])
            if not fn or src["adapter"] in args.skip_adapters:
                continue
            try:
                added += fn(store, src, args.limit, args.refresh, not args.no_pdfs)
            except Blocked as e:
                log.error("%s blocked (%s): %s. Not bypassing; use a manual download instead.", src["name"], e, src["url"])
            store.save()
        log.removeHandler(handler)
        print(f"{c['city']}: {added} new or changed documents, {len(store.docs)} total -> {store.path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
