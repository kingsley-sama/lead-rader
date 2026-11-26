#!/usr/bin/env bash
# Follow-up scrape for the pilot cities (config/pilot_cities.json).
# Every step is incremental and cached, so the script can be re-run safely.
# Steps 2, 4 and 5 call the OpenAI API (key from .env); pass --dry-run to see what they would send.
#
#   radar/run_pilot.sh            full run
#   radar/run_pilot.sh --dry-run  crawl and build only; show what the paid steps would send
#
# Nothing is written to Supabase. To load the result:  psql "$SUPABASE_DB_URL" -f db/seed_pilot_leads.sql
set -euo pipefail
cd "$(dirname "$0")"
DRY=${1:-}

# planAS (Frankfurt map service) included since 17 Nov (approved by Kingsley).
echo "== 1/8 crawl Münster, Wuppertal, Frankfurt (manual folder), Darmstadt, Wiesbaden, Offenbach, Hanau, München, Nürnberg"
python3 crawl_pilot.py --city muenster wuppertal frankfurt darmstadt wiesbaden offenbach hanau muenchen nuernberg

echo "== 2/8 extract projects from new documents"
python3 extract_pilot.py $DRY

echo "== 3/8 news and developer discovery (web search; every city except Köln)"
python3 discover_news.py --city muenster wuppertal frankfurt darmstadt wiesbaden offenbach hanau muenchen nuernberg $DRY

echo "== 4/8 build leads and triage with Takoua's criteria"
python3 build_pilot_leads.py

echo "== 5/8 developer research for leads without a named developer"
python3 research_developer.py $DRY
python3 research_developer.py --city "Frankfurt am Main" --unknown-size --limit 120 $DRY   # planAS plans have no size
python3 build_pilot_leads.py > /dev/null

echo "== 6/8 marketing check (portals, developer and project websites)"
python3 check_marketing.py $DRY

echo "== 7/8 company contacts (Impressum / Kontakt pages)"
python3 build_pilot_leads.py > /dev/null
python3 enrich_contacts_pilot.py $DRY

echo "== 8/8 rebuild with enrichment results"
python3 build_pilot_leads.py

echo
cat ../data/pilot/coverage_report.md
