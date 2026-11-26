"""Build the 5-city pilot lead set for the Supabase `leads` table.

  Köln                   data/leads/leads.csv with Takoua's verdicts (verdict_by = takoua)
  Frankfurt, Darmstadt,  data/pilot/<city>/facts.json from extract_pilot.py, triaged by
  München, Nürnberg      classify.py with her criteria (verdict_by = classifier)
  all                    marketing results from data/pilot/marketing.json (check_marketing.py)

Every lead gets enrichment_needs: the fields still missing before it can be A or B.
The examples Takoua tested by hand (config/pilot_cities.json "expected") are checked: a follow-up
scrape should find them.

Usage:  python3 radar/build_pilot_leads.py
Output: data/pilot/leads.json, data/pilot/leads.csv, data/pilot/enrichment_todo.csv,
        data/pilot/coverage_report.md, db/seed_pilot_leads.sql (nothing is applied)
"""

import csv
import json
import re
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from check_marketing import apply_status_rules, portals_for
from classify import V as VERDICTS, classify
from review_feedback import load as load_review
from build_leads import PLACEHOLDER
from seed_db import cologne_leads, norm, write_sql

ROOT = Path(__file__).resolve().parent.parent
PILOT = ROOT / "data" / "pilot"
CITIES = json.loads((ROOT / "config" / "pilot_cities.json").read_text())["cities"]
PIPELINE = "pilot 5 cities"
MARKETING = PILOT / "marketing.json"
DEVELOPERS = PILOT / "developers.json"
CONTACTS = PILOT / "contacts.json"
CSV_FIELDS = ["city", "verdict", "verdict_by", "project_name", "developer_name", "developer_type", "project_type",
              "units_min", "units_max", "tenure", "project_stage", "marketing_status", "drop_code",
              "exclusion_treatment", "why", "enrichment_needs", "takoua_review", "takoua_feedback", "review_flags",
              "stale", "marketing_disputed", "marketing_rule", "duplicate_of", "same_developer_leads", "source_url"]


def from_facts(city, facts):
    """One lead per project, merged across documents by planning reference or normalised name."""
    leads, by_name = {}, {}
    for unit in facts.values():
        for p in unit["projects"]:
            if not p.get("project_name"):
                continue
            for k, v in list(p.items()):   # "null", "nicht bekannt" etc. are not values
                if isinstance(v, str) and PLACEHOLDER.match(v.strip()):
                    p[k] = None
            ident = norm(p["planning_reference"] or "") or norm(p["project_name"])
            key = f"{PIPELINE}|{city['country_code']}|{city['city']}|{ident}"
            # the same project under another title ("Projekt Marienplatz" / "Marienplatz", M 34): merge
            name_key = re.sub(r"^(projekt|bebauungsplan|vorhabenbezogener bebauungsplan|quartier|neubau) ", "", norm(p["project_name"]))
            name_key = re.sub(r" (in|am|an der) .*$", "", name_key)
            if key not in leads and name_key in by_name:
                key = by_name[name_key]
            by_name.setdefault(name_key, key)
            lead = leads.get(key)
            evidence = [f"{e['field']}: „{e['quote']}“ ({e['where']})" for e in p["evidence"]]
            if lead is None:
                lead = leads[key] = {
                    "dedupe_key": key, "pipeline": PIPELINE, "import_run": f"{date.today()} extract_pilot",
                    "raw": p, "country_code": city["country_code"], "state": city["state"], "city": city["city"],
                    "district": p["district"], "address": p["address"], "planning_reference": p["planning_reference"],
                    "project_name": p["project_name"], "project_type": p["project_type"], "tenure": p["tenure"],
                    "is_subsidised": p["is_subsidised"], "units_min": p["units_min"], "units_max": p["units_max"],
                    "units_are_rooms": bool(p["units_are_rooms"]), "floor_area_m2": p["floor_area_m2"],
                    "planning_stage_raw": p["planning_stage"], "developer_name": p["developer_name"],
                    "landowner_name": p["landowner_name"], "architect_name": p["architect_name"],
                    "source_url": unit["source_url"], "source_title": unit["source_title"], "other_sources": [],
                    "_evidence": evidence, "_text": " ".join(filter(None, [
                        p["project_name"], p["project_type"], p["planning_stage"], p["construction_status"],
                        p["marketing_mentioned"], "öffentlich gefördert" if p["is_subsidised"] else "",
                        "städtisches Grundstück" if p["publicly_owned_land"] else ""] + [e["quote"] for e in p["evidence"]])),
                    "_dates": [d["date"] for d in p["key_dates"]],
                }
            else:   # same project in another document: fill gaps, keep every source
                for k in ("developer_name", "landowner_name", "architect_name", "address", "district",
                          "units_min", "units_max", "floor_area_m2", "planning_stage_raw"):
                    if not lead.get(k) and p.get(k):
                        lead[k] = p[k]
                if lead["tenure"] == "unknown":
                    lead["tenure"] = p["tenure"]
                if unit["source_url"] != lead["source_url"] and unit["source_url"] not in lead["other_sources"]:
                    lead["other_sources"].append(unit["source_url"])
                lead["_evidence"] += evidence
                lead["_text"] += " " + " ".join(e["quote"] for e in p["evidence"])
                lead["_dates"] += [d["date"] for d in p["key_dates"]]
    for lead in leads.values():
        dates = []
        for d in lead.pop("_dates"):
            try:   # the model sometimes returns impossible dates such as 2026-02-29
                dates.append(date.fromisoformat(d[:10]).isoformat())
            except ValueError:
                pass
        lead["last_activity_date"] = max(dates) if dates else None
        lead["evidence"] = " || ".join(lead.pop("_evidence"))
    return list(leads.values())


def apply_marketing(lead, m):
    m = apply_status_rules(dict(m), [p["id"] for p in portals_for(lead)])
    if m["marketing_status"] == "cancelled / failed":   # Takoua: a failed project is D7, not "sold / let out"
        lead["drop_code"] = "D7"
        lead["data_issues"] = "; ".join(filter(None, [lead.get("data_issues"), "marketing check: project cancelled / failed"]))
        m["marketing_status"] = "unknown"
    lead["marketing_rule"] = m.get("rule_applied")
    lead["marketing_disputed"] = bool(m.get("status_disputed"))
    lead["marketing_status"] = m["marketing_status"]
    lead["marketing_checked_at"] = m["checked_at"]
    lead["marketing_url"] = next((f["url"] for f in m["findings"] if f["channel"] not in ("news",)), None)
    lead["project_website"] = m["project_website"]
    if lead.get("tenure", "unknown") == "unknown":
        lead["tenure"] = m["tenure"]


BAD_CONTACT_SOURCE = re.compile(r"jobs?\.|karriere|career|datenschutz|privacy|kundenservice|service-center|/fonds", re.I)
BAD_EMAIL = re.compile(r"^(datenschutz|privacy|presse|press|jobs?|karriere|bewerbung|kundenservice|service|noreply)@", re.I)
MENU_TEXT = re.compile(r"Karriere|Firmengeschichte|Impressum|Datenschutz|Kontakt|Login|Men[uü]|/in:|Unternehmen$|Über uns", re.I)


def clean_contacts(lead):
    """Takoua's data issues: scraped menu text as directors, jobs pages or fund service desks as contact source,
    role mailboxes that are not sales contacts. Bad values are moved into data_issues, not silently dropped."""
    issues = []
    md = lead.get("managing_directors") or ""
    if md:   # keep name lists, drop menu text and news sentences segment by segment
        keep, dropped = [], []
        for seg in (x.strip() for x in md.split(";")):
            if not seg or seg in keep:
                continue
            (dropped if MENU_TEXT.search(seg) or re.search(r"[a-zäöü]{3,}\. [A-ZÄÖÜ]|[a-zäöü]{4,} [a-zäöü]{4,} [a-zäöü]{4,}", seg) else keep).append(seg)
        if dropped:
            issues.append(f"managing_directors contained scraped page text: {'; '.join(dropped)[:70]}")
        lead["managing_directors"] = "; ".join(keep) or None
    src = lead.get("contact_source") or ""
    if src and BAD_CONTACT_SOURCE.search(src):
        issues.append(f"contact came from a non-sales page: {src[:80]}")
        lead["contact_source"] = None
        lead["contact_email"], lead["phone"] = None, None
    email = lead.get("contact_email") or ""
    if email and (BAD_EMAIL.match(email) or email.count("@") != 1):
        issues.append(f"contact email is a role mailbox, not a sales contact: {email}")
        lead["contact_email"] = None
    if issues:
        lead["data_issues"] = "; ".join(filter(None, [lead.get("data_issues")] + issues))


def apply_contact(lead, contacts):
    """Fill company contact details from enrich_contacts_pilot.py (one entry per developer or group)."""
    if lead.get("contact_email") or lead.get("phone"):
        return
    from enrich_contacts_pilot import company_key
    c = contacts.get(company_key(lead))
    if not c or not (c.get("contact_email") or c.get("phone")):
        return
    lead["contact_email"] = c.get("contact_email")
    lead["phone"] = c.get("phone")
    lead["website"] = lead.get("website") or c.get("website")
    dirs = c.get("managing_directors") or []
    lead["managing_directors"] = lead.get("managing_directors") or ("; ".join(dirs) if isinstance(dirs, list) else dirs) or None
    lead["contact_source"] = c.get("contact_source")
    if not lead.get("developer_group") and c.get("parent_company"):
        lead["developer_group"] = c["parent_company"]


def apply_developer(lead, r):
    """Merge a developer-research result; only accepted when the model found a source."""
    if not r.get("found") or not r.get("developer_name"):
        lead["data_issues"] = "; ".join(filter(None, [lead.get("data_issues"), "developer research: nothing reliable found"]))
        return
    lead["developer_name"] = r["developer_name"]
    lead["developer_group"] = r.get("developer_group") or lead.get("developer_group")
    if r.get("developer_type") not in (None, "unknown"):
        lead["_researched_type"] = r["developer_type"]
    lead["website"] = r.get("website") or lead.get("website")
    lead["project_website"] = r.get("project_website") or lead.get("project_website")
    lead["architect_name"] = lead.get("architect_name") or r.get("architect_name")
    if lead.get("tenure", "unknown") == "unknown":
        lead["tenure"] = r["tenure"]
    quotes = " || ".join(f"developer_name: „{x['quote']}“ ({x['url']})" for x in r["sources"])
    lead["evidence"] = " || ".join(filter(None, [lead.get("evidence"), quotes]))
    lead["other_sources"] = list(dict.fromkeys((lead.get("other_sources") or []) + [x["url"] for x in r["sources"]]))
    lead["contact_source"] = lead.get("contact_source") or "developer research (web search)"


def triage(lead, text, keep_verdict):
    clean_contacts(lead)
    c = classify(lead, text)
    lead["enrichment_needs"] = c["needs"]
    for k in ("developer_type", "public_involvement", "exclusion_treatment", "type_priority", "size_priority",
              "project_stage", "next_recheck_at", "stale"):
        if c.get(k) is not None and (not keep_verdict or not lead.get(k)):
            lead[k] = c[k]
    if keep_verdict:   # Takoua's verdict stands; flag what the new checks found
        if lead.get("marketing_status") in ("marketing live", "sold / let out") and lead["verdict"][0] == "A":
            lead["data_issues"] = "; ".join(filter(None, [lead.get("data_issues"),
                                                          f"marketing check: {lead['marketing_status']}, review verdict"]))
    else:
        lead.update(verdict=c["verdict"], verdict_by="classifier", why=c["why"],
                    drop_code=lead.get("drop_code") or c["drop_code"])
        if c.get("units_are_rooms"):
            lead["units_are_rooms"] = True
    researched = lead.pop("_researched_type", None)   # web research beats a name-pattern guess
    lead["developer_type"] = researched if researched and c["developer_type"] in ("private developer", "unknown") else c["developer_type"]


def apply_review(lead, review):
    """Takoua's review of a delivered batch: her verdict wins (verdict_by = takoua); colour, flags and
    feedback travel with the lead."""
    r = review.get((lead["city"], lead["project_name"]))
    if not r:
        return
    lead["takoua_review"] = r["status"]
    lead["takoua_feedback"] = r["feedback"]
    lead["takoua_proof_feedback"] = r.get("proof_feedback")
    lead["review_flags"] = r["flags"]
    if r["verdict"]:
        lead["verdict"], lead["verdict_by"] = VERDICTS[r["verdict"]], "takoua"
        if r["verdict"] == "F":
            lead["drop_code"] = r["drop_code"] or lead.get("drop_code")
        lead["why"] = "Takoua's review: " + (r["feedback"] or r["suggested"] or "")
    if "stale" in r["flags"]:
        lead["stale"] = True


ORDER = {k: i for i, k in enumerate("ABCLEDF")}


def addr_key(lead):
    """'Müllerstr. 13–15' and 'Müllerstr. 13-15 – Ausbau ...' -> 'mullerstr 13'. None when the address is vague."""
    a = re.sub(r"strasse\b|str\b", "str", norm(lead.get("address") or ""))
    m = re.match(r"([a-z][a-z ]*?str|[a-z][a-z ]*?(?:weg|platz|ring|allee|gasse|damm|ufer))\s+(\d+[a-z]?)", a)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    if re.fullmatch(r"[a-z]+(str|weg|platz|ring|allee|gasse)", a):   # address is only a street name
        return a if re.sub(r"strasse\b|str\b", "str", norm(lead["project_name"])) == a else None
    return None


def dedupe(leads):
    """Same city + same street address -> one lead (Takoua: Prentelweg 8, Högerstraße). München permits are
    often listed twice, by address and by description. Groups that mix a dropped (F) and a live row, or name
    two different developers, are left alone: those are usually different projects on the same street."""
    groups = defaultdict(list)
    for l in leads:
        k = addr_key(l)
        if k and not l.get("duplicate_of"):
            groups[(l["city"], k)].append(l)
    # news discovery names one project in several ways ("Mörfelder Landstraße 10-18" / "former tank-station
    # site"): same city, same developer (first word) and the same 20+ homes, with at least one row found by
    # web search, is the same project. Only for news rows: two official plans by one developer can share a size.
    by_dev = defaultdict(list)
    for l in leads:
        dev = (norm(l.get("developer_group") or l.get("developer_name") or "").split() or [""])[0]
        if len(dev) > 2 and (l.get("units_max") or 0) >= 20 and not l.get("duplicate_of"):
            by_dev[(l["city"], dev, l["units_max"])].append(l)
    for k, rows in by_dev.items():
        if len(rows) > 1 and any((l.get("source_title") or "").startswith("web search") for l in rows):
            groups[("dev",) + k] = rows
    merged = 0
    for gkey, rows in groups.items():
        key = gkey[-1] if gkey[0] != "dev" else f"same developer, {gkey[-1]} homes"
        if len(rows) < 2:
            continue
        if len({(l.get("verdict") or "?")[0] == "F" for l in rows}) > 1:
            continue
        devs = {norm(l["developer_name"]) for l in rows if l.get("developer_name")}
        if len(devs) > 1:
            continue
        rows.sort(key=lambda l: (l.get("takoua_review") != "approved", ORDER.get((l.get("verdict") or "?")[0], 9),
                                 not l.get("developer_name"), -(l.get("units_max") or 0),
                                 -sum(1 for v in l.values() if v not in (None, "", [], {}))))
        primary = rows[0]
        for d in rows[1:]:
            for k in ("units_min", "units_max", "developer_name", "planning_reference", "district", "tenure"):
                if primary.get(k) in (None, "", "unknown") and d.get(k) not in (None, ""):
                    primary[k] = d[k]
            primary["last_activity_date"] = max(filter(None, [primary.get("last_activity_date"),
                                                              d.get("last_activity_date")]), default=None)
            primary["other_sources"] = list(dict.fromkeys((primary.get("other_sources") or []) +
                                                          [d.get("source_url")] + (d.get("other_sources") or [])))
            d.update(duplicate_of=primary["dedupe_key"], verdict=VERDICTS["F"], drop_code="D9",
                     why=f"duplicate of '{primary['project_name']}' (same address: {key})")
            merged += 1
    return merged


def group_contacts(leads):
    """Takoua: one developer group with several leads is contacted once for all its projects."""
    by_group = defaultdict(list)
    for l in leads:
        g = norm(l.get("developer_group") or l.get("developer_name") or "")
        if g and (l.get("verdict") or "?")[0] in "ABCL":
            by_group[g].append(l)
    for rows in by_group.values():
        for l in rows:
            others = [o["project_name"] for o in rows if o is not l]
            l["same_developer_leads"] = "; ".join(others) if others else None


CLEAN_FIELDS = ["city", "state", "verdict", "takoua_review", "project_name", "address", "district", "developer_name",
                "developer_group", "developer_type", "units_min", "units_max", "project_type", "tenure", "project_stage",
                "marketing_status", "project_website", "contact_email", "phone", "website", "managing_directors",
                "contact_source", "same_developer_leads", "last_activity_date", "why", "takoua_feedback",
                "review_flags", "has_contact", "source_url", "dedupe_key"]


def is_clean(lead):
    """Ready to work on: A or B, not a duplicate, not stale, marketing not disputed, not dropped by Takoua."""
    return ((lead.get("verdict") or "?")[0] in "AB" and not lead.get("duplicate_of") and not lead.get("stale")
            and not lead.get("marketing_disputed") and lead.get("takoua_review") != "drop")


def write_clean(leads):
    clean = sorted((l for l in leads if is_clean(l)),
                   key=lambda l: (l["verdict"][0], l.get("takoua_review") != "approved", l["city"], -(l.get("units_max") or 0)))
    with open(PILOT / "clean_leads.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, CLEAN_FIELDS, extrasaction="ignore")
        w.writeheader()
        for l in clean:
            w.writerow({**l, "review_flags": ", ".join(l.get("review_flags") or []),
                        "has_contact": "yes" if (l.get("contact_email") or l.get("phone")) else "no"})
    return clean


def coverage(leads):
    lines = ["# Pilot coverage report", "", f"Generated {date.today()}. Expected = projects Takoua tested by hand.", ""]
    for c in CITIES:
        mine = [l for l in leads if l["city"] == c["city"]]
        counts = Counter((l.get("verdict") or "unreviewed")[0] for l in mine)
        docs = PILOT / c["key"] / "documents.json"
        ndocs = len(json.loads(docs.read_text())) if docs.exists() else 0
        lines += [f"## {c['city']} ({c['state']})", "",
                  f"- documents crawled: {ndocs}" if c["key"] != "koeln" else "- source: Cologne pilot (78 leads)",
                  f"- leads: {len(mine)}  ·  " + "  ".join(f"{v}: {counts[v]}" for v in "ABCLDEF" if counts[v]),
                  f"- marketing checked: {sum(1 for l in mine if l.get('marketing_checked_at'))}"]
        street = lambda s: re.sub(r"strasse\b", "str", norm(s))   # "Holzwiesenstraße" vs "Holzwiesenstr."
        for e in c.get("expected", []):
            toks = [t for t in street(e["project"]).split() if len(t) > 3][:3]
            hit = next((l for l in mine if toks and all(t in street(l["project_name"] + " " + (l.get("planning_reference") or ""))
                                                       for t in toks)), None)
            lines.append(f"- expected **{e['project']}**: " + (f"found as “{hit['project_name']}” ({hit['verdict'][:2]})"
                                                                if hit else "not found yet"))
        blocked = [s["name"] for s in c["sources"] if s.get("access", "").startswith("blocked")]
        if blocked:
            lines.append(f"- blocked sources: {', '.join(blocked)} (manual download needed)")
        lines.append("")
    return "\n".join(lines)


def main():
    marketing = json.loads(MARKETING.read_text()) if MARKETING.exists() else {}
    developers = json.loads(DEVELOPERS.read_text()) if DEVELOPERS.exists() else {}
    contacts = json.loads(CONTACTS.read_text()) if CONTACTS.exists() else {}
    leads = []
    for lead in cologne_leads():
        if lead["dedupe_key"] in developers and not lead.get("developer_name"):
            apply_developer(lead, developers[lead["dedupe_key"]])
            lead["verdict"] = None   # Takoua's D verdict is superseded by the found developer; re-triage
        if lead["dedupe_key"] in marketing:
            apply_marketing(lead, marketing[lead["dedupe_key"]])
        apply_contact(lead, contacts)
        triage(lead, lead.get("evidence") or "", keep_verdict=bool(lead.get("verdict")))
        leads.append(lead)
    for c in CITIES:
        facts = {}
        for name in ("facts.json", "news_facts.json"):   # documents + web-search discovery (discover_news.py)
            path = PILOT / c["key"] / name
            if path.exists() and not (c["key"] == "koeln" and name == "facts.json"):   # Köln documents: own pipeline
                facts.update({k: v for k, v in json.loads(path.read_text()).items() if not k.startswith("_")})
        if not facts:
            continue
        for lead in from_facts(c, facts):
            if lead["dedupe_key"] in developers:
                apply_developer(lead, developers[lead["dedupe_key"]])
            if lead["dedupe_key"] in marketing:
                apply_marketing(lead, marketing[lead["dedupe_key"]])
            text = lead.pop("_text")
            researched = lead.get("_researched_type")
            triage(lead, text, keep_verdict=False)   # verdict first: contacts are only looked up for A-E leads
            if lead.get("verdict", "?")[0] in "ABCE":
                group_before = lead.get("developer_group")
                apply_contact(lead, contacts)
                clean_contacts(lead)
                if lead.get("developer_group") != group_before:   # a parent group from the Impressum can change
                    if researched:                                 # the category (e.g. wbg Nürnberg), so triage again
                        lead["_researched_type"] = researched
                    triage(lead, text, keep_verdict=False)
            leads.append(lead)

    review = load_review()
    for lead in leads:
        apply_review(lead, review)
    merged = dedupe(leads)
    group_contacts(leads)
    print(f"Takoua's review applied to {sum(1 for l in leads if l.get('takoua_review') or l.get('takoua_proof_feedback'))} leads; "
          f"{merged} duplicates merged (D9)")

    PILOT.mkdir(parents=True, exist_ok=True)
    clean = write_clean(leads)
    print(f"clean leads: {len(clean)} (A {sum(1 for l in clean if l['verdict'][0] == 'A')}, "
          f"B {sum(1 for l in clean if l['verdict'][0] == 'B')}; "
          f"{sum(1 for l in clean if l.get('contact_email') or l.get('phone'))} with email or phone) -> data/pilot/clean_leads.csv")
    (PILOT / "leads.json").write_text(json.dumps(leads, ensure_ascii=False, indent=1, default=str))
    with open(PILOT / "leads.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for l in leads:
            w.writerow({**l, "enrichment_needs": ", ".join(l.get("enrichment_needs") or []),
                        "review_flags": ", ".join(l.get("review_flags") or [])})
    todo = defaultdict(int)
    with open(PILOT / "enrichment_todo.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["city", "verdict", "project_name", "developer", "needs"])
        for l in sorted(leads, key=lambda l: (l["city"], l.get("verdict") or "Z")):
            if l.get("enrichment_needs"):
                w.writerow([l["city"], (l.get("verdict") or "")[:2], l["project_name"],
                            l.get("developer_group") or l.get("developer_name") or "", ", ".join(l["enrichment_needs"])])
                for n in l["enrichment_needs"]:
                    todo[n] += 1
    (PILOT / "coverage_report.md").write_text(coverage(leads))
    n = write_sql(ROOT / "db" / "seed_pilot_leads.sql", leads, "radar/build_pilot_leads.py")

    by_city = Counter(l["city"] for l in leads)
    print("leads per city: " + ", ".join(f"{c}: {n}" for c, n in by_city.items()))
    print("enrichment to-do: " + ", ".join(f"{k} {v}" for k, v in sorted(todo.items(), key=lambda x: -x[1])))
    print(f"wrote data/pilot/leads.json, leads.csv, enrichment_todo.csv, coverage_report.md, db/seed_pilot_leads.sql ({n} leads)")


if __name__ == "__main__":
    main()
