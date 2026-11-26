"""Generate db/seed.sql: reference data from Takoua's sheets plus the Cologne pilot leads.

  data/reference/DACH_sources_by_state.xlsx -> regions, municipalities, sources
  data/leads/leads.csv + data/reference/Leads_evaluation.xlsx -> leads (with Takoua's verdicts)

Run after db/schema.sql:  python3 radar/seed_db.py && psql "$SUPABASE_DB_URL" -f db/seed.sql
The SQL is idempotent: re-running it does not create duplicates.
"""

import csv
import html
import json
import re
import unicodedata
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REF = ROOT / "data" / "reference"
OUT = ROOT / "db" / "seed.sql"
PIPELINE = "cologne pilot"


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
    s = unicodedata.normalize("NFKD", s.lower())
    return re.sub(r"[^a-z0-9]+", " ", "".join(c for c in s if not unicodedata.combining(c))).strip()


def yes(v):
    return v.strip().lower().startswith(("yes", "pilot"))


def region_ref(country, name):
    return f"(select id from regions where country_code = {q(country)} and name = {q(name)})"


def municipality_ref(country, region, name):
    return (f"(select id from municipalities where region_id = {region_ref(country, region)} "
            f"and name = {q(name)})")


# ------------------------------------------------------------------ reference data

ALIASES = {"cologne": "Köln", "munich": "München", "nuremberg": "Nürnberg"}


def source_country(kind):
    m = re.search(r"\((AT|CH)\)", kind)
    return m.group(1) if m else None


def reference_sql(book):
    out = ["-- ---------------------------------------------------------------- regions"]
    overview = book["Overview"]
    header = next(i for i, r in enumerate(overview) if r[:2] == ["State (sheet)", "Priority group"])
    for r in overview[header + 1:]:
        r += [""] * 8
        if not r[1] or r[0] == "Austria-Switzerland":
            continue
        out.append(
            "insert into regions (country_code, name, priority_group, why, research_status, main_source) values "
            f"('DE', {q(r[0])}, {q(r[1])}, {q(r[2])}, {q(r[3])}, {q(r[4])}) "
            "on conflict (country_code, name) do update set priority_group = excluded.priority_group, "
            "why = excluded.why, research_status = excluded.research_status, main_source = excluded.main_source;")

    munis, srcs = [], []
    for sheet, rows in book.items():
        if sheet == "Overview":
            continue
        country = None if sheet == "Austria-Switzerland" else "DE"
        note = next((r[0][6:] for r in rows if r[0].startswith("Note: ")), None)
        if country:
            out.append(f"update regions set note = {q(note)} where country_code = 'DE' and name = {q(sheet)};")
        section, names = None, []
        for r in rows:
            first = r[0]
            if re.match(r"^[ABC]\. ", first):
                section = first[0]
                continue
            r = r + [""] * 10
            if section == "B" and first.isdigit() and country:
                names.append(r[1])
                coverage = "crawling" if yes(r[6]) else "tested" if yes(r[5]) else "not started"
                munis.append(
                    "insert into municipalities (region_id, name, priority_rank, planning_links, main_link, "
                    "manually_tested, crawled_by_devs, has_example_data, notes, coverage_status) values "
                    f"({region_ref(country, sheet)}, {q(r[1])}, {int(first)}, {q(r[3])}, {q(r[4])}, "
                    f"{q(yes(r[5]))}, {q(r[6])}, {q(yes(r[7]))}, {q(r[8])}, {q(coverage)}) "
                    "on conflict (region_id, name) do update set priority_rank = excluded.priority_rank, "
                    "planning_links = excluded.planning_links, main_link = excluded.main_link, "
                    "manually_tested = excluded.manually_tested, crawled_by_devs = excluded.crawled_by_devs, "
                    "has_example_data = excluded.has_example_data, notes = excluded.notes;")
            elif section == "A" and r[1].startswith("http"):
                prefix = norm(re.split(r"[:(]", first)[0])
                city = next((n for n in names_all.get(sheet, []) if norm(n) == prefix or norm(n).startswith(prefix + " ")),
                            ALIASES.get(prefix.split()[0]) if prefix else None)
                if city and city not in names_all.get(sheet, []):
                    city = None
                c = country or source_country(r[2])
                muni = municipality_ref(country, sheet, city) if city and country else "null"
                region = region_ref(country, sheet) if country else "null"
                srcs.append(
                    "insert into sources (country_code, region_id, municipality_id, name, url, source_type, "
                    "what_it_gives, developer_named, assessment, crawled_by_devs, notes) values "
                    f"({q(c)}, {region}, {muni}, {q(first)}, {q(r[1])}, {q(r[2])}, {q(r[3])}, {q(r[4])}, "
                    f"{q(r[5])}, {q(r[6])}, {q(r[7])}) on conflict (url) do nothing;")
    out += ["", "-- ---------------------------------------------------------------- municipalities"] + munis
    out += ["", "-- ---------------------------------------------------------------- sources"] + srcs
    return out


def municipality_names(book):
    names = {}
    for sheet, rows in book.items():
        section = None
        for r in rows:
            if re.match(r"^[ABC]\. ", r[0]):
                section = r[0][0]
            elif section == "B" and r[0].isdigit() and len(r) > 1:
                names.setdefault(sheet, []).append(r[1])
    return names


# ------------------------------------------------------------------ Cologne leads

STAGE = {"initiated": 2, "early participation": 3, "early participation (ended)": 3,
         "draft published": 4, "draft published (ended)": 4, "adopted": 5}
VERDICT = {"E. Outside your criteria - your decision": "E. Outside criteria - keep and enrich"}


def units(s):
    nums = [int(n.replace(".", "")) for n in re.findall(r"\d[\d.]*", s or "")]
    if not nums:
        return None, None
    return min(nums), max(nums)


def floor_area(s):
    m = re.search(r"([\d.]+(?:,\d+)?)\s*m²", s or "")
    return float(m.group(1).replace(".", "").replace(",", ".")) if m else None


def leads_sql(book):
    verdicts = {}
    rows = book["Lead verdicts_Cologne_pilot"]
    head = rows[0]
    for r in rows[1:]:
        r += [""] * (len(head) - len(r))
        verdicts[r[0]] = dict(zip(head, r))

    out = ["", "-- ---------------------------------------------------------------- Cologne pilot leads",
           f"insert into import_batches (pipeline, file_name, status, finished_at) "
           f"select {q(PIPELINE)}, 'data/leads/leads.csv', 'committed', now() "
           f"where not exists (select 1 from import_batches where pipeline = {q(PIPELINE)} "
           f"and file_name = 'data/leads/leads.csv');"]
    batch = (f"(select id from import_batches where pipeline = {q(PIPELINE)} "
             f"and file_name = 'data/leads/leads.csv' order by id limit 1)")
    muni = municipality_ref("DE", "Nordrhein-Westfalen", "Köln")

    for row in csv.DictReader(open(ROOT / "data" / "leads" / "leads.csv", encoding="utf-8")):
        v = verdicts.get(row["rank"], {})
        lo, hi = units(v.get("Units") or row["units"])
        issues = v.get("Data issues found", "")
        if re.search(r"units value .*(typo|error)", issues, re.I):
            lo = hi = None   # Takoua flagged the extracted count as wrong; keep it in raw only
        rooms = bool(re.search(r"hotel rooms|Beherbergung", issues + v.get("Why", ""), re.I))
        verdict = VERDICT.get(v.get("Our verdict"), v.get("Our verdict")) or None
        district = re.search(r"\bin\s+(Köln[-\s][^,]+|Porz-[^,]+)", row["project_name"])
        vals = {
            "import_batch_id": batch, "dedupe_key": f"{PIPELINE}|DE|Köln|{norm(row['project_name'])}",
            "source_record_id": row["rank"], "raw": dict(row),
            "country_code": "DE", "state": "Nordrhein-Westfalen", "city": "Köln", "municipality_id": muni,
            "district": re.sub(r"-\s+", "-", district.group(1).strip()) if district else None,
            "address": row["address"], "project_name": row["project_name"],
            "project_type": v.get("Project type") or row["project_type"],
            "units_min": lo, "units_max": hi, "units_are_rooms": rooms,
            "floor_area_m2": floor_area(row["floor_area"]),
            "planning_stage_raw": row["planning_stage"], "project_stage": STAGE.get(row["planning_stage"]),
            "last_activity_date": row["published_at"],
            "developer_name": v.get("Developer") or row["developer_name"],
            "developer_group": v.get("Developer group") or row["developer_group"],
            "developer_type": v.get("Dev label (type)") or row["developer_type"],
            "landowner_name": row["landowner_name"], "architect_name": row["architect_name"],
            "contact_email": v.get("Company email") or row["contact_email"],
            "phone": v.get("Phone") or row["phone"], "website": v.get("Website") or row["website"],
            "managing_directors": row["managing_directors"], "contact_source": row["contact_source"],
            "verdict": verdict, "why": v.get("Why"), "next_action": v.get("Next action"),
            "data_issues": issues, "score": int(row["score"]),
            "score_breakdown": json.loads(row["score_breakdown"]) if row["score_breakdown"].startswith("{") else None,
            "source_url": row["source_url"], "source_title": row["source_title"],
            "other_sources": row["other_sources"].split(), "evidence": row["evidence"],
            "published_at": row["published_at"], "first_seen_at": row["first_seen_at"],
        }
        cols = ", ".join(vals)
        sql_vals = ", ".join(x if k in ("import_batch_id", "municipality_id") else q(x) for k, x in vals.items())
        updates = ", ".join(f"{k} = excluded.{k}" for k in vals if k not in ("dedupe_key", "first_seen_at", "import_batch_id"))
        out.append(f"insert into leads ({cols}) values ({sql_vals}) on conflict (dedupe_key) do update set {updates};")
    return out


def main():
    global names_all
    sources = read_xlsx(REF / "DACH_sources_by_state.xlsx")
    evaluation = read_xlsx(REF / "Leads_evaluation.xlsx")
    names_all = municipality_names(sources)
    lines = ["-- generated by radar/seed_db.py, do not edit by hand", "begin;", ""]
    lines += reference_sql(sources)
    lines += leads_sql(evaluation)
    lines += ["", "commit;", ""]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    n = lambda prefix: sum(1 for l in lines if l.startswith(prefix))
    print(f"wrote {OUT.relative_to(ROOT)}: {n('insert into regions')} regions, "
          f"{n('insert into municipalities')} municipalities, {n('insert into sources')} sources, "
          f"{n('insert into leads')} leads")


if __name__ == "__main__":
    main()
