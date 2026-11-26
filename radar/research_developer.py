"""Developer research: the enrichment step for leads whose source does not name a developer.

Official journals (München, Nürnberg, Frankfurt) list building permits by address and unit count but not
the applicant, and many plan pages name no Vorhabenträger. For each such lead that is worth it (verdict D and at least MIN_UNITS homes), ask the model with web search who develops the project:
developer, parent group, website, and any sale / rental signal. Only companies named in a returned page
are accepted, each with the URL and a quote. Not found stays null.

Results are cached in data/pilot/developers.json by lead key; build_pilot_leads.py merges them and the
classifier then re-triages the lead (a found private developer moves it from D to A/B/C).

Usage:  python3 radar/research_developer.py [--city München ...] [--dry-run] [--limit N] [--min-units 10]
"""

import argparse
import json
import re
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from llm_extract import DEFAULT_MODEL, api_key

ROOT = Path(__file__).resolve().parent.parent
LEADS = ROOT / "data" / "pilot" / "leads.json"
OUT = ROOT / "data" / "pilot" / "developers.json"
MIN_UNITS = 10

SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "developer_name": {"type": ["string", "null"], "description": "full legal name as written on the page"},
        "developer_group": {"type": ["string", "null"], "description": "parent group if the developer is a project company"},
        "developer_role": {"type": ["string", "null"], "description": "Bauherr, Projektentwickler, Investor, Bauträger ..."},
        "developer_type": {"type": "string", "enum": [
            "private developer", "housing cooperative", "municipal housing company", "rental landlord",
            "investor / fund", "owner-occupier", "public body", "church / religious body", "private person", "unknown"]},
        "website": {"type": ["string", "null"]},
        "project_website": {"type": ["string", "null"]},
        "tenure": {"type": "string", "enum": ["for sale", "rental", "mixed sale/rental", "unknown"]},
        "architect_name": {"type": ["string", "null"]},
        "status_note": {"type": "string", "description": "what the sources say about stage, sales or construction"},
        "sources": {"type": "array", "items": {
            "type": "object",
            "properties": {"url": {"type": "string"}, "quote": {"type": "string"}},
            "required": ["url", "quote"], "additionalProperties": False}},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["found", "developer_name", "developer_group", "developer_role", "developer_type", "website",
                 "project_website", "tenure", "architect_name", "status_note", "sources", "confidence"],
    "additionalProperties": False,
}


def prompt(lead):
    facts = []
    if lead.get("address"):
        facts.append(f"address: {lead['address']}")
    if lead.get("district"):
        facts.append(f"district: {lead['district']}")
    if lead.get("units_max"):
        facts.append(f"about {lead['units_max']} homes")
    if lead.get("planning_reference"):
        facts.append(f"plan reference: {lead['planning_reference']}")
    if lead.get("planning_stage_raw"):
        facts.append(f"stage per city document: {lead['planning_stage_raw']}")
    return (
        f"Building project in {lead['city']}, Germany: '{lead['project_name']}' ({'; '.join(facts) or 'no further details'}). "
        "The city's planning or permit notice does not name who develops it. Search the web (developer and architect "
        "websites, project websites, local press, ImmoScout24 / Immowelt listings, Handelsregister references) to find "
        "the developer (Bauherr / Projektentwickler / Bauträger / Investor), its parent group if it is a project company, "
        "and its website. Also note whether homes are for sale or for rent. Match on the exact address or project name; "
        "do not report a company just because it builds elsewhere in the same city. If nothing reliable comes up, set "
        "found = false and leave the names null. Only cite URLs that your search returned, each with a short quote."
    )


def research(key, model, lead):
    body = json.dumps({
        "model": model, "tools": [{"type": "web_search"}], "input": prompt(lead),
        "text": {"format": {"type": "json_schema", "name": "developer_research", "schema": SCHEMA, "strict": True}},
    }).encode()
    req = urllib.request.Request("https://api.openai.com/v1/responses", data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=240) as r:
        data = json.load(r)
    usage = data.get("usage", {})
    usage["_searches"] = sum(1 for item in data.get("output", []) if item.get("type") == "web_search_call")
    for item in data.get("output", []):
        if item.get("type") == "message":
            for c in item["content"]:
                if c.get("type") == "output_text":
                    return json.loads(c["text"]), usage
    raise RuntimeError("no answer in response")


def worth_it(lead, min_units, unknown_size=False):
    if lead.get("developer_name") or (lead.get("verdict") or "?")[0] != "D":
        return False
    units = lead.get("units_max") or lead.get("units_min") or 0
    if not units and unknown_size:   # plan registers (Frankfurt planAS) give no size: research housing plans anyway
        return bool(re.search(r"residential|mixed", lead.get("project_type") or "", re.I))
    return units >= min_units and not lead.get("units_are_rooms")   # permits for 1-9 homes are not worth a search


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", nargs="*")
    ap.add_argument("--model", default=os.environ.get("OPENAI_MODEL", DEFAULT_MODEL))
    ap.add_argument("--limit", type=int)
    ap.add_argument("--min-units", type=int, default=MIN_UNITS)
    ap.add_argument("--unknown-size", action="store_true",
                    help="also research residential / mixed-use leads whose size is unknown")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not LEADS.exists():
        raise SystemExit("data/pilot/leads.json not found: run radar/build_pilot_leads.py first")
    leads = json.loads(LEADS.read_text())
    cache = json.loads(OUT.read_text()) if OUT.exists() else {}
    todo = [l for l in leads if worth_it(l, args.min_units, args.unknown_size) and (not args.city or l["city"] in args.city)
            and l["dedupe_key"] not in cache][: args.limit]
    print(f"{len(todo)} leads to research ({len(cache)} cached)")
    if args.dry_run:
        for l in todo:
            print(f"   {l['city']:<18} {str(l.get('units_max') or '-'):>4} homes  {l['project_name'][:60]}")
        return
    key = api_key()
    found = 0
    for l in todo:
        try:
            result, usage = research(key, args.model, l)
        except (urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError) as e:
            print(f"   FAILED {l['project_name'][:60]}: {e}")
            continue
        result["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        result["model"] = args.model
        result["usage"] = {k: usage.get(k) for k in ("input_tokens", "output_tokens")}
        result["web_searches"] = usage.get("_searches")
        cache[l["dedupe_key"]] = result
        OUT.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
        found += result["found"]
        print(f"   {(result['developer_name'] or 'not found')[:32]:<33} {l['project_name'][:50]}")
    print(f"developer found for {found} of {len(todo)}")


if __name__ == "__main__":
    main()
