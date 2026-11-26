"""Company contact details for the 5-city pilot leads (data/pilot/leads.json).

The same method as enrich_contacts.py, which only ever ran for the first Cologne list:
  1. Find the developer's official website. If developer research or an earlier run already
     found it, that website is used and no AI call is made. Otherwise OpenAI web search finds it,
     and the parent group when the developer is a project company.
  2. This script opens the website's Impressum / Kontakt pages and copies email, phone and
     managing directors exactly as published, keeping the page as the source. Contact data never
     comes from the model.

One lookup per developer (or parent group), shared by all of its leads. Results from the
Cologne run (data/leads/contacts.json) are reused, not fetched again.

Only leads worth contacting are processed: verdict A, B, C or E with a named developer.
Results are cached in data/pilot/contacts.json; build_pilot_leads.py merges them.

Usage:  python3 radar/enrich_contacts_pilot.py [--city München ...] [--dry-run] [--limit N] [--force]
"""

import argparse
import json
import re
import urllib.error
import urllib.request
from pathlib import Path

from enrich_contacts import LOOKUP_SCHEMA, MODEL, ROLE_MAILBOX, scrape_contacts
from llm_extract import api_key

ROOT = Path(__file__).resolve().parent.parent
LEADS = ROOT / "data" / "pilot" / "leads.json"
OUT = ROOT / "data" / "pilot" / "contacts.json"
COLOGNE = ROOT / "data" / "leads" / "contacts.json"
CONTACT_VERDICTS = ("A", "B", "C", "E")
SKIP_TYPES = ("public body", "church / religious body", "owner-occupier", "association / non-profit")


def company_key(lead):
    """The company we contact: the parent group when known, else the named developer."""
    name = lead.get("developer_group") or lead.get("developer_name") or ""
    return re.sub(r"\s+", " ", name.split(";")[0].split("(")[0]).strip().casefold()   # "alpha Gruppe" = "Alpha Gruppe"


def lookup(key, company, developer, lead):
    prompt = (f"German real-estate project '{lead['project_name']}' in {lead['city']}. The developer is "
              f"'{developer}'{' (group: ' + company + ')' if company != developer else ''}. Find the official website "
              "of this developer and its Impressum and contact pages. If it is a project company (SPV / GmbH & Co. KG), "
              "identify the parent developer group and give that group's website. Only give URLs you found via search.")
    body = json.dumps({
        "model": MODEL, "tools": [{"type": "web_search"}], "input": prompt,
        "text": {"format": {"type": "json_schema", "name": "company_lookup", "schema": LOOKUP_SCHEMA, "strict": True}},
    }).encode()
    req = urllib.request.Request("https://api.openai.com/v1/responses", data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.load(r)
    for item in data.get("output", []):
        if item.get("type") == "message":
            for c in item["content"]:
                if c.get("type") == "output_text":
                    return json.loads(c["text"])
    return None


def contacts_from_site(info):
    found = scrape_contacts([info.get("impressum_url"), info.get("contact_url"), info.get("website")])
    emails = found["emails"]
    role = {e: u for e, u in emails.items() if ROLE_MAILBOX.match(e.split("@")[0])}
    named = {e: u for e, u in emails.items() if e not in role}
    return {
        "status": "ok" if emails or found["phones"] else "no_contact_on_site",
        "parent_company": info.get("parent_company"),
        "website": info.get("website"),
        "note": info.get("note"),
        "contact_email": next(iter(role), None),
        "other_role_emails": list(role)[1:4],
        "named_contacts": list(named)[:4],
        "phone": next(iter(found["phones"]), None),
        "managing_directors": list(found["directors"])[:2],
        "contact_source": (next(iter(role.values()), None) or next(iter(found["phones"].values()), None)
                           or info.get("impressum_url") or info.get("website")),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", nargs="*")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="look up companies again even if cached")
    args = ap.parse_args()

    leads = json.loads(LEADS.read_text())
    cache = json.loads(OUT.read_text()) if OUT.exists() else {}
    cologne = json.loads(COLOGNE.read_text()) if COLOGNE.exists() else {}

    companies = {}   # company -> first lead that needs it
    for l in leads:
        if ((l.get("verdict") or "?")[0] not in CONTACT_VERDICTS or not l.get("developer_name")
                or l.get("developer_type") in SKIP_TYPES or (args.city and l["city"] not in args.city)
                or l.get("contact_email") or l.get("phone")):
            continue
        k = company_key(l)
        if k and (args.force or k not in cache):
            companies.setdefault(k, l)

    reused = 0
    for k, l in list(companies.items()):   # the Cologne run already scraped this developer
        prior = cologne.get(l["developer_name"]) or next((v for n, v in cologne.items() if n.casefold() == k), None)
        if prior and not args.force and (prior.get("contact_email") or prior.get("phone")):
            cache[k] = {**prior, "reused_from": "data/leads/contacts.json"}
            del companies[k]
            reused += 1
    todo = list(companies.items())[: args.limit]
    known_site = sum(1 for _, l in todo if l.get("website"))
    print(f"{len(todo)} companies to look up ({known_site} with a known website, no AI call), "
          f"{reused} reused from the Cologne run, {len(cache)} cached")
    if args.dry_run:
        for k, l in todo:
            print(f"   {l['city']:<18} {(l.get('verdict') or '')[:2]}  {k[:45]:<46} {l.get('website') or '(search)'}")
        return
    OUT.write_text(json.dumps(cache, ensure_ascii=False, indent=1))

    key = None
    for k, l in todo:
        if l.get("website"):
            info = {"website": l["website"], "impressum_url": None, "contact_url": None,
                    "parent_company": l.get("developer_group"), "note": "website from developer research"}
        else:
            key = key or api_key()
            try:
                info = lookup(key, k, l["developer_name"], l)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                print(f"   FAILED lookup {k[:50]}: {e}")
                continue
        if not info or not info.get("website"):
            cache[k] = {"status": "website_not_found", **(info or {})}
        else:
            cache[k] = contacts_from_site(info)
        OUT.write_text(json.dumps(cache, ensure_ascii=False, indent=1))   # save as we go
        c = cache[k]
        print(f"   {c['status']:<18} {k[:40]:<41} {c.get('contact_email') or '-'} | {c.get('phone') or '-'}")

    ok = sum(1 for v in cache.values() if v.get("contact_email") or v.get("phone"))
    print(f"{len(cache)} companies, {ok} with email or phone")


if __name__ == "__main__":
    main()
