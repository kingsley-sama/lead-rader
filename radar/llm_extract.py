"""LLM fact extraction for the Cologne lead candidates (Phase A brief, step 4).

For every candidate that survives the relevance filter in build_leads.py, send
the useful document text (justifications, notices, design docs, press
segments, expert-report cover pages) to Claude and get back a strict JSON
record with a supporting quote for every fact. Unknown values stay null.

Results are cached in data/llm_facts.json keyed by project and content hash,
so re-runs only process new or changed projects. build_leads.py merges them.

Uses the OpenAI Chat Completions API with a strict JSON schema (stdlib only).
The key is read from OPENAI_API_KEY or the project's .env file.

Usage:  python3 radar/llm_extract.py [--model gpt-5.4-mini] [--limit N] [--only NAME ...]
                                     [--full-text] [--dry-run] [--force]
Then:   python3 radar/build_leads.py

By default only the paragraphs around developer / housing keywords are sent
(--full-text sends whole documents, ~5-10x more tokens).
"""

import argparse
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from build_leads import (DATA, build_records, exclusion_reason, load, merge_duplicates,
                         project_text)

DEFAULT_MODEL = "gpt-5.4-mini"
API_URL = "https://api.openai.com/v1/chat/completions"
MAX_CHARS = 150_000  # per project; larger inputs are cut and flagged, never silently
KEYWORDS = re.compile(r"Vorhabenträger|Projektentwickler|Investor|Bauherr|Eigentümer|Auftraggeber|"
                      r"GmbH|AG\b|KG\b|Wohneinheiten|Wohnungen|Geschossfläche|BGF|Hektar|"
                      r"Baubeginn|Fertigstellung|Architekt|Siegerentwurf|Anlass", re.I)
OUT = DATA / "llm_facts.json"

SYSTEM = """You extract facts about building projects from German municipal planning records
(Bebauungspläne, Flächennutzungsplan changes, public notices, press releases, expert reports).

Rules:
- Use only what the documents state. If a fact is not explicitly supported, return null.
- developer_name is the private company that develops the project: the Vorhabenträger(in),
  Projektentwickler(in) or Investor(in). If the site was sold or the sponsor changed, use the
  current one. Do not confuse the developer with the landowner, the architect, engineering or
  survey firms that wrote reports, utilities, or the city itself.
- Give the full legal company name as written (e.g. "BONAVA Wohnbau GmbH").
- units_min / units_max: number of homes (Wohnungen / Wohneinheiten) planned for THIS project.
  Ignore city-wide statistics and housing-demand figures. Use the same value for both when a
  single number is given.
- Every non-null fact needs an evidence entry with a short verbatim German quote and the
  document label it came from.
- is_private_development: true only if a private developer, investor or sponsor is involved
  and the project includes residential, office, hotel or mixed-use buildings."""

NULLABLE_STR = {"type": ["string", "null"]}
NULLABLE_INT = {"type": ["integer", "null"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "developer_name": NULLABLE_STR,
        "developer_role": {"type": ["string", "null"],
                           "description": "German term used, e.g. Vorhabenträgerin, Investor"},
        "landowner_name": NULLABLE_STR,
        "architect_name": NULLABLE_STR,
        "project_type": {"type": ["string", "null"],
                         "description": "residential | office | hotel | mixed-use | commercial | other"},
        "units_min": NULLABLE_INT,
        "units_max": NULLABLE_INT,
        "floor_area": {"type": ["string", "null"], "description": "with unit, e.g. '18.000 m² BGF'"},
        "site_area": {"type": ["string", "null"], "description": "e.g. '2,7 ha'"},
        "address": {"type": ["string", "null"], "description": "street / area and district, approximate"},
        "planning_stage": NULLABLE_STR,
        "expected_construction_start": NULLABLE_STR,
        "key_dates": {"type": "array", "items": {
            "type": "object",
            "properties": {"date": {"type": "string"}, "event": {"type": "string"}},
            "required": ["date", "event"], "additionalProperties": False}},
        "is_private_development": {"type": "boolean"},
        "evidence": {"type": "array", "items": {
            "type": "object",
            "properties": {"field": {"type": "string"}, "quote": {"type": "string"},
                           "document": {"type": "string"}},
            "required": ["field", "quote", "document"], "additionalProperties": False}},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["developer_name", "developer_role", "landowner_name", "architect_name",
                 "project_type", "units_min", "units_max", "floor_area", "site_area", "address",
                 "planning_stage", "expected_construction_start", "key_dates",
                 "is_private_development", "evidence", "confidence"],
    "additionalProperties": False,
}


def relevant_paragraphs(text, window=1):
    """Only the paragraphs that mention a keyword, plus their neighbours."""
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n(?=[A-ZÄÖÜ0-9])", text) if p.strip()]
    keep = set()
    for i, p in enumerate(paras):
        if KEYWORDS.search(p):
            keep.update(range(max(0, i - window), min(len(paras), i + window + 1)))
    return "\n".join(paras[i] for i in sorted(keep))


def candidate_input(r, full_text=False):
    """Labelled document text for one project, plus whether it had to be cut."""
    trim = (lambda t: t) if full_text else relevant_paragraphs
    parts = [f"PROJECT: {r['project_name']}",
             "SOURCES: " + ", ".join(s["url"] for s in r["sources"]),
             f"[City page / portal]\n{r['page_text']}"]
    if r["portal"]:
        parts.append(f"[Participation portal description]\n{r['portal']['description']}")
    for d in r["docs"]:
        if d["kind"] in ("justification", "notice", "design", "press"):
            body = trim(d["text"])
        elif d["kind"] in ("report", "other"):
            body = trim(d["text"][:4000])
        else:
            continue
        if body.strip():
            parts.append(f"[{d['kind']}: {d['label']}]\n{body}")
    text = "\n\n".join(parts)
    return text[:MAX_CHARS], len(text) > MAX_CHARS


def api_key():
    if os.environ.get("OPENAI_API_KEY"):
        return os.environ["OPENAI_API_KEY"]
    env = Path(__file__).resolve().parent.parent / ".env"
    for line in env.read_text().splitlines() if env.exists() else []:
        m = re.match(r"\s*OPENAI_API_KEY\s*=\s*['\"]?([^'\"\s]+)", line)
        if m:
            return m.group(1)
    raise SystemExit("OPENAI_API_KEY not found in the environment or .env")


def extract(key, model, text, retries=3):
    """One structured-output call. Returns (facts, usage)."""
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}],
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "project_facts", "strict": True, "schema": SCHEMA}},
    }).encode()
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(API_URL, data=body, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            if e.code in (429, 500, 502, 503) and attempt < retries:
                time.sleep(10 * attempt)
                continue
            raise RuntimeError(f"HTTP {e.code}: {detail}")
        except (urllib.error.URLError, TimeoutError) as e:  # network blips: wait and retry
            if attempt == retries:
                raise RuntimeError(f"network: {e}")
            time.sleep(15 * attempt)
    choice = data["choices"][0]
    if choice["message"].get("refusal"):
        raise RuntimeError(f"refused: {choice['message']['refusal']}")
    if choice["finish_reason"] == "length":
        raise RuntimeError("output cut off (length)")
    return json.loads(choice["message"]["content"]), data.get("usage", {})


def to_lead_fields(facts):
    """Map the LLM record onto the field names build_leads.py merges."""
    lo, hi = facts["units_min"], facts["units_max"]
    units = (f"{lo}–{hi}" if lo and hi and lo != hi else str(hi or lo)) if (lo or hi) else None
    out = {
        "developer_name": facts["developer_name"],
        "developer_role": facts["developer_role"],
        "architect_name": facts["architect_name"],
        "project_type": facts["project_type"],
        "units": units,
        "units_max": hi or lo,
        "floor_area": facts["floor_area"] or facts["site_area"],
        "address": facts["address"],
        "evidence": [f"{e['field']}: „{e['quote']}“ ({e['document']})" for e in facts["evidence"]],
        "llm_confidence": facts["confidence"],
        "is_private_development": facts["is_private_development"],
        "landowner_name": facts["landowner_name"],
    }
    return {k: v for k, v in out.items() if v not in (None, [], "")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.environ.get("OPENAI_MODEL", DEFAULT_MODEL))
    ap.add_argument("--only", nargs="*", help="only projects whose name contains one of these")
    ap.add_argument("--full-text", action="store_true", help="send whole documents (more tokens)")
    ap.add_argument("--limit", type=int, help="only the first N candidates")
    ap.add_argument("--dry-run", action="store_true", help="show input sizes, call nothing")
    ap.add_argument("--force", action="store_true", help="ignore the cache")
    args = ap.parse_args()

    index, portal, press, _ = load()
    records = [r for r in build_records(index, portal, press)
               if not exclusion_reason(r, project_text(r))]
    records = merge_duplicates(records)
    if args.only:
        records = [r for r in records if any(o.lower() in r["project_name"].lower() for o in args.only)]
    records = records[: args.limit]

    cache = json.loads(OUT.read_text()) if OUT.exists() else {}
    key = None if args.dry_run else api_key()

    done = failed = skipped = 0
    tokens_in = tokens_out = 0
    for r in records:
        text, truncated = candidate_input(r, args.full_text)
        digest = hashlib.sha256((args.model + text).encode()).hexdigest()[:16]
        if not args.force and cache.get(r["key"], {}).get("_hash") == digest:
            skipped += 1
            continue
        if args.dry_run:
            print(f"{len(text):>8} chars{' (cut)' if truncated else ''}  {r['project_name'][:70]}")
            continue
        try:
            raw, usage = extract(key, args.model, text)
            facts = to_lead_fields(raw)
            tokens_in += usage.get("prompt_tokens", 0)
            tokens_out += usage.get("completion_tokens", 0)
        except Exception as e:  # keep going; one bad project must not stop the run
            print(f"FAILED {r['project_name'][:60]}: {e}")
            failed += 1
            continue
        facts.update(_hash=digest, _truncated=truncated, _model=args.model)
        cache[r["key"]] = facts
        OUT.write_text(json.dumps(cache, ensure_ascii=False, indent=2))  # save as we go
        done += 1
        print(f"ok  {r['project_name'][:60]}  ->  {facts.get('developer_name', '-')}")

    print(f"{len(records)} candidates: {done} extracted, {skipped} cached, {failed} failed")
    if done:
        print(f"tokens: {tokens_in:,} in / {tokens_out:,} out ({args.model})")


if __name__ == "__main__":
    main()
