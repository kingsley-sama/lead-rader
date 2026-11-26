"""Refresh section 3 of data/pilot/call_brief.md with the current numbers from data/pilot/leads.json.

Usage:  python3 radar/brief_numbers.py
"""

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PILOT = ROOT / "data" / "pilot"
BRIEF = PILOT / "call_brief.md"
CITIES = [c["city"] for c in json.loads((ROOT / "config" / "pilot_cities.json").read_text())["cities"]]


def main():
    leads = json.loads((PILOT / "leads.json").read_text())
    marketing = json.loads((PILOT / "marketing.json").read_text()) if (PILOT / "marketing.json").exists() else {}
    developers = json.loads((PILOT / "developers.json").read_text()) if (PILOT / "developers.json").exists() else {}

    rows = ["| City | Leads | A | B | C | D | E | F | Marketing checked | Developer researched |", "|---|---|---|---|---|---|---|---|---|---|"]
    for city in CITIES:
        mine = [l for l in leads if l["city"] == city]
        v = Counter((l.get("verdict") or "?")[0] for l in mine)
        rows.append(f"| {city} | {len(mine)} | " + " | ".join(str(v[x]) for x in "ABCDEF")
                    + f" | {sum(1 for l in mine if l.get('marketing_checked_at'))}"
                    + f" | {sum(1 for l in mine if l['dedupe_key'] in developers)} |")
    tot = Counter((l.get("verdict") or "?")[0] for l in leads)
    rows.append(f"| **Total** | **{len(leads)}** | " + " | ".join(f"**{tot[x]}**" for x in "ABCDEF")
                + f" | **{len(marketing)}** | **{len(developers)}** |")

    ab = [l for l in leads if (l.get("verdict") or "?")[0] in "AB"]
    ab.sort(key=lambda l: (l["verdict"], -(l.get("units_max") or 0)))
    top = ["| City | Verdict | Project | Developer | Homes | Stage | Marketing | Tenure |", "|---|---|---|---|---|---|---|---|"]
    for l in ab[:25]:
        top.append(f"| {l['city']} | {l['verdict'][:1]} | {l['project_name'][:45]} | {(l.get('developer_group') or l.get('developer_name') or '-')[:30]} "
                   f"| {l.get('units_max') or '-'} | {l.get('project_stage') or '-'} | {l.get('marketing_status') or 'unknown'} | {l.get('tenure') or 'unknown'} |")

    mk = Counter(v["marketing_status"] for v in marketing.values())
    found = sum(1 for v in developers.values() if v.get("found"))
    needs = Counter(n for l in leads if (l.get("verdict") or "?")[0] in "ABCDE" for n in l.get("enrichment_needs") or [])
    cost_tokens = sum((v.get("usage") or {}).get("input_tokens") or 0 for v in list(marketing.values()) + list(developers.values()))
    searches = sum(v.get("web_searches") or 0 for v in list(marketing.values()) + list(developers.values()))

    section = "\n".join([
        f"## 3. Numbers for the call", "",
        f"_Refreshed {datetime.now():%Y-%m-%d %H:%M} by radar/brief_numbers.py._", "",
        "### Leads per city and verdict", "", *rows, "",
        f"Marketing check results so far: " + ", ".join(f"{k} {n}" for k, n in mk.most_common()) + ".",
        f"Developer research: {found} developers found for {len(developers)} researched leads.",
        f"Enrichment still open on A–E leads: " + ", ".join(f"{k} {n}" for k, n in needs.most_common(6)) + ".",
        f"Paid enrichment so far: {cost_tokens:,} input tokens and {searches} web searches.", "",
        "### Top qualified leads (A then B, largest first)", "", *top, "",
        "Full lists: `data/pilot/leads.csv`, `data/pilot/enrichment_todo.csv`, `data/pilot/coverage_report.md`.", "",
    ])
    text = BRIEF.read_text()
    text = re.sub(r"## 3\. Numbers for the call.*?(?=## 4\.)", section, text, flags=re.S)
    BRIEF.write_text(text)
    print(f"brief updated: {len(leads)} leads, {len(ab)} A/B")


if __name__ == "__main__":
    main()
