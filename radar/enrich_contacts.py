"""Company contact details for leads with a named developer.

1. OpenAI web search finds the developer's official website. For project
   companies (SPVs such as "PE Lerchenweg GmbH & Co. KG") it identifies the
   parent developer first.
2. This script itself opens the website's Impressum / Kontakt pages and copies
   email, phone and managing directors exactly as published there. Contact data
   never comes from the model, and every value keeps its source URL.

Only company-published business contacts are collected. Role addresses
(info@, vertrieb@ ...) go in contact_email; addresses of named people that the
company publishes on these pages go in named_contacts.

Usage:  python3 radar/enrich_contacts.py [--force]
Output: data/leads/contacts.json (keyed by developer name); build_leads.py merges it
"""

import argparse
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from crawl_koeln_index import fetch, links_in, strip_tags
from llm_extract import api_key

DATA = Path(__file__).resolve().parent.parent / "data"
OUT = DATA / "leads" / "contacts.json"
MODEL = "gpt-5.4-mini"

LOOKUP_SCHEMA = {
    "type": "object",
    "properties": {
        "parent_company": {"type": ["string", "null"],
                           "description": "The developer group behind a project company, if different"},
        "website": {"type": ["string", "null"], "description": "Official homepage URL"},
        "impressum_url": {"type": ["string", "null"]},
        "contact_url": {"type": ["string", "null"]},
        "is_real_estate_developer": {"type": "boolean"},
        "note": {"type": ["string", "null"], "description": "One short sentence on who the company is"},
    },
    "required": ["parent_company", "website", "impressum_url", "contact_url",
                 "is_real_estate_developer", "note"],
    "additionalProperties": False,
}

ROLE_MAILBOX = re.compile(r"^(info|kontakt|contact|office|mail|post|service|vertrieb|sales|marketing|"
                          r"presse|press|empfang|zentrale|anfrage|anfragen|projekt|projekte|immobilien|"
                          r"wohnen|vermietung|koeln|cologne|hello|hallo|team|welcome|nrw)\b", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}", re.I)
PHONE = re.compile(r"(?:Tel(?:efon)?\.?|Fon|Phone|T)\s*[:.]?\s*((?:\+49|0)[\d\s/().-]{6,20}\d)")
DIRECTORS = re.compile(r"(?:Geschäftsführ(?:er|erin|ung)|Vorstand|Vertretungsberechtigt\w*|"
                       r"Vertreten durch)[^:\n]{0,40}:?\s*([^\n]{5,160})")
PAGE_LINK = re.compile(r"impressum|imprint|kontakt|contact|legal", re.I)


def lookup(key, developer, project):
    """Ask the model (with web search) for the official site. Returns dict or None."""
    prompt = (f"German real-estate project '{project}' in Köln. The developer named in the city's "
              f"planning documents is '{developer}'. Find the official website of this developer. "
              "If it is a project company (SPV / GmbH & Co. KG), identify the parent developer group "
              "and give that group's website. Only give URLs you found via search.")
    body = json.dumps({
        "model": MODEL, "tools": [{"type": "web_search"}], "input": prompt,
        "text": {"format": {"type": "json_schema", "name": "company_lookup",
                            "schema": LOOKUP_SCHEMA, "strict": True}},
    }).encode()
    req = urllib.request.Request("https://api.openai.com/v1/responses", data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.load(r)
    except (urllib.error.URLError, TimeoutError) as e:
        print(f"  lookup failed: {e}")
        return None
    for item in data.get("output", []):
        if item.get("type") == "message":
            for c in item["content"]:
                if c.get("type") == "output_text":
                    return json.loads(c["text"])
    return None


def deobfuscate(text):
    return re.sub(r"\s*[\[(]\s*(?:at|ät)\s*[\])]\s*", "@", re.sub(r"\s*[\[(]\s*(?:dot|punkt)\s*[\])]\s*", ".", text))


def scrape_contacts(urls):
    """Emails, phones and directors from the company's own pages."""
    found = {"emails": {}, "phones": {}, "directors": {}}
    pages, seen = list(dict.fromkeys(u for u in urls if u)), set()
    while pages and len(seen) < 5:
        url = pages.pop(0)
        if url in seen:
            continue
        seen.add(url)
        page = fetch(url, retries=1)
        if not page:
            continue
        mailto = [html.unescape(m) for m in re.findall(r'mailto:([^"\'?>\s]+)', page)]
        text = deobfuscate(strip_tags(page))
        for e in mailto + EMAIL.findall(text):
            e = e.strip(".").lower()
            if not re.search(r"\.(png|jpe?g|gif|svg|webp)$|example|sentry|wixpress|domain\.", e):
                found["emails"].setdefault(e, url)
        for m in PHONE.finditer(text):
            found["phones"].setdefault(re.sub(r"\s+", " ", m.group(1)).strip(), url)
        for m in DIRECTORS.finditer(text):
            found["directors"].setdefault(m.group(1).strip(" ,;"), url)
        if len(seen) == 1:  # from the homepage, follow Impressum / Kontakt links
            for href, label in links_in(page):
                if href and not href.startswith(("mailto:", "tel:", "#")) and PAGE_LINK.search(href + " " + (label or "")):
                    pages.append(urllib.parse.urljoin(url, html.unescape(href)))
    return found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    leads = json.loads((DATA / "leads" / "leads.json").read_text())
    cache = json.loads(OUT.read_text()) if OUT.exists() else {}
    key = api_key()

    for lead in leads:
        dev = lead.get("developer_name")
        if not dev or (dev in cache and not args.force):
            continue
        print(f"{dev[:60]}  ({lead['project_name'][:40]})")
        info = lookup(key, dev, lead["project_name"])
        if not info or not info.get("website"):
            cache[dev] = {"status": "website_not_found", **(info or {})}
            OUT.write_text(json.dumps(cache, ensure_ascii=False, indent=2))
            continue
        found = scrape_contacts([info["impressum_url"], info["contact_url"], info["website"]])
        emails = found["emails"]
        role = {e: u for e, u in emails.items() if ROLE_MAILBOX.match(e.split("@")[0])}
        named = {e: u for e, u in emails.items() if e not in role}
        cache[dev] = {
            "status": "ok" if emails or found["phones"] else "no_contact_on_site",
            "parent_company": info["parent_company"],
            "website": info["website"],
            "is_real_estate_developer": info["is_real_estate_developer"],
            "note": info["note"],
            "contact_email": next(iter(role), None),
            "other_role_emails": list(role)[1:4],
            "named_contacts": list(named)[:4],
            "phone": next(iter(found["phones"]), None),
            "managing_directors": list(found["directors"])[:2],
            "contact_source": (next(iter(role.values()), None) or next(iter(found["phones"].values()), None)
                               or info["impressum_url"] or info["website"]),
        }
        OUT.write_text(json.dumps(cache, ensure_ascii=False, indent=2))  # save as we go
        c = cache[dev]
        print(f"   -> {c['website']} | {c['contact_email']} | {c['phone']}")

    ok = sum(1 for v in cache.values() if v.get("contact_email") or v.get("phone"))
    print(f"{len(cache)} developers, {ok} with email or phone")


if __name__ == "__main__":
    main()
