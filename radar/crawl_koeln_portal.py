"""Crawl Cologne's participation portal (Bauleitplanung Online / DiPlanung).

The portal lists only procedures with an open or recent public consultation,
but its descriptions often name the developer ("Vorhabenträger") and it
hosts the full consultation documents.

  - procedure list:   /verfahren/suche/ajax?search=&orgaSlug=koeln  (JSON:API)
  - procedure detail: /verfahren/<id>/public/detail                 (HTML)
  - documents:        /file/<slug>/<uuid>                           (PDF)

Usage:  python3 radar/crawl_koeln_portal.py [--max-mb 40] [--no-pdfs]
Output: data/koeln_portal/procedures.json, procedures.csv,
        data/koeln_portal/pdfs/<id>/*.pdf (+ .txt), crawl.log
"""

import argparse
import csv
import json
import logging
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from crawl_koeln_index import fetch, iso_dates, links_in, strip_tags

PORTAL = "https://nw.bauleitplanung-online.de"
LIST_URL = PORTAL + "/verfahren/suche/ajax?search=&orgaSlug=koeln"
OUT = Path(__file__).resolve().parent.parent / "data" / "koeln_portal"
FILE_RE = re.compile(r"^/file/[\w-]+/[0-9a-f-]{36}$")
SIZE_RE = re.compile(r"\((\w+)\s+([\d.]+)\s*MB\)")

log = logging.getLogger("portal")


def list_procedures():
    data = fetch(LIST_URL)
    if data is None:
        return []
    procs = []
    for item in json.loads(data)["data"]:
        a = item["attributes"]
        procs.append({
            "id": item["id"],
            "name": (a.get("externalName") or a.get("name") or "").strip(),
            "url": f"{PORTAL}/verfahren/{item['id']}/public/detail",
            "description": strip_tags(a.get("externalDescription") or ""),
            "phase": (a.get("externalPhaseTranslationKey") or "").rsplit(".", 1)[-1],
            "participation_start": a.get("externalStartDate"),
            "participation_end": a.get("externalEndDate"),
            "owner": (a.get("owningOrganisationName") or "").strip(),
            "coordinate_epsg3857": a.get("coordinate"),
        })
    return procs


def documents(page):
    """[{url, label, type, size_mb}] from a procedure detail page."""
    docs = {}
    for href, text in links_in(page):
        if not FILE_RE.match(href or ""):
            continue
        url = PORTAL + href
        label = re.sub(r"^Herunterladen\s*", "", text).strip()
        m = SIZE_RE.search(label)
        entry = docs.setdefault(url, {"url": url, "label": "", "type": None, "size_mb": None})
        if m:  # the labelled link wins over the bare "Herunterladen" button
            entry.update(label=SIZE_RE.sub("", label).strip(), type=m.group(1),
                         size_mb=float(m.group(2)))
    return list(docs.values())


def download(proc, max_mb):
    for doc in proc["documents"]:
        if doc["type"] not in (None, "pdf"):
            doc["status"] = "skipped_not_pdf"
            continue
        if doc["size_mb"] and doc["size_mb"] > max_mb:
            doc["status"] = f"skipped_over_{max_mb}mb"
            continue
        name = re.sub(r"[^\w.-]+", "_", doc["label"] or doc["url"].rsplit("/", 1)[-1])[:80]
        dest = OUT / "pdfs" / proc["id"] / f"{name}.pdf"
        if not dest.exists():
            data = fetch(doc["url"], binary=True)
            if data is None:
                doc["status"] = "fetch_failed"
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        txt = dest.with_suffix(".txt")
        subprocess.run(["pdftotext", "-layout", str(dest), str(txt)], capture_output=True)
        chars = len(txt.read_text(errors="replace").strip()) if txt.exists() else 0
        info = subprocess.run(["pdfinfo", str(dest)], capture_output=True, text=True).stdout
        pages = int(m.group(1)) if (m := re.search(r"Pages:\s+(\d+)", info)) else None
        doc.update(file=str(dest.relative_to(OUT)), pages=pages, text_chars=chars,
                   image_only=pages is not None and chars < 100 * pages, status="ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-mb", type=float, default=40, help="skip larger PDFs")
    ap.add_argument("--no-pdfs", action="store_true")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(OUT / "crawl.log"), logging.StreamHandler()])

    procs = list_procedures()
    log.info("portal lists %s Cologne procedures", len(procs))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for p in procs:
        page = fetch(p["url"])
        p["documents"] = documents(page) if page else []
        p["page_text"] = strip_tags(page) if page else ""
        p["dates_found"] = iso_dates(p["description"] + "\n" + p["page_text"])
        p["first_seen_at"] = now
        if not args.no_pdfs:
            download(p, args.max_mb)
        log.info("%s  docs=%s", p["name"], len(p["documents"]))

    (OUT / "procedures.json").write_text(json.dumps(procs, ensure_ascii=False, indent=2))
    cols = ["id", "name", "url", "phase", "participation_start", "participation_end",
            "description", "n_documents", "document_labels"]
    with open(OUT / "procedures.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for p in procs:
            w.writerow({**p, "n_documents": len(p["documents"]),
                        "document_labels": " | ".join(d["label"] for d in p["documents"])})
    log.info("done")


if __name__ == "__main__":
    main()
