"""Turn the crawled Cologne data into a ranked, evidence-backed lead list.

Pipeline (Phase A brief, section 4):
  load sources -> merge duplicates -> relevance filter -> fact extraction
  -> (optional LLM facts from llm_facts.json) -> 100-point score -> CSV

Inputs : data/koeln/projects.json, data/koeln_portal/procedures.json,
         data/koeln_press/releases.json (optional), data/llm_facts.json (optional)
Outputs: data/leads/leads.csv        ranked candidates, brief's minimum fields
         data/leads/review_top25.csv manual review sheet
         data/leads/excluded.csv     everything filtered out, with the reason
         data/leads/leads.json       full records incl. all evidence

Rule-based extraction is deliberately conservative: a developer is only
filled in when a company name with a legal form sits next to a sponsor term
("Vorhabenträgerin", "Investor", ...). Unknown stays empty.

Usage: python3 radar/build_leads.py
"""

import csv
import json
import re
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
OUT = DATA / "leads"
TODAY = date.today()

# ------------------------------------------------------------------ helpers


def norm(s):
    s = s.lower().replace("ß", "ss")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9 ]+", " ", s)


STOP = set("in koln koeln der die das und von zum zur am an im den des sowie einer eines "
           "anderung aenderung flachennutzungsplans flachennutzungsplanes fnp teilaufhebung "
           "aufhebung bebauungsplan neu nord sud ost west fur sowie stadtebauliche entwicklung".split())


def name_tokens(title):
    """Distinctive tokens of a project title, e.g. {'feldgartenstrasse', 'niehl'}."""
    t = re.sub(r"\b\d+\.\s*", " ", title)
    return {w for w in norm(t).split() if len(w) > 2 and w not in STOP}


def same_project(a, b):
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= 0.75


def excerpt(text, start, end, pad=160):
    s = re.sub(r"\s+", " ", text[max(0, start - pad): end + pad]).strip()
    return ("…" if start > pad else "") + s + "…"


def read_txt(rel_path, base):
    p = (base / rel_path).with_suffix(".txt")
    return p.read_text(errors="replace") if p.exists() else ""


def doc_kind(name):
    n = norm(name)
    for kind, pat in [
        ("justification", r"begr|erlauter|beschreibung|erlaeuter|beschlussvorlage|mitteilung|sachstand|vorlage"),
        ("notice", r"bekannt|aushang|amtsblatt|plakat"),
        ("design", r"sieger|konzept|leitbild|preis|prasentation|presi|wettbewerb|machbarkeit|visualisierung"),
        ("report", r"schall|verkehr|boden|altlast|umwelt|arten|baum|grun|klima|entwasser|versicker|"
                   r"geotherm|luft|erschutter|mobil|starkregen|warme|biotop|grundwasser"),
        ("map", r"geltungsbereich|lage|anderungsbereich|plangebiet|ubersicht|karte|luftbild"),
        ("drawing", r"planurkunde|entwurf|darstellung|durchfuhrungsplan|vep|veb|vbp|blatt|festsetzung|schnitt|grundriss"),
    ]:
        if re.search(pat, n):
            return kind
    return "other"


# documents worth reading for facts; reports only for their cover pages
USEFUL = {"justification": None, "notice": None, "design": None, "other": 20000, "report": 4000}

# ------------------------------------------------------------------ loading


def load():
    index = json.loads((DATA / "koeln/projects.json").read_text())
    portal = json.loads((DATA / "koeln_portal/procedures.json").read_text())
    press_path = DATA / "koeln_press/releases.json"
    press = json.loads(press_path.read_text()) if press_path.exists() else []
    llm_path = DATA / "llm_facts.json"
    llm = json.loads(llm_path.read_text()) if llm_path.exists() else {}
    return index, portal, press, llm


def press_segment(text, toks):
    """The paragraphs of a release that mention the project, up to the next plan's headline."""
    paras = [p for p in text.split("\n") if p.strip()]
    out, inside = [], False
    for p in paras:
        n = norm(p)
        hits = sum(t in n for t in toks)
        headline = len(p) < 160 and re.match(r"(Bebauungsplan|Bauleitplan|Flächennutzungsplan|\d+\.\s*Änderung)", p)
        if hits >= max(1, len(toks) - 1):
            inside = True
        elif headline and inside:
            break
        if inside:
            out.append(p)
    return "\n".join(out) or text[:1500]


def build_records(index, portal, press):
    records = []
    for p in index:
        docs = [{"kind": doc_kind(d["file"]), "label": d["file"].rsplit("/", 1)[-1], "url": d["url"],
                 "text": read_txt(d["file"], DATA / "koeln")}
                for d in p.get("pdfs", []) if d.get("status") == "ok"]
        records.append({
            "key": p["slug"], "project_name": p["title"], "sources": [
                {"type": "city_index", "url": p["url"], "title": p["title"]}],
            "stage_text": p["planning_stage"], "page_text": p["text"],
            "chronology": p["chronology"], "dates": list(p["dates_found"]),
            "image_credits": p["image_credits"], "docs": docs,
            "first_seen_at": p["first_seen_at"], "portal": None,
        })

    council_path = DATA / "koeln_council/papers.json"
    council = json.loads(council_path.read_text()) if council_path.exists() else []
    by_slug = {r["key"]: r for r in records}
    for paper in council:
        r = by_slug.get(paper["slug"])
        if not r or paper["status"] != "ok":
            continue
        r["sources"].append({"type": "council_paper", "url": paper["paper_id"],
                             "title": f"{paper['reference']} {paper['paper_name'] or ''}"[:200]})
        if paper.get("date"):
            r["dates"].append(paper["date"])
        for d in paper["documents"]:
            if d["status"] == "ok":
                r["docs"].append({"kind": doc_kind(d["label"] or ""), "label": f"Rat: {d['label']}",
                                  "url": d["url"], "text": read_txt(d["file"], DATA / "koeln_council")})

    for q in portal:
        docs = [{"kind": doc_kind(d["label"]), "label": d["label"], "url": d["url"],
                 "text": read_txt(d["file"], DATA / "koeln_portal")}
                for d in q["documents"] if d.get("status") == "ok"]
        src = {"type": "participation_portal", "url": q["url"], "title": q["name"]}
        match = next((r for r in records if same_project(r["project_name"], q["name"])), None)
        if match:
            match["sources"].insert(0, src)
            match["docs"] += docs
            match["dates"] += q["dates_found"]
            match["portal"] = q
        else:
            records.append({
                "key": "portal-" + q["id"][:8], "project_name": q["name"], "sources": [src],
                "stage_text": q["phase"], "page_text": q["description"], "chronology": [],
                "dates": list(q["dates_found"]) + [d[:10] for d in (q["participation_start"], q["participation_end"]) if d],
                "image_credits": [], "docs": docs,
                "first_seen_at": q["first_seen_at"], "portal": q,
            })

    for rel in press:
        text_n = norm(rel["text"])
        for r in records:
            toks = name_tokens(r["project_name"])
            # every distinctive token of the project name must appear in the release
            if toks and all(t in text_n for t in toks):
                r["sources"].append({"type": "press_release", "url": rel["url"],
                                     "title": rel["headline"], "published_at": rel["published_at"]})
                r["docs"].append({"kind": "press", "label": rel["headline"], "url": rel["url"],
                                  "text": press_segment(rel["text"], toks)})
    return records


def contained(a, b):
    ta, tb = name_tokens(a), name_tokens(b)
    small, big = sorted((ta, tb), key=len)
    return len(small) >= 3 and small <= big


PUBLIC_BODY = re.compile(r"^(Stadt |Amt |Bezirksregierung|Land NRW|Bund|Erzbistum|Evangelisch|Katholisch|"
                         r"Kirchen|Hohe Domkirche|NRW\.Urban|Landschaftsverband)", re.I)


# companies building for their own use (HQ, store, leisure) rather than developing to sell / let
OWNER_OCCUPIER = re.compile(r"DEVK|Peek|Cloppenburg|Paxos|Ströer|Stroeer|Aldi|Lidl|Flossbach|KDM30|"
                            r"AQUALAND|Koelnmesse|Messe", re.I)


def developer_type(name, contact):
    group = (contact or {}).get("parent_company") or ""
    if not name:
        return "unknown"
    if PUBLIC_BODY.search(name):
        return "public body"
    if OWNER_OCCUPIER.search(name + " " + group):
        return "owner-occupier / other"
    return "private developer"


PLACEHOLDER = re.compile(r"^(nicht (genannt|bekannt|angegeben)|unbekannt|keine angabe|n/?a|none|null|-|–)$", re.I)


def clean_facts(facts):
    return {k: v for k, v in facts.items() if not (isinstance(v, str) and PLACEHOLDER.match(v.strip()))}


def merge_duplicates(records):
    """One canonical record per project: e.g. a development plan and the matching
    land-use-plan change ('Brombeergasse' and 'Brombeergasse, 249. Änderung')."""
    merged = []
    for r in sorted(records, key=lambda r: len(r["project_name"])):
        target = next((m for m in merged if same_project(m["project_name"], r["project_name"])
                       or contained(m["project_name"], r["project_name"])), None)
        if target is None:
            merged.append(r)
            continue
        target.setdefault("merged_from", []).append(r["project_name"])
        target["sources"] += [s for s in r["sources"] if s["url"] not in {x["url"] for x in target["sources"]}]
        target["docs"] += r["docs"]
        target["dates"] += r["dates"]
        target["chronology"] = target["chronology"] or r["chronology"]
        target["portal"] = target["portal"] or r["portal"]
    return merged


# ------------------------------------------------------------------ filter

PUBLIC_ONLY = re.compile(
    r"\b(Schule|Gesamtschule|Gymnasium|Grundschule|Kita|Kindertagesst|Feuerwache|Friedhof|"
    r"Stadtbahn|Straßenbahn|Radweg|Sportplatz|Sportanlage|Kläranlage|Polizei|Rettungswache|"
    r"Spielplatz|Clubkultur|Vergnügungsstätten)", re.I)
RELEVANT_USE = re.compile(
    r"Wohnungen|Wohneinheiten|Wohnbebauung|Wohnungsbau|Wohnquartier|Geschosswohnungsbau|"
    r"Mehrfamilienh|Büro|Hotel|Quartier|gemischt|Mischgebiet|urbanes Gebiet|Einzelhandel|Gewerbe", re.I)


def project_text(r, kinds=USEFUL):
    parts = [r["project_name"], r["stage_text"], r["page_text"]]
    if r["portal"]:
        parts.append(r["portal"]["description"])
    for d in r["docs"]:
        if d["kind"] == "press":
            parts.append(d["text"])
        elif d["kind"] in kinds:
            limit = kinds[d["kind"]]
            parts.append(d["text"][:limit] if limit else d["text"])
    return "\n".join(parts)


def latest_date(r):
    ds = sorted(d for d in r["dates"] if d[:4].isdigit() and int(d[:4]) <= TODAY.year + 1)
    return ds[-1] if ds else None


def exclusion_reason(r, text):
    stage_line = r["stage_text"].strip().split("\n")[0]
    if (re.match(r"(Teil)?[Aa]ufhebung", stage_line)
            or re.search(r"(Teil)?[Aa]ufhebung\)?[\"“”]?\s*$", r["project_name"].strip())):
        return "plan cancellation (Aufhebung)"
    last = latest_date(r)
    if last and int(last[:4]) < TODAY.year - 6:
        return f"stale: latest activity {last}"
    intro = r["project_name"] + " " + r["page_text"][:400]
    private_use = len(re.findall(r"Wohnungen|Wohneinheiten|Wohnbebauung|Wohnungsbau|Büro|Hotel", text))
    if PUBLIC_ONLY.search(intro) and private_use < 3:
        return "public / non-commercial use"
    if not RELEVANT_USE.search(text):
        return "no residential / office / hotel / mixed-use signal"
    return None


# ------------------------------------------------------------------ extraction

LEGAL = r"(?:GmbH\s*&\s*Co\.?\s*KG|GmbH|mbH|AG|SE|KG|eG|GbR)"
ROLE = r"(Vorhabenträger(?:in)?|Investor(?:in)?|Projektentwickler(?:in)?|Bauherr(?:in)?|Grundstückseigentümer(?:in)?|Eigentümerin|Auftraggeber)"
WORD = r"(?:[A-ZÄÖÜ0-9][\w.\-–/]*|&|-|–|und|für|de)"
COMPANY = rf"((?:{WORD}\s+){{0,8}}{LEGAL})"
# (pattern, which group is the role, which is the company, priority bonus)
DEV_PATTERNS = [
    (re.compile(rf"{COMPANY}[^.]{{0,80}}?\bist (?:die|der) {ROLE}"), 2, 1, -1),   # "X ... ist die Vorhabenträgerin"
    (re.compile(rf"{COMPANY}\s*\(\s*(?:im Weiteren:\s*)?{ROLE}"), 2, 1, 0),     # "X GmbH (Vorhabenträgerin)"
    (re.compile(rf"{ROLE}[\s,:]+(?:ist )?(?:die |der )?{COMPANY}"), 1, 2, 0),     # "Vorhabenträgerin, X GmbH"
]
SHORT_NAME = re.compile(rf"(?:Der|Die|der|die) {ROLE}\s+([A-ZÄÖÜ][\w\-]{{2,}})")  # "Der Investor Instone"
NOT_DEVELOPER = re.compile(r"Ingenieur|Architekt|Planungsbüro|Gutachter|Consult|Umwelt|Akustik|Geotechnik|"
                           r"NETZ|Netz|Energie|Telekom|Wasser|Abfall|"
                           r"Vermessung|Landschafts|Stadt Köln|Stadtwerke|Rhein ?Energie|Deutsche Bahn|"
                           r"DB Netz|Bezirksregierung|Verkehrs", re.I)
ROLE_RANK = {"vorhabentrager": 0, "projektentwickler": 1, "investor": 2, "bauherr": 3,
             "auftraggeber": 4, "grundstuckseigentumer": 5, "eigentumerin": 5}

UNITS = re.compile(r"(?:(?:ca\.|circa|rund|etwa|bis zu|insgesamt|mindestens)\s+)?"
                   r"(\d{1,2}(?:\.\d{3})|\d{2,4})(?:\s*(?:bis|–|-)\s*(?:zu\s*)?(\d{1,2}(?:\.\d{3})|\d{2,4}))?\s*"
                   r"(?:neue\s+|zusätzliche\s+)?(Wohneinheiten|Wohnungen|WE\b)")
AREA = re.compile(r"(?:Bruttogrundfläche|Bruttogeschossfläche|Geschossfläche|BGF|GF)\D{0,40}?"
                  r"(\d{1,3}(?:\.\d{3})+|\d{3,6})\s*(?:m²|qm|Quadratmeter)")
HECTARE = re.compile(r"(\d{1,3}(?:,\d{1,2})?)\s*(?:Hektar|ha\b)")


def find_developer(r):
    """Best (company, role, evidence, source_url) from portal text, press, then documents."""
    candidates = []
    ordered = ([("portal", r["portal"]["description"], r["portal"]["url"])] if r["portal"] else [])
    ordered += [(d["kind"], d["text"][:60000], d["url"]) for d in r["docs"]
                if d["kind"] in ("justification", "notice", "design", "press", "report", "other")]
    for kind, text, url in ordered:
        flat = re.sub(r"\s+", " ", re.sub(r"-\n\s*", "", text))
        found = []
        for pat, g_role, g_company, bonus in DEV_PATTERNS:
            for m in pat.finditer(flat):
                found.append((m.group(g_role), m.group(g_company), bonus, m))
        for m in SHORT_NAME.finditer(flat):  # resolve "Investor Instone" to "Instone ... GmbH"
            full = re.search(rf"{re.escape(m.group(2))}(?:\s+{WORD}){{0,6}}\s+{LEGAL}", flat)
            if full:
                found.append((m.group(1), full.group(0), 0, m))
        for role, company, bonus, m in found:
            company = re.split(r"(?<![A-Z][a-z])(?<!Co)\.\s+", company.strip(" ,.;:"))[-1]
            company = re.sub(r"^(?:(?:Die|Der|Das|Neue|neue|-|–)\s+)+", "", company)
            if len(company) < 6 or NOT_DEVELOPER.search(company) or company.startswith(("Eigentümerin", "Vorhabenträger")):
                continue
            rank = ROLE_RANK.get(norm(role).strip(), 6) + bonus
            source_rank = {"portal": 0, "press": 2}.get(kind, 1)
            candidates.append((rank, source_rank, company, role, excerpt(flat, m.start(), m.end()), url))
    if not candidates:
        return None
    # best role first; among equals, the company mentioned most often
    freq = {}
    for c in candidates:
        freq[c[2]] = freq.get(c[2], 0) + 1
    candidates.sort(key=lambda c: (c[0], c[1], -freq[c[2]]))
    rank, _, company, role, ev, url = candidates[0]
    return {"name": company, "role": role, "evidence": ev, "source_url": url}


def to_int(s):
    return int(s.replace(".", "")) if s else None


def find_units(r):
    ordered = ([("portal", r["portal"]["description"], r["portal"]["url"])] if r["portal"] else [])
    ordered += [("page", r["page_text"], r["sources"][-1]["url"] if r["sources"] else None)]
    ordered += [(d["kind"], d["text"][:80000], d["url"]) for d in r["docs"]
                if d["kind"] in ("justification", "notice", "design", "press")]
    for kind, text, url in ordered:
        flat = re.sub(r"\s+", " ", text)
        hits = []
        for m in UNITS.finditer(flat):
            lo, hi = to_int(m.group(1)), to_int(m.group(2))
            around = flat[max(0, m.start() - 120): m.end() + 40]
            if re.search(r"pro Jahr|jährlich|Bedarf|Wohnungsbauprogramm|stadtweit|in der Stadt Köln", around):
                continue
            if lo and 10 <= lo <= 5000 and not re.search(r"m²|%|Jahr", flat[m.end():m.end() + 6]):
                hits.append((hi or lo, lo, hi, m))
        if hits:
            hits.sort(key=lambda h: -h[0])
            best, lo, hi, m = hits[0]
            return {"min": lo, "max": hi or lo, "text": f"{lo}–{hi}" if hi else str(lo),
                    "evidence": excerpt(flat, m.start(), m.end()), "source_url": url}
    return None


def find_area(text):
    m = AREA.search(re.sub(r"\s+", " ", text))
    if m:
        return f"{m.group(1)} m² (floor area)"
    m = HECTARE.search(text)
    return f"{m.group(1)} ha (site)" if m else None


def project_type(text):
    t = text
    counts = {
        "residential": len(re.findall(r"Wohnungen|Wohneinheiten|Wohnbebauung|Wohnungsbau|Mehrfamilienh", t)),
        "office": len(re.findall(r"Büro", t)),
        "hotel": len(re.findall(r"Hotel", t)),
        "commercial": len(re.findall(r"Einzelhandel|Gewerbe", t)),
    }
    strong = [k for k, v in counts.items() if v >= 3]
    if re.search(r"gemischt|Mischgebiet|urbanes Gebiet|Quartier", t) and len(strong) >= 2:
        return "mixed-use"
    if not strong:
        return max(counts, key=counts.get) if any(counts.values()) else None
    return max(strong, key=lambda k: counts[k])


STAGES = [
    ("adopted", r"Satzungsbeschluss|rechtsverbindlich|rechtskräftig|in Kraft getreten"),
    ("draft published (ended)", r"beendete (Veröffentlichung|Offenlage)"),
    ("early participation (ended)", r"Beendete frühzeitige"),
    ("early participation", r"Frühzeitige"),
    ("draft published", r"Veröffentlichung eines|Offenlage"),
    ("initiated", r"Einleitung|Aufstellung"),
]


def planning_stage(r):
    portal_phase = {"earlyparticipation": "early participation", "participation": "draft published",
                    "analysis": "early participation (ended)"}
    if r["portal"] and r["portal"]["phase"] in portal_phase:
        return portal_phase[r["portal"]["phase"]]
    s = r["stage_text"].strip().split("\n")[0]
    for name, pat in STAGES:
        if re.search(pat, s, re.I):
            return name
    return None


def architect(r):
    names = [c for c in r["image_credits"] if not re.search(r"Stadt Köln|Luftbild|Geobasis", c)]
    for d in r["docs"]:
        m = re.search(r"Siegerentwurf[_ ]+([A-Za-zäöü]+)[_ ]+([A-Za-zäöü]+)?", d["label"])
        if m:
            names.append(" ".join(g for g in m.groups() if g))
    return "; ".join(dict.fromkeys(names)) or None


def address(name):
    m = re.search(r"^[\"„“]?(.+?)[\"“”]?\s+in\s+(Köln[-\s]?[\wÄÖÜäöüß/\-\s]+|[\wÄÖÜäöüß/\-]+)", name.strip())
    return f"{m.group(1).strip(' “„\"')}, {m.group(2).strip()} (approximate)" if m else None


# ------------------------------------------------------------------ scoring


def score(lead, r, text):
    pts = {}
    units = lead["units_max"] or 0
    size = 20 if units >= 200 else 15 if units >= 100 else 10 if units >= 50 else 5 if units else 0
    if not units and re.search(r"Quartier", text):
        size = 5
    pts["type_size"] = (10 if lead["project_type"] else 0) + size

    stage_pts = {"initiated": 25, "early participation": 25, "early participation (ended)": 22,
                 "draft published": 18, "draft published (ended)": 15, "adopted": 3, None: 8}
    s = stage_pts[lead["planning_stage"]]
    last = lead["published_at"]
    if last and int(last[:4]) < TODAY.year - 2:
        s //= 2  # an old procedure is less likely to still be a pre-marketing opportunity
    pts["stage"] = s

    if lead["developer_name"]:
        pts["developer"] = 20
    elif re.search(r"vorhabenbezogen", text, re.I):
        pts["developer"] = 8  # a private sponsor exists, just not named yet
    else:
        pts["developer"] = 0

    pts["facts"] = (5 if lead["address"] else 0) + (5 if units else 0) + (5 if lead["floor_area"] else 0)

    recent = last and int(last[:4]) >= TODAY.year - 1
    premarket = re.search(r"Qualifizierungsverfahren|Wettbewerb|Siegerentwurf|Mehrfachbeauftragung", text)
    pts["premarketing"] = (5 if recent else 0) + (5 if premarket else 0)
    return sum(pts.values()), pts


# ------------------------------------------------------------------ main

FIELDS = ["rank", "score", "project_name", "city", "address", "developer_name", "developer_role",
          "landowner_name",
          "architect_name", "project_type", "units", "floor_area", "planning_stage", "key_dates",
          "source_url", "source_title", "evidence", "other_sources", "first_seen_at", "published_at",
          "confidence", "review_status", "marketing_status", "extraction_method", "score_breakdown",
          "merged_from", "developer_group", "website", "contact_email", "phone", "managing_directors",
          "named_contacts", "contact_source", "developer_type"]
REVIEW = ["rank", "score", "project_name", "developer_name", "developer_type", "developer_group", "website", "contact_email",
          "phone", "units", "planning_stage", "source_url",
          "review_relevant (y/n)", "review_developer_correct (y/n/missing)", "review_false_positive (y/n)",
          "review_already_marketed (y/n/unknown)", "review_notes"]


def main():
    index, portal, press, llm = load()
    records = build_records(index, portal, press)
    leads, excluded, kept = [], [], []
    for r in records:
        reason = exclusion_reason(r, project_text(r))
        if reason:
            excluded.append({"project_name": r["project_name"], "reason": reason,
                             "source_url": r["sources"][0]["url"]})
        else:
            kept.append(r)
    kept = merge_duplicates(kept)
    for r in kept:
        text = project_text(r)
        dev, units = find_developer(r), find_units(r)
        facts = clean_facts(llm.get(r["key"], {}))
        method = "llm+rules" if facts else "rules"
        if facts:  # the LLM read the documents: its "unknown" beats a keyword guess
            dev = units = None
        primary = r["sources"][0]
        evidence = [e for e in [dev and f"Developer: {dev['evidence']}",
                                units and f"Units: {units['evidence']}"] if e]
        lead = {
            "key": r["key"],
            "project_name": r["project_name"],
            "city": "Köln",
            "address": facts.get("address") or address(r["project_name"]),
            "developer_name": facts.get("developer_name") or (dev and dev["name"]),
            "developer_role": facts.get("developer_role") or (dev and dev["role"]),
            "architect_name": facts.get("architect_name") or architect(r),
            "project_type": facts.get("project_type") or project_type(text),
            "units": facts.get("units") or (units and units["text"]),
            "units_max": facts.get("units_max") or (units and units["max"]),
            "landowner_name": facts.get("landowner_name"),
            "floor_area": facts.get("floor_area") or find_area(text),
            "planning_stage": planning_stage(r),
            "key_dates": " | ".join(r["chronology"][:6]) or ", ".join(sorted(set(r["dates"]))[-4:]),
            "source_url": primary["url"],
            "source_title": primary["title"],
            "evidence": " || ".join(facts.get("evidence", []) or evidence)[:1200],
            "other_sources": " ".join(s["url"] for s in r["sources"][1:]),
            "first_seen_at": r["first_seen_at"],
            "published_at": latest_date(r),
            "review_status": "unreviewed",
            "marketing_status": "Unknown",
            "extraction_method": method,
            "merged_from": " | ".join(r.get("merged_from", [])),
        }
        # confidence = how much of the record is backed by explicit evidence
        lead["confidence"] = ("high" if lead["developer_name"] and lead["units"] else
                              "medium" if lead["developer_name"] or lead["units"] else "low")
        lead["score"], breakdown = score(lead, r, text)
        lead["score_breakdown"] = " ".join(f"{k}={v}" for k, v in breakdown.items())
        leads.append(lead)

    contacts_path = OUT / "contacts.json"
    contacts = json.loads(contacts_path.read_text()) if contacts_path.exists() else {}
    for lead in leads:
        c = contacts.get(lead["developer_name"] or "", {})
        lead.update({
            "developer_group": c.get("parent_company"),
            "website": c.get("website"),
            "contact_email": c.get("contact_email"),
            "phone": c.get("phone"),
            "managing_directors": "; ".join(c.get("managing_directors") or []),
            "named_contacts": "; ".join(c.get("named_contacts") or []),
            "contact_source": c.get("contact_source"),
            "developer_type": developer_type(lead["developer_name"], c),
        })

    leads.sort(key=lambda l: -l["score"])
    for i, l in enumerate(leads, 1):
        l["rank"] = i

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "leads.json").write_text(json.dumps(leads, ensure_ascii=False, indent=2))
    with open(OUT / "leads.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(leads)
    with open(OUT / "review_top25.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=REVIEW, extrasaction="ignore")
        w.writeheader()
        w.writerows(leads[:25])
    with open(OUT / "excluded.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["project_name", "reason", "source_url"])
        w.writeheader()
        w.writerows(excluded)

    print(f"{len(records)} merged records -> {len(leads)} candidates, {len(excluded)} excluded")
    print(f"with developer: {sum(1 for l in leads if l['developer_name'])}, "
          f"with units: {sum(1 for l in leads if l['units'])}, press sources: {len(press)} releases")


if __name__ == "__main__":
    main()
