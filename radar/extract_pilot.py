"""LLM fact extraction for the pilot cities' crawled documents (data/pilot/<city>/documents.json).

Unlike the Cologne pipeline (one record per known project), these sources mix many projects:
an Amtsblatt issue holds dozens of notices, a Darmstadt plan page links several PDFs. So every
call returns a list of projects, each with a quote for every fact. Unknown values stay null.

Work units:
  pages adapter        one project page + the relevant paragraphs of its PDFs
  gazette / pdf_list   one PDF, split into chunks of about CHUNK_CHARS (by page), only pages
  / manual             that mention a building project are sent

Results are cached in data/pilot/<city>/facts.json by unit and a hash of model, prompt and text, so
re-runs only send new or changed documents (or everything after a prompt change). build_pilot_leads.py turns them into leads.

Usage:  python3 radar/extract_pilot.py [--city darmstadt ...] [--dry-run] [--limit N] [--model M] [--force]
"""

import argparse
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from llm_extract import DEFAULT_MODEL, api_key

ROOT = Path(__file__).resolve().parent.parent
PILOT = ROOT / "data" / "pilot"
API_URL = "https://api.openai.com/v1/chat/completions"
CHUNK_CHARS = 60_000
UNIT_MAX_CHARS = 100_000   # per call; a project page plus its PDFs is cut here
PAGE_KEYWORDS = re.compile(r"Bebauungsplan|Vorhaben|Bauvorhaben|Baugenehmigung|Wohneinheiten|Wohnungen|Wohnbebauung|"
                           r"Neubau|Geschossfläche|Investor|Projektentwickl|Bauherr|Aufstellungsbeschluss|Satzung|"
                           r"Immobilie|Grundstück|Liegenschaft|Areal|Gelände|Quartier|Abriss|Rückbau|Umbau", re.I)
SEND_WHOLE_BELOW = 100_000   # short journals are sent in full: notices that matter can lack every keyword
PARA_KEYWORDS = re.compile(r"Vorhabenträger|Projektentwickler|Investor|Bauherr|Eigentümer|GmbH|AG\b|KG\b|eG\b|"
                           r"Wohneinheiten|Wohnungen|Geschossfläche|BGF|Hektar|Miet|Eigentum|gefördert|"
                           r"Baubeginn|Fertigstellung|Architekt|Wettbewerb|Anlass|Ziel", re.I)

SYSTEM = """You extract building projects from German municipal sources: planning pages, development plans
(Bebauungspläne), official journals (Amtsblatt) with public notices and building permits, and press releases.
The city is given. A source may contain one project or many; return each concrete development separately.

Rules:
- Use only what the text states. If a fact is not explicitly supported, return null. Never guess.
- Only return concrete development projects (buildings to be built, converted or extended). Skip notices
  that are not about a development: elections, budgets, fees, staff, road closures, tenders for services.
  If a plan is clearly non-commercial (school, park, road, utility), still return it but say so in project_type.
- Also return council agenda items, questions or notices that name a specific property or site that may be
  redeveloped (e.g. "VBL-Immobilien am Oeder Weg", "Areal der ehemaligen ..."), even with few facts. Use the
  property or site as project_name, leave unknown facts null and set confidence to "low": these are signals
  for further research.
- developer_name is the private company that develops the project: Vorhabenträger(in), Projektentwickler(in),
  Investor(in) or Bauherr(in). Do not confuse it with the landowner, the architect, report authors, utilities
  or the city. Give the full legal name as written.
- units_min / units_max: homes (Wohnungen / Wohneinheiten) in THIS project, not city-wide figures. If the
  number is hotel rooms or student beds, set units_are_rooms = true.
- tenure: "for sale" (Eigentumswohnungen, Kauf), "rental" (Mietwohnungen), "mixed sale/rental", else "unknown".
- publicly_owned_land / is_subsidised: true only when stated.
- Every non-null fact needs an evidence entry with a short verbatim German quote and the page or document label."""

NS = {"type": ["string", "null"]}
NI = {"type": ["integer", "null"]}
NN = {"type": ["number", "null"]}
NB = {"type": ["boolean", "null"]}
PROJECT = {
    "type": "object",
    "properties": {
        "project_name": {"type": "string", "description": "plan title or project name as written"},
        "planning_reference": {"type": ["string", "null"], "description": "e.g. 'O 36', 'Nr. 4532'"},
        "address": NS, "district": NS,
        "developer_name": NS,
        "developer_role": {"type": ["string", "null"], "description": "German term used, e.g. Vorhabenträgerin"},
        "landowner_name": NS, "architect_name": NS,
        "project_type": {"type": ["string", "null"],
                         "description": "residential | mixed-use | office | hotel | retail | logistics | public | other"},
        "tenure": {"type": "string", "enum": ["for sale", "rental", "mixed sale/rental", "unknown"]},
        "units_min": NI, "units_max": NI,
        "units_are_rooms": {"type": "boolean"},
        "floor_area_m2": NN,
        "is_subsidised": NB, "publicly_owned_land": NB,
        "planning_stage": {"type": ["string", "null"],
                           "description": "as stated, e.g. Aufstellungsbeschluss, frühzeitige Beteiligung, Offenlage, "
                                          "Satzungsbeschluss, Baugenehmigung, im Bau"},
        "construction_status": NS,
        "marketing_mentioned": {"type": ["string", "null"],
                                "description": "any sign of sales or letting: Vertrieb, Makler, Kaufpreis, project website"},
        "key_dates": {"type": "array", "items": {
            "type": "object", "properties": {"date": {"type": "string"}, "event": {"type": "string"}},
            "required": ["date", "event"], "additionalProperties": False}},
        "evidence": {"type": "array", "items": {
            "type": "object",
            "properties": {"field": {"type": "string"}, "quote": {"type": "string"}, "where": {"type": "string"}},
            "required": ["field", "quote", "where"], "additionalProperties": False}},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["project_name", "planning_reference", "address", "district", "developer_name", "developer_role",
                 "landowner_name", "architect_name", "project_type", "tenure", "units_min", "units_max",
                 "units_are_rooms", "floor_area_m2", "is_subsidised", "publicly_owned_land", "planning_stage",
                 "construction_status", "marketing_mentioned", "key_dates", "evidence", "confidence"],
    "additionalProperties": False,
}
SCHEMA = {"type": "object", "properties": {"projects": {"type": "array", "items": PROJECT}},
          "required": ["projects"], "additionalProperties": False}


def read(rel):
    return (ROOT / rel).read_text(errors="replace") if rel and (ROOT / rel).exists() else ""


def relevant_paragraphs(text, window=1):
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n(?=[A-ZÄÖÜ0-9])", text) if p.strip()]
    keep = set()
    for i, p in enumerate(paras):
        if PARA_KEYWORDS.search(p):
            keep.update(range(max(0, i - window), min(len(paras), i + window + 1)))
    return "\n".join(paras[i] for i in sorted(keep))


def work_units(docs):
    """[(unit_id, source_url, title, text)] for one city."""
    units, by_url = [], {d["url"]: d for d in docs}
    for d in docs:
        if d["kind"] == "page":
            parts = [f"[Project page] {d['title']}\n{read(d['text_file'])}"]
            for pu in d.get("pdf_links", []):
                p = by_url.get(pu)
                if p and p.get("text_file") and not p.get("image_only"):
                    body = relevant_paragraphs(read(p["text_file"]))[:15000]
                    if body:
                        parts.append(f"[PDF: {p.get('title') or pu.rsplit('/', 1)[-1]}]\n{body}")
            units.append((d["url"], d["url"], d["title"], "\n\n".join(parts)[:UNIT_MAX_CHARS]))
        elif d["kind"] == "pdf" and not d.get("parent_url") and d.get("text_file") and not d.get("image_only"):
            pages = read(d["text_file"]).split("\f")
            chunk, n, start = [], 0, 1
            whole = sum(len(p) for p in pages) < SEND_WHOLE_BELOW
            for i, page in enumerate(pages, 1):
                if not page.strip() or not (whole or PAGE_KEYWORDS.search(page)):
                    continue
                if sum(len(c) for c in chunk) + len(page) > CHUNK_CHARS and chunk:
                    units.append((f"{d['url']}#c{n}", d["url"], d["title"], "\n".join(chunk)))
                    chunk, n = [], n + 1
                chunk.append(f"[page {i}]\n{page}")
            if chunk:
                units.append((f"{d['url']}#c{n}", d["url"], d["title"], "\n".join(chunk)))
    return units


def call(key, model, city, title, text, retries=3):
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": f"CITY: {city}\nSOURCE: {title}\n\n{text}"}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "projects", "strict": True, "schema": SCHEMA}},
    }).encode()
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(API_URL, data=body, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            if e.code in (429, 500, 502, 503) and attempt < retries:
                time.sleep(10 * attempt)
                continue
            raise RuntimeError(f"HTTP {e.code}: {detail}")
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == retries:
                raise RuntimeError(f"network: {e}")
            time.sleep(15 * attempt)
    choice = data["choices"][0]
    if choice["message"].get("refusal"):
        raise RuntimeError(f"refused: {choice['message']['refusal']}")
    if choice["finish_reason"] == "length":
        raise RuntimeError("output cut off (length)")
    return json.loads(choice["message"]["content"])["projects"], data.get("usage", {})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", nargs="*")
    ap.add_argument("--model", default=os.environ.get("OPENAI_MODEL", DEFAULT_MODEL))
    ap.add_argument("--limit", type=int, help="max work units per city")
    ap.add_argument("--dry-run", action="store_true", help="show units and input sizes, call nothing")
    ap.add_argument("--force", action="store_true", help="ignore the cache")
    args = ap.parse_args()

    cities = json.loads((ROOT / "config" / "pilot_cities.json").read_text())["cities"]
    key = None if args.dry_run else api_key()
    total_chars = tokens_in = tokens_out = 0
    for c in cities:
        path = PILOT / c["key"] / "documents.json"
        if (args.city and c["key"] not in args.city) or not path.exists():
            continue
        units = work_units(json.loads(path.read_text()))[: args.limit]
        cache_path = PILOT / c["key"] / "facts.json"
        cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
        new = [(u, h) for u in units if (h := hashlib.sha256((args.model + SYSTEM + u[3]).encode()).hexdigest()[:16])
               and (args.force or cache.get(u[0], {}).get("_hash") != h)]
        chars = sum(len(u[3]) for u, _ in new)
        total_chars += chars
        print(f"{c['city']}: {len(units)} units, {len(new)} to send (~{chars / 3.5 / 1000:.0f}k input tokens)")
        if args.dry_run:
            for (uid, _, title, text), _ in new:
                print(f"   {len(text):>7} chars  {(title or uid)[:80]}")
            continue
        for (uid, src, title, text), digest in new:
            try:
                projects, usage = call(key, args.model, c["city"], title or src, text)
            except Exception as e:   # one bad unit must not stop the run
                print(f"   FAILED {(title or uid)[:60]}: {e}")
                continue
            tokens_in += usage.get("prompt_tokens", 0)
            tokens_out += usage.get("completion_tokens", 0)
            cache[uid] = {"_hash": digest, "_model": args.model, "source_url": src, "source_title": title,
                          "projects": projects}
            cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
            print(f"   ok {(title or uid)[:60]}: {len(projects)} projects")
    if args.dry_run:
        print(f"total ~{total_chars / 3.5 / 1000:.0f}k input tokens would be sent ({args.model})")
    elif tokens_in:
        print(f"tokens: {tokens_in:,} in / {tokens_out:,} out ({args.model})")


if __name__ == "__main__":
    main()
