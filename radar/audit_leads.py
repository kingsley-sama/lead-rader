"""Quality audit of the ranked leads before they go to sales.

Each lead gets automatic checks and one status:
  ready        private developer named with a document quote, working contact, recent activity
  check first  promising, but something needs a human look (see flags)
  not a lead   public body / owner-occupier, or no developer and nothing current

Usage:  python3 radar/audit_leads.py
Output: data/leads/audit.csv, data/leads/audit_summary.txt
"""

import csv
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

LEADS = Path(__file__).resolve().parent.parent / "data" / "leads"
THIS_YEAR = date.today().year


def domain(url_or_email):
    host = url_or_email.split("@")[-1] if "@" in url_or_email else urlparse(url_or_email).netloc
    parts = host.lower().removeprefix("www.").split(".")
    return parts[-2] if len(parts) >= 2 else host


def audit(lead):
    flags = []
    dev_type = lead.get("developer_type") or "unknown"
    has_dev = bool(lead.get("developer_name"))
    quoted = bool(re.search(r"developer_name: „", lead.get("evidence", "")))
    if has_dev and not quoted:
        flags.append("developer found by keyword rule only, no AI quote")

    email, site, phone = lead.get("contact_email"), lead.get("website"), lead.get("phone")
    if has_dev and not (email or phone):
        flags.append("no published email/phone found")
    if email and site and domain(email) != domain(site):
        flags.append(f"email domain ({email.split('@')[-1]}) differs from website")
    if phone and len(re.sub(r"\D", "", phone)) < 8:
        flags.append("phone number looks incomplete")
    if lead.get("developer_group") and has_dev:
        flags.append("developer is a project company; contact is its parent group")

    if not lead.get("units"):
        flags.append("number of homes unknown")
    if re.search(r"Hotel", lead["project_name"], re.I) and lead.get("units"):
        flags.append("hotel: 'units' may be rooms, not homes")
    if not lead.get("planning_stage"):
        flags.append("planning stage unclear")
    last = lead.get("published_at") or ""
    recent = bool(last[:4].isdigit() and int(last[:4]) >= THIS_YEAR - 2)
    if not recent:
        flags.append(f"no planning activity since {last[:4] or 'unknown'}")
    flags.append("marketing status not checked (ImmoScout / developer site)")

    if dev_type == "owner-occupier / other":
        flags.append("builds for own use (HQ / store / leisure), not a classic developer")
    if dev_type == "public body":
        status = "not a lead"
    elif not has_dev and not recent:
        status = "not a lead"
    elif (has_dev and quoted and dev_type == "private developer" and (email or phone) and recent
          and not any("differs" in f or "incomplete" in f for f in flags)):
        status = "ready"
    else:
        status = "check first"
    return status, quoted, recent, flags


def main():
    leads = json.loads((LEADS / "leads.json").read_text())
    rows = []
    for l in leads:
        status, quoted, recent, flags = audit(l)
        rows.append({
            "rank": l["rank"], "score": l["score"], "audit_status": status,
            "project_name": l["project_name"], "developer_name": l.get("developer_name"),
            "developer_type": l.get("developer_type"), "developer_group": l.get("developer_group"),
            "units": l.get("units"), "planning_stage": l.get("planning_stage"),
            "last_activity": l.get("published_at"),
            "developer_quoted_in_document": "yes" if quoted else "no",
            "contact_email": l.get("contact_email"), "phone": l.get("phone"), "website": l.get("website"),
            "contact_source": l.get("contact_source"), "project_source": l["source_url"],
            "flags": " | ".join(flags),
        })
    with open(LEADS / "audit.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    counts = Counter(r["audit_status"] for r in rows)
    flag_counts = Counter(f.split(" (")[0] for r in rows for f in r["flags"].split(" | ") if f)
    lines = [f"Leads audited: {len(rows)}",
             *(f"  {k}: {counts[k]}" for k in ("ready", "check first", "not a lead")),
             "", "Most common flags:", *(f"  {n:>3}  {f}" for f, n in flag_counts.most_common()),
             "", "READY leads:"]
    lines += [f"  #{r['rank']:<3} {r['project_name'][:45]:<45} {r['developer_name'][:40]:<40} "
              f"{r['units'] or '-':>9}  {r['contact_email'] or r['phone']}"
              for r in rows if r["audit_status"] == "ready"]
    (LEADS / "audit_summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
