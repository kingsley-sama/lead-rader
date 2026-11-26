"""Fetch council papers (OParl) for the lead candidates.

The city index links each project to Cologne's council system (SessionNet):
  vo0050.asp?__kvonr=N  ->  OParl  papers/vo/N
  to0050.asp?__ktonr=N  ->  OParl  agendaitems/N -> consultation -> paper
For every paper we download its main and auxiliary PDFs (skipping boundary
maps and plan drawings) and extract text.

Only reachable from a German IP: connect the VPN first. The script stops with
a clear message if the council system does not answer.

Usage:  python3 radar/crawl_koeln_council.py [--all]   (--all: every index project, not just candidates)
Output: data/koeln_council/papers.json, pdfs/<slug>/*.pdf (+ .txt), crawl.log
"""

import argparse
import json
import logging
import re
import subprocess
import urllib.parse
from pathlib import Path

from build_leads import build_records, doc_kind, exclusion_reason, load, project_text
from crawl_koeln_index import fetch

OPARL = "https://buergerinfo.stadt-koeln.de/oparl/bodies/stadtverwaltung_koeln"
OUT = Path(__file__).resolve().parent.parent / "data" / "koeln_council"
SKIP_KINDS = {"map", "drawing"}

log = logging.getLogger("council")


def get_json(url):
    data = fetch(url, retries=2)
    try:
        return json.loads(data) if data else None
    except ValueError:
        return None


def paper_for(link):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
    if "__kvonr" in q:
        return get_json(f"{OPARL}/papers/vo/{q['__kvonr'][0]}")
    if "__ktonr" in q:
        item = get_json(f"{OPARL}/agendaitems/{q['__ktonr'][0]}")
        consultation = item and item.get("consultation") and get_json(item["consultation"])
        return consultation and consultation.get("paper") and get_json(consultation["paper"])
    return None


def download(file_obj, slug):
    name = re.sub(r"[^\w.-]+", "_", file_obj.get("name") or file_obj["fileName"])[:80]
    dest = OUT / "pdfs" / slug / f"{name}_{file_obj['fileName']}"
    if not dest.exists():
        data = fetch(file_obj["accessUrl"], binary=True, retries=2)
        if data is None:
            return {"status": "fetch_failed"}
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    txt = dest.with_suffix(".txt")
    subprocess.run(["pdftotext", "-layout", str(dest), str(txt)], capture_output=True)
    chars = len(txt.read_text(errors="replace").strip()) if txt.exists() else 0
    return {"status": "ok", "file": str(dest.relative_to(OUT)), "text_chars": chars}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(OUT / "crawl.log"), logging.StreamHandler()])

    if get_json(f"{OPARL}") is None:
        raise SystemExit("Council system (OParl) not reachable. Connect the VPN (German server) and retry.")

    index, portal, press, _ = load()
    wanted = None
    if not args.all:  # only projects that survive the relevance filter
        wanted = {s["url"] for r in build_records(index, portal, press)
                  if not exclusion_reason(r, project_text(r)) for s in r["sources"]}

    results = []
    for p in index:
        if wanted is not None and p["url"] not in wanted:
            continue
        for link in p["links"]["council"]:
            paper = paper_for(link["url"])
            if not paper:
                log.warning("no paper for %s (%s)", p["slug"], link["url"])
                results.append({"slug": p["slug"], "link": link["url"], "status": "not_found"})
                continue
            files = [f for f in [paper.get("mainFile")] + paper.get("auxiliaryFile", []) if f]
            docs = []
            for f in files:
                kind = doc_kind(f.get("name", ""))
                if kind in SKIP_KINDS or f.get("mimeType") != "application/pdf":
                    docs.append({"label": f.get("name"), "url": f["accessUrl"], "status": f"skipped_{kind}"})
                    continue
                docs.append({"label": f.get("name"), "url": f["accessUrl"], **download(f, p["slug"])})
            results.append({"slug": p["slug"], "link": link["url"], "paper_id": paper["id"],
                            "paper_name": paper.get("name"), "reference": paper.get("reference"),
                            "date": paper.get("date"), "paper_type": paper.get("paperType"),
                            "documents": docs, "status": "ok"})
            log.info("%s  %s  %s files", p["slug"], paper.get("reference"),
                     sum(d["status"] == "ok" for d in docs))

    (OUT / "papers.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    ok = [r for r in results if r["status"] == "ok"]
    log.info("done: %s links, %s papers, %s PDFs", len(results), len(ok),
             sum(d["status"] == "ok" for r in ok for d in r["documents"]))


if __name__ == "__main__":
    main()
