"""Find planned new-build projects through news, press releases and developer websites (web search),
for cities whose official sources are closed to crawlers (Frankfurt: frankfurt.de serves a bot check) or
as a second source for any city.

Each search intent asks the model, with web search, for residential / mixed-use projects in the city that
are announced or in planning and not yet sold. Projects come back in extract_pilot.py's format, so the rest
of the pipeline (merge, triage, developer research, marketing check) treats them like any other source.
A project is kept only if at least one of its source URLs is one the search actually returned.

Results: data/pilot/<city>/news_facts.json (one unit per project and source), merged by build_pilot_leads.py.
Cached per city + intent; re-run with --max-age-days to refresh.

Usage:  python3 radar/discover_news.py --city frankfurt [--dry-run] [--model M] [--max-age-days 30]
"""

import argparse
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from check_marketing import norm_url
from extract_pilot import PROJECT
from llm_extract import DEFAULT_MODEL, api_key

ROOT = Path(__file__).resolve().parent.parent
PILOT = ROOT / "data" / "pilot"
CITIES = {c["key"]: c for c in json.loads((ROOT / "config" / "pilot_cities.json").read_text())["cities"]}

INTENTS = {
    "news": "news articles from the last 24 months about new residential or mixed-use building projects "
            "(Neubauprojekt, Wohnquartier, Neubauwohnungen, Projektentwicklung) that are planned or approved",
    "land_deals": "reports of project developers or investors buying land or sites for housing "
                  "(Grundstück erworben, Ankauf, Projektentwickler sichert sich Areal) in the last 24 months",
    "planning": "reports on development plans for housing (Bebauungsplan, Aufstellungsbeschluss, Offenlage, "
                "Satzungsbeschluss, städtebaulicher Vertrag) decided or published in the last 24 months",
    "developers": "project pages and press releases of developers announcing upcoming residential projects "
                  "(in Planung, demnächst, coming soon, Vertriebsstart geplant) in the city",
}

ITEM = json.loads(json.dumps(PROJECT))
ITEM["properties"]["source_urls"] = {"type": "array", "items": {"type": "string"},
                                     "description": "URLs your search returned that describe this project"}
ITEM["required"] = list(ITEM["required"]) + ["source_urls"]
SCHEMA = {"type": "object", "properties": {"projects": {"type": "array", "items": ITEM}},
          "required": ["projects"], "additionalProperties": False}


def prompt(city, intent):
    return (
        f"City: {city['city']}, {city['state']}, Germany. Search for {INTENTS[intent]} in {city['city']}. "
        "List each distinct project once (up to 20), preferring sizeable private projects (20+ homes). Leave out "
        "projects that are completed, already sold out, schools, public buildings, pure office or logistics "
        "parks, and projects of housing cooperatives or the city's own housing company. "
        "For each project give the facts the sources state (developer, address or area, homes, stage, dates); "
        "unknown values are null, never guessed. Every evidence quote must come from a page your search returned, "
        "and source_urls must be URLs exactly as your search returned them. Do not invent or construct URLs."
    )


def search(key, model, city, intent):
    body = json.dumps({
        "model": model, "tools": [{"type": "web_search"}], "input": prompt(city, intent),
        "include": ["web_search_call.action.sources"], "max_output_tokens": 32000,   # 20 projects with quotes
        "text": {"format": {"type": "json_schema", "name": "projects", "schema": SCHEMA, "strict": True}},
    }).encode()
    req = urllib.request.Request("https://api.openai.com/v1/responses", data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.load(r)
    returned = set()
    for item in data.get("output", []):
        if item.get("type") == "web_search_call":
            for src in (item.get("action") or {}).get("sources") or []:
                returned.add(norm_url(src.get("url")))
        if item.get("type") == "message":
            for c in item["content"]:
                for a in c.get("annotations") or []:
                    if a.get("type") == "url_citation":
                        returned.add(norm_url(a.get("url")))
    returned.discard("")
    text = next(c["text"] for item in data.get("output", []) if item.get("type") == "message"
                for c in item["content"] if c.get("type") == "output_text")
    usage = data.get("usage", {})
    usage["searches"] = sum(1 for item in data.get("output", []) if item.get("type") == "web_search_call")
    return json.loads(text)["projects"], returned, usage


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", nargs="+", required=True, help="city keys from config/pilot_cities.json")
    ap.add_argument("--intent", nargs="*", default=list(INTENTS), choices=list(INTENTS))
    ap.add_argument("--model", default=os.environ.get("OPENAI_MODEL", DEFAULT_MODEL))
    ap.add_argument("--max-age-days", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    key = None if args.dry_run else api_key()
    stale = datetime.now(timezone.utc) - timedelta(days=args.max_age_days)
    for ck in args.city:
        city = CITIES[ck]
        out = PILOT / ck / "news_facts.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        facts = json.loads(out.read_text()) if out.exists() else {}
        runs = facts.pop("_runs", {})
        todo = [i for i in args.intent if i not in runs or datetime.fromisoformat(runs[i]["at"]) < stale]
        print(f"{city['city']}: {len(todo)} searches to run ({', '.join(todo) or 'all cached'})")
        if args.dry_run or not todo:
            continue
        for intent in todo:
            try:
                projects, returned, usage = search(key, args.model, city, intent)
            except (urllib.error.URLError, TimeoutError, StopIteration, json.JSONDecodeError) as e:
                print(f"   FAILED {intent}: {e}")
                continue
            kept = dropped = 0
            for p in projects:
                verified = [u for u in (p.pop("source_urls", None) or []) if norm_url(u) in returned]
                if not verified:
                    dropped += 1
                    continue
                kept += 1
                unit = f"news:{intent}:{verified[0]}"
                facts[unit] = {"_model": args.model, "_intent": intent, "source_url": verified[0],
                               "source_title": f"web search ({intent})", "other_sources": verified[1:],
                               "projects": [p]}
            runs[intent] = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kept": kept,
                            "dropped_unverified": dropped, "search_sources": len(returned),
                            "input_tokens": usage.get("input_tokens"), "searches": usage.get("searches")}
            out.write_text(json.dumps({"_runs": runs, **facts}, ensure_ascii=False, indent=1))
            print(f"   {intent:<11} {kept} projects kept, {dropped} without a verified source")


if __name__ == "__main__":
    main()
