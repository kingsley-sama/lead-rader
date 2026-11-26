"""Generate db/seed_leads.sql: the Cologne pilot leads with Takoua's verdicts, for the Supabase leads table.

  data/leads/leads.csv + data/reference/Leads_evaluation.xlsx -> leads

Nothing is applied here. To load, after db/leads.sql has been created once:
  python3 radar/seed_db.py && psql "$SUPABASE_DB_URL" -f db/seed_leads.sql
The SQL is idempotent: re-running it updates rows instead of duplicating them.
The earlier 25-table version of this script is kept in db/later/seed_full.py.
"""

import csv
import html
import json
import re
import unicodedata
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "db" / "seed_leads.sql"
PIPELINE = "cologne pilot"
IMPORT_RUN = "2026-10-22 data/leads/leads.csv"


# ------------------------------------------------------------------ xlsx (stdlib only)

def read_xlsx(path):
    """{sheet name: [[cell, ...], ...]} with empty cells as ''."""
    z = zipfile.ZipFile(path)
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode(), re.S):
            shared.append(html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))))
    book = z.read("xl/workbook.xml").decode()
    rels = z.read("xl/_rels/workbook.xml.rels").decode()
    target = {}
    for rel in re.findall(r"<Relationship [^>]*>", rels):
        target[re.search(r'Id="([^"]+)"', rel).group(1)] = re.search(r'Target="([^"]+)"', rel).group(1)
    sheets = {}
    for name, rid in re.findall(r'<sheet [^>]*name="([^"]+)"[^>]*r:id="([^"]+)"', book):
        xml = z.read("xl/" + target[rid].lstrip("/").removeprefix("xl/")).decode()
        rows = []
        for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S):
            cells = {}
            for attrs, body in re.findall(r"<c ([^>]*?)(?:/>|>(.*?)</c>)", row, re.S):
                col = re.search(r'r="([A-Z]+)', attrs).group(1)
                kind = re.search(r't="(\w+)"', attrs)
                value = re.search(r"<v>(.*?)</v>", body or "", re.S)
                if kind and kind.group(1) == "s" and value:
                    text = shared[int(value.group(1))]
                elif kind and kind.group(1) == "inlineStr":
                    text = "".join(re.findall(r"<t[^>]*>(.*?)</t>", body, re.S))
                else:
                    text = value.group(1) if value else ""
                cells[ord(col) - 65] = html.unescape(text).strip()
            if any(cells.values()):
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
        sheets[html.unescape(name)] = rows
    return sheets


# ------------------------------------------------------------------ helpers

def q(v):
    if v is None or v == "":
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "array[" + ", ".join(q(x) for x in v) + "]::text[]" if v else "'{}'::text[]"
    if isinstance(v, dict):
        return q(json.dumps(v, ensure_ascii=False)) + "::jsonb"
    return "'" + str(v).replace("'", "''") + "'"


def norm(s):
    s = unicodedata.normalize("NFKD", s.lower().replace("ß", "ss"))
    return re.sub(r"[^a-z0-9]+", " ", "".join(c for c in s if not unicodedata.combining(c))).strip()


def dedupe_key(name):
    return f"{PIPELINE}|DE|Köln|{norm(name)}"


# ------------------------------------------------------------------ Takoua's rules

STAGE = {"initiated": 2, "early participation": 3, "early participation (ended)": 3,
         "draft published": 4, "draft published (ended)": 4, "adopted": 5}
VERDICT = {"E. Outside your criteria - your decision": "E. Outside criteria - keep and enrich"}

# drop codes for F leads, derived from the reason in her "Why" column; no match -> left empty
DROP_CODES = [
    ("D1", r"rail infrastructure|ICE terminal"),
    ("D2", r"School site|university campus"),
    ("D3", r"own use|own business use|headquarters|retailer|Lidl retail"),
    ("D5", r"club culture|protection plan|Zoning change|no development project"),
    ("D6", r"Car dealership"),
]


def size_priority(units, rooms):
    """Sheet "Project size prioritisation", residential units only."""
    if not units or rooms:
        return None
    return "P1" if units >= 50 else "P2" if units >= 20 else "P3" if units >= 10 else "P4"


def units(s):
    nums = [int(n.replace(".", "")) for n in re.findall(r"\d[\d.]*", s or "")]
    return (min(nums), max(nums)) if nums else (None, None)


def floor_area(s):
    m = re.search(r"([\d.]+(?:,\d+)?)\s*m²", s or "")
    return float(m.group(1).replace(".", "").replace(",", ".")) if m else None


# ------------------------------------------------------------------ main

def cologne_leads():
    """The Cologne pilot leads as `leads` column dicts, with Takoua's verdicts."""
    sheet = read_xlsx(ROOT / "data" / "reference" / "Leads_evaluation.xlsx")["Lead verdicts_Cologne_pilot"]
    head = sheet[0]
    verdicts = {r[0]: dict(zip(head, r + [""] * (len(head) - len(r)))) for r in sheet[1:]}
    names, out = {}, []
    for row in csv.DictReader(open(ROOT / "data" / "leads" / "leads.csv", encoding="utf-8")):
        names[row["rank"]] = row["project_name"]
        v = verdicts.get(row["rank"], {})
        issues = v.get("Data issues found", "")
        why = v.get("Why", "")
        lo, hi = units(v.get("Units") or row["units"])
        if re.search(r"units value .*(typo|error)", issues, re.I):
            lo = hi = None   # Takoua flagged the extracted count as wrong; it stays in raw
        rooms = bool(re.search(r"hotel rooms|Beherbergung", issues + why, re.I))
        verdict = VERDICT.get(v.get("Our verdict"), v.get("Our verdict")) or None
        drop = next((code for code, pat in DROP_CODES if re.search(pat, why, re.I)), None) \
            if verdict == "F. Not qualified" else None
        duplicate_of = None
        dup = re.search(r"Same project as #(\d+)", issues)
        if dup and dup.group(1) in names:   # the original comes earlier in the list
            drop = "D9"
            duplicate_of = dedupe_key(names[dup.group(1)])
        district = re.search(r"\bin\s+(Köln[-\s][^,]+|Porz-[^,]+)", row["project_name"])

        vals = {
            "dedupe_key": dedupe_key(row["project_name"]), "pipeline": PIPELINE, "import_run": IMPORT_RUN,
            "source_record_id": row["rank"], "raw": dict(row),
            "country_code": "DE", "state": "Nordrhein-Westfalen", "city": "Köln",
            "district": re.sub(r"-\s+", "-", district.group(1).strip()) if district else None,
            "address": row["address"], "project_name": row["project_name"],
            "project_type": v.get("Project type") or row["project_type"],
            "units_min": lo, "units_max": hi, "units_are_rooms": rooms,
            "floor_area_m2": floor_area(row["floor_area"]), "size_priority": size_priority(hi, rooms),
            "project_stage": STAGE.get(row["planning_stage"]), "planning_stage_raw": row["planning_stage"],
            "last_activity_date": row["published_at"],
            "developer_name": v.get("Developer") or row["developer_name"],
            "developer_group": v.get("Developer group") or row["developer_group"],
            "developer_type": v.get("Dev label (type)") or row["developer_type"],
            "landowner_name": row["landowner_name"], "architect_name": row["architect_name"],
            "contact_email": v.get("Company email") or row["contact_email"],
            "phone": v.get("Phone") or row["phone"], "website": v.get("Website") or row["website"],
            "managing_directors": row["managing_directors"], "contact_source": row["contact_source"],
            "verdict": verdict, "verdict_by": "takoua" if verdict else None,
            "drop_code": drop, "duplicate_of": duplicate_of,
            "score": int(row["score"]),
            "score_breakdown": {k: int(n) for k, n in re.findall(r"(\w+)=(\d+)", row["score_breakdown"])} or None,
            "why": why, "next_action": v.get("Next action"), "data_issues": issues,
            "source_url": row["source_url"], "source_title": row["source_title"],
            "other_sources": row["other_sources"].split(), "evidence": row["evidence"],
            "published_at": row["published_at"], "first_seen_at": row["first_seen_at"],
        }
        out.append(vals)
    return out


def insert_sql(vals):
    """One idempotent upsert. duplicate_of holds the original's dedupe_key and is resolved in SQL."""
    vals = {k: v for k, v in vals.items() if not k.startswith("_")}
    cols = ", ".join(vals)
    sql_vals = ", ".join(f"(select id from leads where dedupe_key = {q(x)})" if k == "duplicate_of" and x else q(x)
                         for k, x in vals.items())
    updates = ", ".join(f"{k} = excluded.{k}" for k in vals if k not in ("dedupe_key", "first_seen_at"))
    return f"insert into leads ({cols}) values ({sql_vals}) on conflict (dedupe_key) do update set {updates}, updated_at = now();"


def write_sql(path, leads, generator):
    """Originals before duplicates, so duplicate_of always resolves."""
    leads = sorted(leads, key=lambda l: bool(l.get("duplicate_of")))
    lines = [f"-- generated by {generator}, do not edit by hand", "begin;", ""]
    lines += [insert_sql(l) for l in leads] + ["", "commit;", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return len(leads)


def main():
    n = write_sql(OUT, cologne_leads(), "radar/seed_db.py")
    print(f"wrote {OUT.relative_to(ROOT)}: {n} leads")


if __name__ == "__main__":
    main()
