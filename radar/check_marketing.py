"""Marketing-status check: the separate enrichment step Takoua asked for (planning documents never say
whether a project is already on the market).

For each lead in data/pilot/leads.json that is worth checking (verdict A, B, C or E with a named developer),
ask the model, with web search, whether the project is already marketed: listings on the property portals
in config/portals.json for the lead's country (ImmoScout24, Immowelt, Kleinanzeigen, Ohne-Makler,
Wohnungsbörse, Sparkassen-Immobilien, NeubauKompass for DE; willhaben and ImmoScout24 for AT; Homegate and
ImmoScout24 for CH), or a project / developer website with a sales or letting page. It also returns tenure
(sale / rental) and the project website when found. Only URLs the search returned are kept, each with a
short snippet. A cached result is checked again when it is older than --max-age-days or was made with a
smaller portal list.

Evidence rules (Takoua: double-check marketing status before delivery):
  - a finding is kept only if its URL is one the web search actually returned (web_search_call sources or a
    url_citation); anything else moves to "unverified_findings"
  - portals with no result for the project go to "no_result_channels", not into the findings
  - 'teaser', 'marketing live' or 'sold / let out' without a verified finding becomes 'unknown'
  - a status that differs from the previous check, or a new 'marketing live' / 'sold / let out', is checked a
    second time; it is only accepted when both checks agree, otherwise the previous status stays and the lead
    is marked "status_disputed" for a human look

--direct re-opens the portal listing URLs the search returned, for portals with "direct": {"enabled": true}
in config/portals.json, to confirm they are still online. It obeys robots.txt, waits between requests and
stops at any bot challenge; it never works around one.

Results are cached in data/pilot/marketing.json by lead key; build_pilot_leads.py merges them.
A result older than --max-age-days is checked again.

Usage:  python3 radar/check_marketing.py [--city koeln ...] [--dry-run] [--limit N] [--model M] [--max-age-days 30]
                                         [--keep-old-portals] [--direct] [--keys-file keys.json]
"""

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.request
import urllib.parse
import urllib.robotparser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from llm_extract import DEFAULT_MODEL, api_key

ROOT = Path(__file__).resolve().parent.parent
LEADS = ROOT / "data" / "pilot" / "leads.json"
OUT = ROOT / "data" / "pilot" / "marketing.json"
CHECK_VERDICTS = ("A", "B", "C", "L", "E")
PORTAL_CONFIG = json.loads((ROOT / "config" / "portals.json").read_text())
OTHER_CHANNELS = ["developer website", "project website", "news", "other portal"]


def portals_for(lead):
    country = lead.get("country_code") or "DE"
    return [p for p in PORTAL_CONFIG["portals"] if p["country"] == country]


def schema_for(portals):
    s = json.loads(json.dumps(SCHEMA))
    s["properties"]["findings"]["items"]["properties"]["channel"]["enum"] = [p["id"] for p in portals] + OTHER_CHANNELS
    s["properties"]["no_result_channels"]["items"]["enum"] = [p["id"] for p in portals] + OTHER_CHANNELS
    return s


SCHEMA = {
    "type": "object",
    "properties": {
        "marketing_status": {"type": "string", "enum": [
            "not marketed", "teaser / coming soon", "marketing live", "sold / let out", "cancelled / failed",
            "unknown"]},
        "tenure": {"type": "string", "enum": ["for sale", "rental", "mixed sale/rental", "unknown"]},
        "project_website": {"type": ["string", "null"]},
        "marketing_agency": {"type": ["string", "null"], "description": "broker or marketing agency named on listings"},
        "has_renders": {"type": ["boolean", "null"]},
        "has_3d_tour": {"type": ["boolean", "null"]},
        "has_flatfinder": {"type": ["boolean", "null"]},
        "findings": {"type": "array", "items": {
            "type": "object",
            "properties": {"channel": {"type": "string", "enum": OTHER_CHANNELS},
                "url": {"type": "string"}, "snippet": {"type": "string"}},
            "required": ["channel", "url", "snippet"], "additionalProperties": False}},
        "no_result_channels": {"type": "array", "items": {"type": "string", "enum": OTHER_CHANNELS},
                               "description": "channels you searched that had nothing about this project"},
        "note": {"type": "string"},
    },
    "required": ["marketing_status", "tenure", "project_website", "marketing_agency", "has_renders",
                 "has_3d_tour", "has_flatfinder", "findings", "no_result_channels", "note"],
    "additionalProperties": False,
}


def prompt(lead, portals):
    dev = lead.get("developer_group") or lead.get("developer_name") or "unknown developer"
    country = {"DE": "Germany", "AT": "Austria", "CH": "Switzerland"}.get(lead.get("country_code") or "DE", "Germany")
    portal_list = "; ".join(f"{p['name']} ({p['domain']}, channel '{p['id']}')" for p in portals)
    return (
        f"New-build real-estate project in {lead['city']}, {country}: '{lead['project_name']}'"
        f"{' at ' + lead['address'] if lead.get('address') else ''}. Developer: {dev}. "
        f"{'Planned homes: ' + str(lead.get('units_max')) + '. ' if lead.get('units_max') else ''}"
        f"Search whether this project is already being marketed. Check each of these property portals: {portal_list}. "
        "Also look for a project website and a sales / letting page on the developer's website. "
        "Status definitions: 'marketing live' = homes are offered now (listings, prices, a sales or letting start, "
        "available units); 'teaser / coming soon' = a project page or announcement exists but nothing is on offer yet "
        "(in planning, register your interest, coming soon); 'sold / let out' = sold out or fully let; "
        "'not marketed' = you searched the portals for this project and found nothing (a city or news page cannot "
        "show this); 'cancelled / failed' = a source says the project was stopped or failed; 'unknown' = you could not tell. "
        "Say whether homes are for sale or for rent if a source says so. Note whether the "
        "project's marketing uses renderings, a 3D tour or an interactive flat finder (null if not seen). "
        "Findings are only pages about THIS project (a listing, project page or article that names it), each with a "
        "URL exactly as your search returned it and a short quote. Never build a URL yourself (no portal search URLs, "
        "no homepages). List every channel where you found nothing about the project in no_result_channels instead "
        "of as a finding. Do not confuse it with other projects by the same developer or on the same street: a "
        "listing of an existing flat at the same address is not this project. A project page that only shows "
        "visuals, plans or 'register your interest' is 'teaser / coming soon', not 'marketing live'."
    )


def norm_url(u):
    u = urllib.parse.unquote((u or "").strip().lower())
    u = re.sub(r"^https?://(www\.)?", "", u).split("#")[0]
    u = re.sub(r"[?&](utm_[a-z]+|ref|source)=[^&]*", "", u)
    return u.rstrip("/?&")


def check(key, model, lead, portals):
    body = json.dumps({
        "model": model, "tools": [{"type": "web_search"}], "input": prompt(lead, portals),
        "include": ["web_search_call.action.sources"],
        "text": {"format": {"type": "json_schema", "name": "marketing_check", "schema": schema_for(portals),
                            "strict": True}},
    }).encode()
    req = urllib.request.Request("https://api.openai.com/v1/responses", data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=240) as r:
        data = json.load(r)
    usage = data.get("usage", {})
    usage["_searches"] = sum(1 for item in data.get("output", []) if item.get("type") == "web_search_call")
    returned = set()   # every URL the search tool actually returned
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
    for item in data.get("output", []):
        if item.get("type") == "message":
            for c in item["content"]:
                if c.get("type") == "output_text":
                    return verify_findings(json.loads(c["text"]), returned), usage
    raise RuntimeError("no answer in response")


SALES_CHANNELS = {"developer website", "project website"}   # plus the country's portals; news / "other" never prove sales


def apply_status_rules(result, portal_ids):
    """Takoua's proof rules (review of 10 Nov). Works on fresh and cached results, changes only the status.
    - 'not marketed' only when every portal for the country was searched without a result
    - 'marketing live' / 'sold / let out' / 'teaser' need a portal, developer or project page, not news or a city page
    - 'cancelled / failed' needs a source (any channel)"""
    status = result.get("marketing_status")
    findings = result.get("findings") or []
    channels = {f["channel"] for f in findings}
    sales = channels & (SALES_CHANNELS | set(portal_ids))
    reason = None
    if status == "not marketed" and not set(portal_ids) <= set(result.get("no_result_channels") or []):
        reason = "'not marketed' needs a project-specific search on every portal"
    elif status in ("marketing live", "sold / let out", "teaser / coming soon") and not sales:
        reason = f"'{status}' needs a listing, developer or project page as proof"
    elif status == "cancelled / failed" and not findings:
        reason = "'cancelled / failed' needs a source"
    if reason:
        result["rule_applied"] = f"{status} -> unknown: {reason}"
        result["marketing_status"] = "unknown"
    return result


def verify_findings(result, returned):
    """Keep only findings whose URL the search returned; a positive status needs at least one."""
    result["search_sources"] = len(returned)
    if not returned:   # the API sent no source list: can't verify, keep as is but say so
        result["evidence_check"] = "not verifiable (no source list returned)"
        return result
    kept, dropped = [], []
    for f in result["findings"]:
        (kept if norm_url(f["url"]) in returned else dropped).append(f)
    result["findings"], result["unverified_findings"] = kept, dropped
    result["evidence_check"] = f"{len(kept)} verified, {len(dropped)} unverified"
    if result["marketing_status"] in ("teaser / coming soon", "marketing live", "sold / let out") and not kept:
        result["note"] = f"status '{result['marketing_status']}' had no verified source; set to unknown. " + result["note"]
        result["marketing_status"] = "unknown"
    return result


CHALLENGE = re.compile(r"captcha|just a moment|ich bin kein roboter|access denied|cf-chl|px-captcha", re.I)
GONE = re.compile(r"nicht mehr verfügbar|nicht mehr online|deaktiviert|wurde entfernt|no longer available", re.I)
_robots = {}


def direct_check(url, portal):
    """Re-open one listing URL the search returned. Returns live / gone / blocked / robots disallow / error."""
    host = urlparse(url).netloc
    ua = PORTAL_CONFIG["direct_user_agent"]
    if host not in _robots:
        rp = urllib.robotparser.RobotFileParser(f"https://{host}/robots.txt")
        try:
            rp.read()
        except (urllib.error.URLError, TimeoutError):
            rp = None
        _robots[host] = rp
    if _robots[host] is None or not _robots[host].can_fetch(ua, url):
        return "robots disallow"
    time.sleep(PORTAL_CONFIG.get("direct_delay_seconds", 5))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": ua}), timeout=30) as r:
            html = r.read(400_000).decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return "gone" if e.code in (404, 410) else "blocked" if e.code in (401, 403, 429) else f"error {e.code}"
    except (urllib.error.URLError, TimeoutError) as e:
        return f"error {e}"
    if CHALLENGE.search(html):
        return "blocked"
    return "gone" if GONE.search(html) else "live"


def verify_direct(result, portals):
    enabled = {p["id"]: p for p in portals if p.get("direct", {}).get("enabled")}
    for f in result["findings"]:
        portal = enabled.get(f["channel"])
        if not portal or portal["domain"] not in urlparse(f["url"]).netloc:
            continue
        f["direct_check"] = direct_check(f["url"], portal)
        f["direct_checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if f["direct_check"] == "blocked":
            portal["direct"]["enabled"] = False   # stop for this portal for the rest of the run
            print(f"      {portal['name']}: bot challenge or 403, direct checks stopped for this run")


def api_status(portals):
    """Portals with an official API: report whether credentials exist. No API adapter is built yet."""
    for p in portals:
        api = p.get("api")
        if api:
            have = all(os.environ.get(v) for v in api["env"])
            print(f"   {p['name']} API: " + ("credentials found, but the API adapter isn't built yet; using search"
                                             if have else f"{api['status']} ({', '.join(api['env'])} not set); using search"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", nargs="*", help="city names, e.g. Köln Darmstadt")
    ap.add_argument("--model", default=os.environ.get("OPENAI_MODEL", DEFAULT_MODEL))
    ap.add_argument("--limit", type=int)
    ap.add_argument("--max-age-days", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep-old-portals", action="store_true",
                    help="don't re-check results made with an older, shorter portal list")
    ap.add_argument("--keys-file", help="JSON list of lead dedupe_keys to re-check now, whatever their age")
    ap.add_argument("--direct", action="store_true",
                    help="re-open portal listing URLs for portals with direct.enabled in config/portals.json")
    args = ap.parse_args()

    if not LEADS.exists():
        raise SystemExit("data/pilot/leads.json not found: run radar/build_pilot_leads.py first")
    leads = json.loads(LEADS.read_text())
    cache = json.loads(OUT.read_text()) if OUT.exists() else {}
    stale = datetime.now(timezone.utc) - timedelta(days=args.max_age_days)
    def outdated(l):
        c = cache.get(l["dedupe_key"])
        if c is None or datetime.fromisoformat(c["checked_at"]) < stale:
            return True
        return not args.keep_old_portals and set(c.get("portals_checked") or []) < {p["id"] for p in portals_for(l)}

    if args.keys_file:
        keys = set(json.loads(Path(args.keys_file).read_text()))
        todo = [l for l in leads if l["dedupe_key"] in keys][: args.limit]
    else:
        todo = [l for l in leads
                if (l.get("verdict") or "?")[0] in CHECK_VERDICTS and (l.get("developer_name") or l.get("developer_group"))
                and (not args.city or l["city"] in args.city) and outdated(l)][: args.limit]
    countries = sorted({l.get("country_code") or "DE" for l in todo})
    print(f"{len(todo)} leads to check ({len(cache)} cached); portals: "
          + "; ".join(f"{c}: " + ", ".join(p["name"] for p in PORTAL_CONFIG["portals"] if p["country"] == c)
                      for c in countries))
    api_status([p for c in countries for p in PORTAL_CONFIG["portals"] if p["country"] == c])
    if args.dry_run:
        for l in todo:
            print(f"   {l['city']:<18} {l['verdict'][:2]}  {l['project_name'][:60]}")
        return
    key = api_key()
    for l in todo:
        try:
            portals = portals_for(l)
            result, usage = check(key, args.model, l, portals)
            previous = cache.get(l["dedupe_key"])
            prev_status = (previous or {}).get("marketing_status")
            new_status = result["marketing_status"]
            if (prev_status and prev_status != "unknown" and new_status != prev_status) or \
                    (not prev_status and new_status in ("marketing live", "sold / let out")):
                second, usage2 = check(key, args.model, l, portals)   # double-check before changing a lead
                for k in ("input_tokens", "output_tokens", "_searches"):
                    usage[k] = (usage.get(k) or 0) + (usage2.get(k) or 0)
                if second["marketing_status"] == new_status:
                    result["second_check"] = "confirmed"
                    result["findings"] += [f for f in second["findings"]
                                           if norm_url(f["url"]) not in {norm_url(x["url"]) for x in result["findings"]}]
                elif prev_status:
                    result = {**previous, "status_disputed": {"previous": prev_status, "check_1": new_status,
                                                              "check_2": second["marketing_status"]},
                              "note": f"checks disagree ({new_status} vs {second['marketing_status']}); kept "
                                      f"{prev_status}. " + previous.get("note", "")}
                else:
                    result["status_disputed"] = {"check_1": new_status, "check_2": second["marketing_status"]}
                    result["marketing_status"] = "unknown"
            if args.direct:
                verify_direct(result, portals)
        except (urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError) as e:
            print(f"   FAILED {l['project_name'][:60]}: {e}")
            continue
        result["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        result["model"] = args.model
        result["portals_checked"] = [p["id"] for p in portals]
        result["usage"] = {k: usage.get(k) for k in ("input_tokens", "output_tokens")}
        result["web_searches"] = usage.get("_searches")
        cache[l["dedupe_key"]] = result
        OUT.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
        flag = (" (disputed)" if result.get("status_disputed") else
                " (confirmed twice)" if result.get("second_check") else "")
        print(f"   {result['marketing_status']:<22} {l['project_name'][:50]}  [{result.get('evidence_check', '')}]{flag}")


if __name__ == "__main__":
    main()
