"""Export the pilot leads as a shareable spreadsheet for Takoua.

Reads data/pilot/leads.json, marketing.json and developers.json and writes
data/pilot/Lead_Radar_Pilot_<date>.xlsx with these sheets:

  Summary          leads per city and verdict, enrichment progress, how to read the file
  Qualified A-B    the leads to look at first
  All leads        every lead in the 5 cities, one row each
  Enrichment to-do what each A-E lead is still missing
  Marketing check  per-lead result of the online check with the proof link
  Criteria         Takoua's verdicts, drop codes, size bands and stages as applied

The sheet is written as a flat OpenDocument file and converted to .xlsx with LibreOffice
(soffice --headless), so no Python packages are needed.

Usage:  python3 radar/export_sheet.py
"""

import json
import subprocess
from collections import Counter
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

from build_pilot_leads import is_clean
from review_feedback import load as load_review

ROOT = Path(__file__).resolve().parent.parent
PILOT = ROOT / "data" / "pilot"
CRITERIA = json.loads((ROOT / "config" / "criteria.json").read_text())
CITIES = [c["city"] for c in json.loads((ROOT / "config" / "pilot_cities.json").read_text())["cities"]]
STAGE = {s["stage"]: s["label"] for s in CRITERIA["project_stages"]}

LEAD_COLUMNS = [
    ("City", lambda l: l["city"]), ("State", lambda l: l["state"]),
    ("Verdict", lambda l: l.get("verdict")), ("Verdict by", lambda l: l.get("verdict_by")),
    ("Project", lambda l: l["project_name"]), ("District", lambda l: l.get("district")),
    ("Address", lambda l: l.get("address")), ("Plan ref.", lambda l: l.get("planning_reference")),
    ("Developer", lambda l: l.get("developer_name")), ("Developer group", lambda l: l.get("developer_group")),
    ("Developer type", lambda l: l.get("developer_type")), ("Project type", lambda l: l.get("project_type")),
    ("Type priority", lambda l: l.get("type_priority")),
    ("Homes (min)", lambda l: l.get("units_min")), ("Homes (max)", lambda l: l.get("units_max")),
    ("Units are hotel rooms", lambda l: "yes" if l.get("units_are_rooms") else None),
    ("Size priority", lambda l: l.get("size_priority")),
    ("Stage", lambda l: f"{l['project_stage']} {STAGE.get(l['project_stage'], '')}" if l.get("project_stage") else None),
    ("Stage as written", lambda l: l.get("planning_stage_raw")), ("Last activity", lambda l: l.get("last_activity_date")),
    ("Next re-check", lambda l: l.get("next_recheck_at")),
    ("Tenure", lambda l: l.get("tenure")), ("Marketing status", lambda l: l.get("marketing_status")),
    ("Marketing proof", lambda l: l.get("marketing_url")), ("Project website", lambda l: l.get("project_website")),
    ("Public involvement", lambda l: l.get("public_involvement")), ("Exclusion treatment", lambda l: l.get("exclusion_treatment")),
    ("Drop code", lambda l: l.get("drop_code")), ("Why", lambda l: l.get("why")),
    ("Next action", lambda l: l.get("next_action")),
    ("Still missing", lambda l: ", ".join(l.get("enrichment_needs") or []) or None),
    ("Data issues", lambda l: l.get("data_issues")),
    ("Contact email", lambda l: l.get("contact_email")), ("Phone", lambda l: l.get("phone")),
    ("Company website", lambda l: l.get("website")), ("Source", lambda l: l.get("source_url")),
]


def source_type(l):
    t = l.get("source_title") or ""
    u = l.get("source_url") or ""
    return ("news / developer page" if t.startswith("web search") else "Frankfurt planAS" if "planas" in u
            else "council papers (OParl)" if "oparl" in u else "city planning documents")


REVIEW_COLUMNS = [
    ("New since 10 Nov review", lambda l: "new" if not l.get("takoua_review") else None),
    ("Takoua 10 Nov", lambda l: l.get("takoua_review")),
    ("Her feedback (10 Nov)", lambda l: l.get("takoua_feedback")),
    ("Suggested verdict", lambda l: None), ("Feedback / correction", lambda l: None),
]
EXTRA_COLUMNS = [
    ("Lead source", source_type),
    ("Same developer, other leads", lambda l: l.get("same_developer_leads")),
]


def cell(v, bold=False):
    if v is None or v == "" or v == []:
        return "<table:table-cell/>"
    style = ' table:style-name="bold"' if bold else ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f'<table:table-cell{style} office:value-type="float" office:value="{v}"><text:p>{v}</text:p></table:table-cell>'
    s = str(v)
    if s.startswith("http"):
        u = escape(s, {'"': "&quot;"})
        return (f'<table:table-cell office:value-type="string"><text:p><text:a xlink:type="simple" xlink:href="{u}">'
                f'{escape(s)}</text:a></text:p></table:table-cell>')
    return f'<table:table-cell{style} office:value-type="string"><text:p>{escape(s[:5000])}</text:p></table:table-cell>'


def table(name, header, rows, widths=None):
    cols = "".join(f'<table:table-column table:style-name="w{w}"/>' for w in (widths or [18] * len(header)))
    head = "<table:table-row>" + "".join(cell(h, bold=True) for h in header) + "</table:table-row>"
    body = "".join("<table:table-row>" + "".join(cell(v) for v in r) + "</table:table-row>" for r in rows)
    return f'<table:table table:name="{escape(name)}">{cols}{head}{body}</table:table>'


def lead_rows(leads, columns=None):
    return [[f(l) for _, f in (columns or LEAD_COLUMNS)] for l in leads]


def main():
    leads = json.loads((PILOT / "leads.json").read_text())
    marketing = json.loads((PILOT / "marketing.json").read_text()) if (PILOT / "marketing.json").exists() else {}
    developers = json.loads((PILOT / "developers.json").read_text()) if (PILOT / "developers.json").exists() else {}
    order = {c: i for i, c in enumerate(CITIES)}
    leads.sort(key=lambda l: (order.get(l["city"], 9), l.get("verdict") or "Z", -(l.get("units_max") or 0)))
    header = [h for h, _ in LEAD_COLUMNS]
    widths = [12, 14, 26, 10, 40, 18, 30, 10, 30, 30, 18, 22, 8, 8, 8, 8, 8, 26, 22, 12, 12, 14, 18, 36, 36,
              18, 12, 8, 40, 36, 36, 40, 26, 18, 30, 40]

    # Summary
    summary = [[f"Lead Radar: {len({l['city'] for l in leads})} cities", None], ["Run date", date.today().isoformat()],
               ["Prepared by", "Kingsley Francis, Olawale Ojo"], [None, None],
               ["City", "Leads", "A", "B", "C", "L", "D", "E", "F", "Clean", "Marketing checked", "Developer researched"]]
    for city in CITIES:
        mine = [l for l in leads if l["city"] == city]
        v = Counter((l.get("verdict") or "?")[0] for l in mine)
        if not mine:
            continue
        summary.append([city, len(mine)] + [v[x] for x in "ABCLDEF"] + [sum(1 for l in mine if is_clean(l))]
                       + [sum(1 for l in mine if l.get("marketing_checked_at")),
                          sum(1 for l in mine if l["dedupe_key"] in developers)])
    v = Counter((l.get("verdict") or "?")[0] for l in leads)
    summary.append(["Total", len(leads)] + [v[x] for x in "ABCLDEF"] + [sum(1 for l in leads if is_clean(l))]
                   + [len(marketing), len(developers)])
    mk = Counter(x["marketing_status"] for x in marketing.values())
    summary += [[None, None], ["Marketing check results", ", ".join(f"{k}: {n}" for k, n in mk.most_common())],
                ["Developer research", f"{sum(1 for x in developers.values() if x.get('found'))} developers found for {len(developers)} leads"],
                [None, None], ["How to read this file", None],
                ["Verdict by = takoua", "Your own verdict from Leads_evaluation.xlsx (Köln). Kept as you set it."],
                ["Verdict by = classifier", "Set by the pipeline from your criteria (other cities). Please correct any you disagree with."],
                ["Still missing", "What the lead needs before it can be A or B; drives the next enrichment run."],
                ["Data issues", "Problems found and cleaned (scraped menu text, jobs pages, role mailboxes, marketing found on an A lead)."],
                ["Criteria sheet", "Your rules as the pipeline applies them."],
                ["Clean leads (tab Qualified A-B)", "A or B, not a duplicate, not stale, marketing not disputed, not dropped in your review."],
                ["New since 10 Nov review", "Leads you have not seen yet. The empty 'Suggested verdict' and 'Feedback / correction' columns are for your review, as last time."],
                ["Held out", "A-B leads not counted as clean: stale (no planning activity since 2023) or the two marketing checks disagree."],
                ["L. Late stage", "Marketing has started (your rule from the 10 Nov review): late pitch at most."]]

    qualified = sorted((l for l in leads if is_clean(l)),
                       key=lambda l: (bool(l.get("takoua_review")), l["verdict"][0], order.get(l["city"], 99),
                                      -(l.get("units_max") or 0)))   # new leads first
    held_out = [l for l in leads if (l.get("verdict") or "?")[0] in "AB" and not is_clean(l)
                and not l.get("duplicate_of") and l.get("takoua_review") != "drop"]
    qcols = REVIEW_COLUMNS + LEAD_COLUMNS + EXTRA_COLUMNS
    hcols = [("Held out because", lambda l: "; ".join(filter(None, ["stale" if l.get("stale") else None,
              "marketing checks disagree" if l.get("marketing_disputed") else None])))] + LEAD_COLUMNS + EXTRA_COLUMNS
    todo = [[l["city"], l.get("verdict"), l["project_name"], l.get("developer_group") or l.get("developer_name"),
             l.get("units_max"), ", ".join(l.get("enrichment_needs") or [])]
            for l in leads if (l.get("verdict") or "?")[0] in "ABCDE" and l.get("enrichment_needs")]
    by_key = {l["dedupe_key"]: l for l in leads}
    mrows = []
    for k, m in marketing.items():
        l = by_key.get(k)
        if not l:
            continue
        proof = next((f for f in m["findings"] if f["channel"] != "news"), (m["findings"] or [None])[0])
        mrows.append([l["city"], l.get("verdict"), l["project_name"], m["marketing_status"], m["tenure"],
                      m.get("project_website"), proof["channel"] if proof else None, proof["url"] if proof else None,
                      proof["snippet"] if proof else None,
                      "yes" if m.get("has_renders") else ("no" if m.get("has_renders") is False else None),
                      "yes" if m.get("has_3d_tour") else ("no" if m.get("has_3d_tour") is False else None),
                      "yes" if m.get("has_flatfinder") else ("no" if m.get("has_flatfinder") is False else None),
                      m.get("checked_at", "")[:10]])
    mrows.sort(key=lambda r: (order.get(r[0], 9), r[1] or "Z"))

    crit = [["Verdicts", None, None]] + [[k, v, None] for k, v in CRITERIA["verdicts"].items()]
    crit += [[None, None, None], ["Drop list", None, None]] + [[d["code"], d["label"], d.get("rule") or d.get("pattern")] for d in CRITERIA["drop_list"]]
    crit += [[None, None, None], ["Conditional exclusion", None, None]] + [[c["characteristic"], c["treatment"], c["pattern"]] for c in CRITERIA["conditional_exclusion"]]
    crit += [[None, None, None], ["Developer categories", None, None]] + [[c["category"], CRITERIA["verdicts"][c["verdict"]], c["pattern"]] for c in CRITERIA["developer_categories"]]
    crit += [[None, None, None], ["Size priority", None, None]] + [[f"{s['min_units']}+ homes", s["priority"], s["treatment"]] for s in CRITERIA["size_priority"]]
    crit += [[None, None, None], ["Stages", None, None]] + [[s["stage"], s["label"], f"re-check every {s['recheck_days']} days · {s['action']}" if s["recheck_days"] else s["action"]] for s in CRITERIA["project_stages"]]

    sheets = [
        table("Summary", summary[0], summary[1:], [28, 60, 6, 6, 6, 6, 6, 6, 18, 20]),
        table("Qualified A-B", [h for h, _ in qcols], lead_rows(qualified, qcols), [12, 12, 40, 14, 30] + widths + [22, 40]),
        table("Held out", [h for h, _ in hcols], lead_rows(held_out, hcols), [24] + widths + [22, 40]),
        table("All leads", header, lead_rows(leads), widths),
        table("Enrichment to-do", ["City", "Verdict", "Project", "Developer", "Homes", "Still missing"], todo, [14, 28, 50, 34, 8, 60]),
        table("Marketing check", ["City", "Verdict", "Project", "Status", "Tenure", "Project website", "Proof channel",
                                  "Proof link", "Quote", "Renders", "3D tour", "Flat finder", "Checked"], mrows,
              [14, 28, 46, 20, 16, 36, 18, 40, 50, 8, 8, 10, 12]),
        table("Criteria", ["Item", "Meaning / priority", "Rule"], crit, [28, 44, 90]),
    ]
    styles = ('<office:automatic-styles><style:style style:name="bold" style:family="table-cell">'
              '<style:text-properties fo:font-weight="bold"/></style:style>'
              + "".join(f'<style:style style:name="w{w}" style:family="table-column"><style:table-column-properties '
                        f'style:column-width="{w * 0.21:.2f}cm"/></style:style>'
                        for w in sorted({w for w in widths + [6, 8, 10, 12, 14, 16, 18, 20, 28, 34, 36, 40, 44, 46, 50, 60, 90]}))
              + "</office:automatic-styles>")
    doc = ('<?xml version="1.0" encoding="UTF-8"?><office:document '
           'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
           'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" '
           'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
           'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
           'xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0" '
           'xmlns:xlink="http://www.w3.org/1999/xlink" '
           'office:version="1.2" office:mimetype="application/vnd.oasis.opendocument.spreadsheet">'
           f'{styles}<office:body><office:spreadsheet>{"".join(sheets)}</office:spreadsheet></office:body></office:document>')
    name = f"Lead_Radar_Pilot_{date.today():%Y-%m-%d}"
    fods = PILOT / f"{name}.fods"
    fods.write_text(doc, encoding="utf-8")
    subprocess.run(["soffice", "--headless", "--convert-to", "xlsx", "--outdir", str(PILOT), str(fods)],
                   check=True, capture_output=True, timeout=300)
    fods.unlink()
    print(f"wrote data/pilot/{name}.xlsx: {len(qualified)} qualified, {len(leads)} leads, "
          f"{len(todo)} to-do rows, {len(mrows)} marketing checks")


if __name__ == "__main__":
    main()
