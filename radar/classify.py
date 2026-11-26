"""Apply Takoua's lead criteria (config/criteria.json) to a lead.

classify(lead, text) takes a lead in the Supabase `leads` column names plus the source text
behind it, and returns the triage columns: developer_type, public_involvement,
exclusion_treatment, drop_code, project_type, type_priority, size_priority, project_stage,
next_recheck_at, verdict, why, plus `needs`: the fields still missing before the lead can be
A or B (its enrichment to-do list).

Used by build_pilot_leads.py. Run on its own to check it against Takoua's manual review of the
78 Cologne leads (her verdicts are only compared, never used as input):

    python3 radar/classify.py --evaluate
"""

import argparse
import csv
import json
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CRITERIA = json.loads((ROOT / "config" / "criteria.json").read_text())
V = CRITERIA["verdicts"]
TODAY = date.today()
RECENT_YEAR = TODAY.year - 2          # last activity before this -> "verify first"
STALE_YEAR = TODAY.year - 3           # A-B lead with last activity this year or earlier -> flag "stale" (Takoua 10 Nov)

STAGE_FROM_RAW = {"initiated": 2, "early participation": 3, "early participation (ended)": 3,
                  "draft published": 4, "draft published (ended)": 4, "adopted": 5}
COMMERCIAL_NAME = re.compile(r"Gewerbe|Büro|Campus|Hotel|Einzelhandel|Medienpark|Motorworld|Arcaden|Weltstadthaus", re.I)
RESIDENTIAL = re.compile(r"Wohn|residential", re.I)


def rx(p):
    return re.compile(p, re.I)


DEV_CATS = [(c["category"], c["verdict"], rx(c["pattern"])) for c in CRITERIA["developer_categories"]]
DROPS = [(d["code"], d["label"], rx(d["pattern"])) for d in CRITERIA["drop_list"] if "pattern" in d]
CONDITIONS = [(c["characteristic"], c["treatment"], rx(c["pattern"])) for c in CRITERIA["conditional_exclusion"]]
TYPES = [(t["priority"], t["type"], rx(t["pattern"])) for t in CRITERIA["type_priority"]]
STAGES = sorted(CRITERIA["project_stages"], key=lambda s: -s["stage"])


def developer_category(name, group):
    if not name:
        return "unknown"
    for cat, _, pat in DEV_CATS:
        if pat.search(name) or (group and pat.search(group)):
            return cat
    return "private developer"


def drop_code(name, text, residential=False):
    """Name-level matches are strong; body text only counts for cancellation / completion.
    A project with real housing (units or a residential type) is never dropped on a name word alone:
    'Heinrichstraße / Parkplatz' or 'Am Friedhof' can still be a 37-home development."""
    for code, label, pat in DROPS:
        if pat.search(name) and not (residential and code in ("D1", "D2", "D4", "D6")):
            return code, label
    early = re.search(r"Aufstellungsbeschluss|frühzeitige|Offenlage|Rahmenplan|Masterplan|Wettbewerb|Bebauungsplanverfahren|"
                      rf"Beteiligung|Satzungsbeschluss|Erschließung|Baubeginn|\b(20{TODAY.year % 100 + 1:02d}|20[3-9]\d)\b", text, re.I)
    for code, label, pat in DROPS:
        if code == "D7" and pat.search(text[:600]):
            return code, label
        if code == "D10" and pat.search(text[:600]) and not early:   # "fertiggestellt" in a quarter with open phases is not completion
            return code, label
    return None, None


def size_priority(units, rooms):
    if not units or rooms:
        return None
    return next(s["priority"] for s in CRITERIA["size_priority"] if units >= s["min_units"])


def project_type(lead, text):
    """Normalise to Takoua's type list. Hotel / office / retail win when they dominate the name."""
    name = lead.get("project_name") or ""
    raw = (lead.get("project_type") or "").lower()
    for prio, t, pat in TYPES:
        if prio == "P3" and pat.search(name):
            return t, prio
    if raw in ("hotel",):
        return "hotel / aparthotel", "P3"
    if raw in ("office", "commercial"):
        return "office", "P3"
    if raw == "mixed-use":
        return "mixed-use with substantial residential", "P1"
    if raw == "residential":
        units = lead.get("units_max") or 0
        return ("large residential development for sale" if units >= 100 else "multifamily residential for sale"), "P1"
    for prio, t, pat in TYPES:
        if pat.search(text[:5000]):
            return t, prio
    return "other", None


RAW_STAGE = [   # German stage wording as the extractor returns it, most advanced first
    (8, r"fertiggestellt|bezugsfertig|in Betrieb|abgeschlossen"),
    (7, r"im Bau|Baubeginn|Spatenstich|Richtfest|Rohbau"),
    (5, r"Satzungsbeschluss|rechtsverbindlich|rechtskräftig|in Kraft|Baugenehmigung|Genehmigungsbescheid|Vorbescheid|genehmigt"),
    (4, r"Offenlage|öffentliche Auslegung|Veröffentlichung"),
    (3, r"frühzeitig|Öffentlichkeitsbeteiligung|Beteiligung der Öffentlichkeit"),
    (2, r"Aufstellungsbeschluss|Aufstellung|Einleitung|eingeleitet"),
    (1, r"Rahmenplan|Masterplan|vorbereitende|Machbarkeit|Wettbewerb|geplant|beschlossen"),
]
EARLY = re.compile(r"Aufstellungsbeschluss|frühzeitige|Offenlage|Rahmenplan|Masterplan|Wettbewerb|Bebauungsplanverfahren|"
                   r"Satzungsbeschluss|Erschließung|Baubeginn|erste Bewohner", re.I)


def stage(lead, text):
    if lead.get("project_stage"):
        return int(lead["project_stage"])
    raw = (lead.get("planning_stage_raw") or "").strip()
    if raw in STAGE_FROM_RAW:
        return STAGE_FROM_RAW[raw]
    for no, pat in RAW_STAGE:            # what the source says about this project's stage
        if raw and re.search(pat, raw, re.I):
            return no
    for s in STAGES:                     # otherwise the latest stage signal in the text
        if s["signal"] and re.search(s["signal"], text, re.I):
            if s["stage"] == 8 and EARLY.search(text):   # a finished Kita inside an open quarter is not completion
                continue
            return s["stage"]
    return None


def recheck(stage_no):
    days = next((s["recheck_days"] for s in CRITERIA["project_stages"] if s["stage"] == stage_no), 30)
    return (TODAY + timedelta(days=days)).isoformat() if days else None


def classify(lead, text=""):
    name = lead.get("project_name") or ""
    dev = lead.get("developer_name") or ""
    group = lead.get("developer_group") or ""
    units = lead.get("units_max") or lead.get("units_min")
    rooms = bool(lead.get("units_are_rooms"))
    last = str(lead.get("last_activity_date") or lead.get("published_at") or "")[:4]
    recent = last.isdigit() and int(last) >= RECENT_YEAR
    marketing = lead.get("marketing_status") or "unknown"
    tenure = lead.get("tenure") or "unknown"

    out = {"developer_type": developer_category(dev, group)}
    researched = lead.get("_researched_type")   # web research beats a name-pattern guess, also for the verdict
    if researched and researched not in ("private developer", "unknown") and out["developer_type"] in ("private developer", "unknown"):
        out["developer_type"] = researched
    residential = bool(units and units >= 10 and not rooms) or bool(RESIDENTIAL.search(lead.get("project_type") or "") or
                                                                     re.search(r"mixed", lead.get("project_type") or "", re.I))
    out["drop_code"], drop_label = drop_code(name, text, residential)
    if not out["drop_code"] and (lead.get("project_type") or "").lower() == "public":   # extractor says public use
        out["drop_code"], drop_label = "D2", "Public buildings for own use"
    if not out["drop_code"] and lead.get("drop_code") == "D7":   # marketing check found the project cancelled
        out["drop_code"], drop_label = "D7", "cancelled / failed (marketing check)"
    out["public_involvement"], out["exclusion_treatment"] = "none", None
    for characteristic, treatment, pat in CONDITIONS:
        if pat.search(text):
            if treatment == "keep":
                out["is_subsidised"] = True
                continue
            out["public_involvement"], out["exclusion_treatment"] = characteristic, treatment
            break
    if out["developer_type"] == "municipal housing company":
        out["public_involvement"], out["exclusion_treatment"] = "municipal developer", "review"
    out["project_type"], out["type_priority"] = project_type(lead, text)
    if re.search(r"Beherbergung|Hotelzimmer|Zimmer", text[:3000]) and out["project_type"].startswith("hotel"):
        rooms = out["units_are_rooms"] = True
    out["size_priority"] = size_priority(units, rooms)
    out["project_stage"] = stage(lead, text)
    out["next_recheck_at"] = recheck(out["project_stage"])

    cat_verdict = next((v for c, v, _ in DEV_CATS if c == out["developer_type"]), None)
    reasons = []
    if out["drop_code"]:
        verdict = "F"; reasons.append(f"{out['drop_code']} {drop_label}")
    elif cat_verdict == "F" and out["developer_type"] == "public body" and units and units >= 50 and not rooms:
        verdict = "E"; out["public_involvement"], out["exclusion_treatment"] = "publicly owned land", "watch"
        reasons.append(f"city-led housing project ({units} units): watch for the private developer or buyer")
    elif cat_verdict == "F":
        verdict = "F"; reasons.append(f"developer is {out['developer_type']}")
    elif tenure == "rental" and units and units < 50:
        verdict, out["drop_code"] = "F", "D8"; reasons.append("rental with fewer than 50 units")
    elif out["project_stage"] == 8:
        verdict, out["drop_code"] = "F", "D10"; reasons.append("completed")
    elif out["project_stage"] == 7:   # Takoua 10 Nov: under construction is not a lead
        verdict = "F"; reasons.append("under construction (stage 7)")
    elif not dev:
        verdict = "D"; reasons.append("developer not named")
    elif cat_verdict == "E" or out["exclusion_treatment"] in ("watch", "review"):
        verdict = "E"; reasons.append(out["developer_type"] if cat_verdict == "E" else out["public_involvement"])
    elif cat_verdict == "C" or out["type_priority"] == "P3" or (COMMERCIAL_NAME.search(name) and not units):
        verdict = "C"; reasons.append(out["developer_type"] if cat_verdict == "C" else f"{out['project_type']}: commercial")
    elif marketing in ("marketing live", "sold / let out"):   # Takoua 10 Nov: marketing started -> late stage
        verdict = "L"; reasons.append(f"marketing: {marketing}")
    elif units and units >= 50 and not rooms and recent:
        verdict = "A"; reasons.append(f"private developer, {units} units, active {last}")
    else:
        verdict = "B"
        if not units:
            reasons.append("size unknown")
        elif units < 50:
            reasons.append(f"only {units} units")
        if not recent:
            reasons.append(f"last activity {last or 'unknown'}")
    out["verdict"] = V[verdict]
    out["stale"] = bool(verdict in ("A", "B") and last.isdigit() and int(last) <= STALE_YEAR)
    out["why"] = "; ".join(r for r in reasons if r)

    needs = []
    if verdict not in ("F",):
        if not dev:
            needs.append("developer")
        elif re.search(r"GmbH & Co\.? ?KG|Projekt|Objekt|PropCo|Grundstücks", dev) and not group:
            needs.append("developer_group")
        if not units:
            needs.append("units")
        if out["project_type"].startswith("mixed") and verdict in ("A", "B", "C"):
            needs.append("residential_share")
        if tenure == "unknown":
            needs.append("tenure")
        if not out["project_stage"]:
            needs.append("project_stage")
        if marketing == "unknown":
            needs.append("marketing_status")
        if dev and not (lead.get("contact_email") or lead.get("phone")):
            needs.append("contact")
        if not recent:
            needs.append("current_status")
    out["needs"] = needs
    return out


# ------------------------------------------------------------------ evaluation on the Cologne pilot

def evaluate():
    import seed_db   # reuses the xlsx reader and value parsing
    sheet = seed_db.read_xlsx(ROOT / "data" / "reference" / "Leads_evaluation.xlsx")["Lead verdicts_Cologne_pilot"]
    head = sheet[0]
    hers = {r[0]: dict(zip(head, r + [""] * (len(head) - len(r)))) for r in sheet[1:]}
    pairs, rows = Counter(), []
    for row in csv.DictReader(open(ROOT / "data" / "leads" / "leads.csv", encoding="utf-8")):
        lo, hi = seed_db.units(row["units"])
        lead = {"project_name": row["project_name"], "developer_name": row["developer_name"],
                "developer_group": row["developer_group"], "project_type": row["project_type"],
                "units_min": lo, "units_max": hi, "planning_stage_raw": row["planning_stage"],
                "published_at": row["published_at"], "contact_email": row["contact_email"], "phone": row["phone"]}
        mine = classify(lead, row["evidence"])["verdict"][0]
        theirs = (hers.get(row["rank"], {}).get("Our verdict") or "?")[0]
        pairs[(theirs, mine)] += 1
        if mine != theirs:
            rows.append((row["rank"], theirs, mine, row["project_name"][:45]))
    total = sum(pairs.values())
    agree = sum(n for (a, b), n in pairs.items() if a == b)
    print(f"agreement with Takoua: {agree}/{total} ({agree / total:.0%})\n")
    letters = "ABCLDEF"
    print("Takoua \\ classifier  " + "  ".join(letters))
    for a in letters:
        print(f"        {a}            " + "  ".join(f"{pairs[(a, b)]:>1}" for b in letters))
    print("\nmismatches (rank, Takoua, classifier, project):")
    for r in rows:
        print("  #%-3s %s -> %s  %s" % r)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--evaluate", action="store_true")
    if ap.parse_args().evaluate:
        evaluate()
    else:
        ap.print_help()
