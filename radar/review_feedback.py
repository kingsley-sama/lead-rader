"""Takoua's review of a delivered lead batch, read from her copy of the spreadsheet.

Her file (data/reference/Leads_Evaluation_2026-11-10.xlsx) is our export with two extra columns in
"Qualified A-B" ("Suggested verdict", "Feedback / correction") and row colours:
  green  approved: she enriches and contacts these herself
  yellow needs work: follow the feedback
  red    drop
plus a "feedback on proof" column in "Marketing check".

build_pilot_leads.py applies the result: her verdict replaces the classifier's (verdict_by = takoua), and
the colour, flags and feedback travel with the lead into the next export.

Usage:  python3 radar/review_feedback.py [file.xlsx]     prints the parsed review
"""

import re
import sys
from pathlib import Path

from xlsx_lite import read

ROOT = Path(__file__).resolve().parent.parent
DEFAULT = ROOT / "data" / "reference" / "Leads_Evaluation_2026-11-10.xlsx"
COLOURS = {"D1FAE5": "approved", "FEF3C7": "needs work", "FDE68A": "needs work", "FEE2E2": "drop"}


def parse_suggestion(raw):
    """'F (D5)' -> ('F', 'D5', []); 'B (stale)' -> ('B', None, ['stale']); 'Late stage' -> ('L', None, [])."""
    raw = (raw or "").strip()
    flags = [f.strip() for f in re.findall(r"\(([^)]*)\)?", raw) if f.strip()]
    code = next((m for f in flags for m in re.findall(r"\bD\d{1,2}\b", f)), None)
    if re.search(r"cancel", raw, re.I):
        code = code or "D7"
    if re.match(r"A candidate", raw, re.I):
        return None, None, ["A candidate"]          # keep the current verdict, note the upgrade path
    if re.match(r"late stage", raw, re.I):
        letter = "L"
    elif re.match(r"drop", raw, re.I):
        letter = "F"
    else:
        m = re.match(r"([A-F])\b", raw)
        letter = m.group(1) if m else None
    extra = re.split(r"\s*/\s*", re.sub(r"\(.*", "", raw))[1:]   # 'E / check' -> ['check']
    flags = [f for f in flags if not re.fullmatch(r"D\d{1,2}", f)] + [e for e in extra if e]
    return letter, code, flags


def load(path=DEFAULT):
    if not Path(path).exists():
        return {}
    wb = read(path)
    review = {}
    sheet = wb["Qualified A-B"]["cells"]
    head = {sheet[(1, k)][0]: k for k in range(1, 80) if (1, k) in sheet}
    fb_col = next(k for h, k in head.items() if h and h.startswith("Feedback"))
    last_row = max(r for r, _ in sheet)
    for r in range(2, last_row + 1):
        city, project = sheet.get((r, head["City"]), (None,))[0], sheet.get((r, head["Project"]), (None,))[0]
        if not city or not project:
            continue
        colours = {COLOURS.get(fill) for (row, _), (_, fill) in sheet.items() if row == r and fill}
        status = "drop" if "drop" in colours else "needs work" if "needs work" in colours else \
            "approved" if "approved" in colours else None
        raw = sheet.get((r, head["Suggested verdict"]), (None,))[0]
        letter, code, flags = parse_suggestion(raw)
        review[(city, project)] = {"status": status, "suggested": raw, "verdict": letter, "drop_code": code,
                                   "flags": flags, "feedback": sheet.get((r, fb_col), (None,))[0]}
    mk = wb.get("Marketing check", {}).get("cells", {})
    mhead = {mk[(1, k)][0]: k for k in range(1, 40) if (1, k) in mk}
    if "feedback on proof" in mhead:
        for r in range(2, max(r for r, _ in mk) + 1):
            fb = mk.get((r, mhead["feedback on proof"]), (None,))[0]
            if fb:
                key = (mk[(r, mhead["City"])][0], mk[(r, mhead["Project"])][0])
                review.setdefault(key, {"status": None, "suggested": None, "verdict": None, "drop_code": None,
                                        "flags": [], "feedback": None})["proof_feedback"] = fb
    return review


if __name__ == "__main__":
    rv = load(sys.argv[1] if len(sys.argv) > 1 else DEFAULT)
    for (city, project), r in rv.items():
        print(f"{r['status'] or '-':10} {city[:9]:9} {r['verdict'] or '=':2} {r['drop_code'] or '':4} "
              f"{','.join(r['flags'])[:30]:30} {project[:45]}")
