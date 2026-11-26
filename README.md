# Lead Radar

Lead Radar finds new-build real-estate projects in Germany **before they are marketed** and turns them into
sales leads for ExposéProfi (renderings, 3D tours, flat finders, marketing material). It reads public planning
sources (development plans, council papers, official journals), news and developer websites, works out who is
building what and how far the project is, checks whether marketing has already started, and delivers a ranked,
deduplicated list of leads with company contacts.

Status (19 Nov 2026): 26 cities covered, 1,482 projects found, **153 clean leads** (55 A, 98 B), 120 of them with a
company email or phone.

---

## Contents

1. [How it works](#how-it-works)
2. [Repository layout](#repository-layout)
3. [Setup](#setup)
4. [Running the pipeline](#running-the-pipeline)
5. [Configuration](#configuration)
6. [Lead criteria and verdicts](#lead-criteria-and-verdicts)
7. [Marketing check rules](#marketing-check-rules)
8. [Outputs](#outputs)
9. [Reviews by the sales team](#reviews-by-the-sales-team)
10. [Database (Supabase)](#database-supabase)
11. [Adding cities](#adding-cities)
12. [Costs and the OpenAI key](#costs-and-the-openai-key)
13. [Data sources, access rules and compliance](#data-sources-access-rules-and-compliance)
14. [The Köln pilot (Phase A)](#the-köln-pilot-phase-a)
15. [Troubleshooting](#troubleshooting)
16. [Open items](#open-items)

---

## How it works

```mermaid
flowchart LR
  A[1 Crawl<br/>city pages, journals,<br/>council APIs, planAS] --> B[2 Extract<br/>projects + quotes<br/>OpenAI]
  N[3 News discovery<br/>web search<br/>OpenAI] --> C
  B --> C[4 Build + triage<br/>Takoua's criteria<br/>rules, no AI]
  C --> D[5 Developer research<br/>web search<br/>OpenAI]
  D --> E[6 Marketing check<br/>7 portals + sites<br/>OpenAI]
  E --> F[7 Contacts<br/>Impressum / Kontakt]
  F --> G[8 Rebuild<br/>leads.csv, clean_leads.csv,<br/>SQL seed, coverage report]
```

| Step | Script | What it does | Uses AI |
|---|---|---|---|
| 1 Crawl | `radar/crawl_pilot.py` | Fetches each city's sources (see [adapters](#source-adapters)), stores every page and PDF once with a content hash. Incremental: re-runs only add new or changed documents. | no |
| 2 Extract | `radar/extract_pilot.py` | Reads each page or PDF and returns every project in it (name, address, developer, homes, stage, dates), each fact with a quote. Cached by model + prompt + text. | yes |
| 3 News discovery | `radar/discover_news.py` | Four web searches per city (news, land deals, planning reports, developer pages). A project is kept only if a source URL is one the search actually returned. | yes |
| 4 Build + triage | `radar/build_pilot_leads.py`, `radar/classify.py` | Merges documents into one lead per project, applies the criteria in `config/criteria.json`, applies the sales team's review, merges duplicates, groups leads by developer. | no |
| 5 Developer research | `radar/research_developer.py` | For leads without a named developer (10+ homes, or housing plans of unknown size with `--unknown-size`): who builds it, parent group, website, tenure, with sources. | yes |
| 6 Marketing check | `radar/check_marketing.py` | Is the project already on sale? Searches the property portals and developer / project websites. See [rules](#marketing-check-rules). | yes |
| 7 Contacts | `radar/enrich_contacts_pilot.py` | Company email, phone and managing directors from the developer's Impressum / Kontakt page; web search only when the website is unknown. | partly |
| 8 Rebuild | `radar/build_pilot_leads.py` | Writes all outputs (see [Outputs](#outputs)). | no |

`radar/run_pilot.sh` runs all eight steps. Every step caches its results, so a re-run is cheap.

---

## Repository layout

```
.
├── README.md
├── PLAN.md                      gap-closing plan and database phase notes
├── .env.example                 template for .env (secrets, never committed)
├── config/
│   ├── pilot_cities.json        cities, their sources and adapters, expected example projects
│   ├── criteria.json            lead criteria: verdicts, drop list, size/type priority, stages, review rules
│   └── portals.json             property portals per country for the marketing check
├── radar/                       all pipeline code (Python 3, standard library only)
│   ├── run_pilot.sh             runs the whole pipeline
│   ├── crawl_pilot.py           crawler with source adapters
│   ├── extract_pilot.py         document → projects (OpenAI structured output)
│   ├── discover_news.py         news / developer discovery (OpenAI web search)
│   ├── build_pilot_leads.py     merge, triage, review, dedupe, exports
│   ├── classify.py              rule-based triage from config/criteria.json
│   ├── research_developer.py    developer research (OpenAI web search)
│   ├── check_marketing.py       marketing status check (OpenAI web search)
│   ├── enrich_contacts_pilot.py company contacts
│   ├── review_feedback.py       reads the sales team's reviewed spreadsheet
│   ├── export_sheet.py          review spreadsheet (.xlsx via LibreOffice)
│   ├── xlsx_lite.py             minimal .xlsx reader (stdlib)
│   ├── llm_extract.py           shared OpenAI helpers (api_key, DEFAULT_MODEL); Köln fact extraction
│   ├── seed_db.py               SQL seed for the Köln pilot
│   └── crawl_koeln_*.py, build_leads.py, audit_leads.py, check_oparl.py, enrich_contacts.py, brief_numbers.py
│                                the Köln pilot (Phase A) pipeline
├── db/
│   ├── leads.sql                Supabase schema: the single `leads` table
│   ├── 2026-11-17_review_columns.sql   migration: verdict L + 'cancelled / failed' status
│   └── later/                   full 25-table design for the next phase
└── data/                        NOT in git: crawled documents, caches, outputs (see below)
    └── reference/hessen_planning_index.json   Hessen state portal A–Z index (in git, public data)
```

`data/` holds about 2 GB of crawled PDFs, caches and lead files with company contact data, so it is **not
committed**. A fresh clone starts empty and `run_pilot.sh` rebuilds it. Lead files are shared with the team through
ClickUp.

---

## Setup

### Requirements

| What | Why | Install (Ubuntu / Debian) |
|---|---|---|
| Python 3.10+ (tested on 3.12) | all scripts; **no pip packages needed** | `sudo apt install python3` |
| poppler-utils (`pdftotext`, `pdfinfo`) | PDF text extraction | `sudo apt install poppler-utils` |
| LibreOffice (`soffice`) | only for `export_sheet.py` (.xlsx export) | `sudo apt install libreoffice-calc` |
| PostgreSQL client (`psql`) | only to load Supabase | `sudo apt install postgresql-client` |
| OpenAI API key | steps 2, 3, 5, 6, 7 | platform.openai.com |
| German IP / VPN | only for the Köln council API (OParl) | – |

On macOS: `brew install python poppler` and LibreOffice from libreoffice.org.

### Install

```bash
git clone git@github.com:kingsley-sama/lead-rader.git
cd lead-rader
cp .env.example .env
chmod 600 .env          # the key file must be readable by you only
```

Fill in `.env`:

```bash
OPENAI_API_KEY=sk-...          # required for the AI steps
SUPABASE_DB_URL=postgresql://... # only for loading the database
# OPENAI_MODEL=gpt-5.4-mini      # optional override for every step
```

The scripts read the key from the environment first and fall back to `.env` (`radar/llm_extract.py:api_key`).

### Check the installation (free)

```bash
radar/run_pilot.sh --dry-run
```

This crawls and builds without calling OpenAI and prints what each paid step would send.

---

## Running the pipeline

### Everything

```bash
radar/run_pilot.sh             # full run: crawl, extract, discover, triage, research, marketing, contacts, rebuild
radar/run_pilot.sh --dry-run   # same, but the paid steps only report what they would send
```

A full run over all cities takes a few hours, mostly the crawler's politeness delay and the marketing
double-checks. Run it in the background (`nohup radar/run_pilot.sh > run.log 2>&1 &`).

### Single steps

All scripts live in `radar/` and accept `--help`. The most useful options:

```bash
python3 radar/crawl_pilot.py --city wiesbaden hanau      # crawl some cities (keys from config/pilot_cities.json)
python3 radar/crawl_pilot.py --city frankfurt --skip-adapters planas
python3 radar/crawl_pilot.py --refresh                   # re-fetch documents seen before

python3 radar/extract_pilot.py --city muenster --dry-run # show how many tokens would be sent
python3 radar/extract_pilot.py --city muenster

python3 radar/discover_news.py --city berlin hamburg     # 4 searches per city, cached 30 days
python3 radar/discover_news.py --city augsburg --intent planning

python3 radar/build_pilot_leads.py                       # rebuild all outputs from caches (free, seconds)

python3 radar/research_developer.py --dry-run
python3 radar/research_developer.py --city "Frankfurt am Main" --unknown-size --limit 120

python3 radar/check_marketing.py --dry-run
python3 radar/check_marketing.py --city Köln --limit 5
python3 radar/check_marketing.py --keys-file keys.json   # re-check specific leads (JSON list of dedupe_keys)
python3 radar/check_marketing.py --max-age-days 0        # re-check everything now

python3 radar/enrich_contacts_pilot.py --dry-run
python3 radar/classify.py --evaluate                     # agreement with the sales team's Köln verdicts
python3 radar/export_sheet.py                            # review spreadsheet data/pilot/Lead_Radar_Pilot_<date>.xlsx
```

Note: `--city` takes the **key** (`muenster`) in the crawler, extractor and news discovery, and the **city name**
(`"Münster"`) in research, marketing and contacts.

---

## Configuration

### `config/pilot_cities.json`

One entry per city:

```json
{
  "key": "wiesbaden", "city": "Wiesbaden", "state": "Hessen", "country_code": "DE",
  "state_priority_group": 1, "city_rank_in_state": 3,
  "sources": [ { "name": "...", "adapter": "pages", "url": "...", "entry_urls": ["..."], "include": "regex" } ],
  "expected": [ { "project": "...", "developer": "..." } ]
}
```

A city with `"sources": []` gets leads from news discovery only. `expected` lists example projects the sales team
checked by hand; `coverage_report.md` shows whether each was found.

#### Source adapters

| Adapter | For | Main fields |
|---|---|---|
| `pages` | planning pages with links to project pages and PDFs | `entry_urls`, `include` (URL regex) or `include_link_text`, `exclude`, `follow_pdfs`, `entry_section` (regex: only use this part of the entry page), `entry_is_project` (store the entry page itself) |
| `gazette` | official journal (Amtsblatt) index pages | `url`, `link_text` (regex with a `date` group), `max_age_days` |
| `pdf_list` | a fixed list of PDFs | `pdf_urls` |
| `manual` | PDFs downloaded by hand for sites that block crawlers | `folder` |
| `oparl` | council papers through the OParl API | `papers_url`, `max_age_days` (default 730), `title_pattern`, `max_files` |
| `planas` | Frankfurt's planning map service (plans in progress) | `url`, `ows_url`, `layers` |
| `existing` | Köln (own crawlers, see below) | – |
| `none` | listed for reference only | – |

Expert reports (noise, soil, traffic, species …) and plan drawings are skipped automatically: they are long and
never name the developer.

### `config/criteria.json`

The sales team's lead rules as data: verdicts, drop list D1–D10, conditional exclusions, developer categories
(cooperatives, municipal housing companies, church bodies, own-use), type and size priority, project stages 1–8
with re-check intervals, and the review rules from 10 Nov 2026. `radar/classify.py` applies it.

### `config/portals.json`

Property portals per country for the marketing check (DE: ImmoScout24, Immowelt, Kleinanzeigen, Ohne-Makler,
Wohnungsbörse, Sparkassen-Immobilien, NeubauKompass; AT: willhaben, ImmoScout24.at; CH: Homegate, ImmoScout24.ch).
All portals are searched through web search. `direct.enabled` is off for every portal (see
[compliance](#data-sources-access-rules-and-compliance)).

---

## Lead criteria and verdicts

| Verdict | Meaning |
|---|---|
| **A** Qualified, prioritise | private developer named, 50+ homes, recent planning activity, not yet on sale |
| **B** Qualified, verify first | promising but something is missing (size, recent activity, developer role) |
| **C** Commercial / lower priority | office, hotel, retail, logistics, or commercial without homes |
| **L** Late stage | marketing has started (live or sold): late pitch at most |
| **D** Developer unknown, research | no developer named yet |
| **E** Outside criteria, keep and enrich | cooperatives, municipal housing companies, rental-only landlords, city-led projects to watch |
| **F** Not qualified | dropped, with a drop code D1–D10 (public use, own use, cancelled, completed, duplicate, under construction …) |

**Clean lead** = A or B, not a duplicate, not stale (no planning activity in the last 3 years), marketing status not
disputed between two checks, and not dropped in a sales-team review. `data/pilot/clean_leads.csv` holds exactly
these.

Other rules applied on every build:

- The sales team's own verdicts always win over the classifier (`verdict_by = takoua`).
- Duplicates are merged: same city + same street address, or (for news leads) same developer + same number of homes.
  Groups that mix a dropped and a live row, or two different named developers, are left alone.
- Every lead lists the developer's other leads (`same_developer_leads`), so one company is contacted once.
- A parent group found on the company website (for example wbg Nürnberg) can change a lead's category.

---

## Marketing check rules

- A finding counts only if its URL is one the web search actually returned (`web_search_call` sources or URL
  citations). Anything else is moved to `unverified_findings`.
- Portals with no result for the project are listed in `no_result_channels`, not as findings.
- `not marketed` needs a search on every portal for the country; otherwise the status is `unknown`.
- `teaser`, `marketing live` and `sold / let out` need a listing, developer page or project page as proof; news or
  city pages are not enough.
- `cancelled / failed` needs a source and drops the lead (D7).
- A status change, or a new `marketing live` / `sold / let out`, is checked a second time. It is accepted only when
  both checks agree; otherwise the previous status stays and the lead is marked `status_disputed`.
- Results are cached for 30 days.

---

## Outputs

All in `data/pilot/` (not in git):

| File | Contents |
|---|---|
| `clean_leads.csv` | the clean leads, approved ones first, with contact, developer group and other projects |
| `leads.csv` / `leads.json` | every lead with verdict, stage, marketing status, review columns, sources |
| `Lead_Radar_Pilot_<date>.xlsx` | review spreadsheet (`export_sheet.py`): Summary, Qualified A-B (new leads first, empty review columns), Held out, All leads, Enrichment to-do, Marketing check, Criteria |
| `enrichment_todo.csv` | what each lead still needs (developer, units, contact, marketing status …) |
| `coverage_report.md` | per city: documents, verdict counts, whether the expected example projects were found |
| `<city>/documents.json`, `<city>/files/` | crawled pages and PDFs with extracted text, `crawl.log` |
| `<city>/facts.json`, `<city>/news_facts.json` | extraction and news discovery caches |
| `marketing.json`, `developers.json`, `contacts.json` | caches of the AI steps |
| `db/seed_pilot_leads.sql` | idempotent SQL for the Supabase `leads` table (not in git) |

---

## Reviews by the sales team

The sales team reviews the spreadsheet from `export_sheet.py`. In the "Qualified A-B" tab they fill in
**Suggested verdict** (for example `A`, `B (stale)`, `F (D5)`, `Late stage`, `E / check`) and **Feedback /
correction**, and colour rows: green = approved, yellow = needs work, red = drop.

Put the reviewed file in `data/reference/` and point `radar/review_feedback.py` at it (`DEFAULT`). The next build
applies it: the reviewer's verdict replaces the classifier's, and the colour, flags and feedback stay on each lead.

```bash
python3 radar/review_feedback.py data/reference/Leads_Evaluation_2026-11-10.xlsx   # check how it parses
python3 radar/build_pilot_leads.py
```

---

## Database (Supabase)

For now Supabase holds one table, `leads` (`db/leads.sql`). `build_pilot_leads.py` writes
`db/seed_pilot_leads.sql`, which can be re-run safely (upsert on `dedupe_key`).

```bash
psql "$SUPABASE_DB_URL" -f db/leads.sql                          # first time only
psql "$SUPABASE_DB_URL" -f db/2026-11-17_review_columns.sql      # existing tables: adds verdict L + 'cancelled / failed'
psql "$SUPABASE_DB_URL" -f db/seed_pilot_leads.sql               # load / refresh the leads
```

The full 25-table design (projects, companies, contacts, sources, observations …) for the next phase is in
`db/later/`.

---

## Adding cities

**News discovery only** (fastest, no source work): add an entry with `"sources": []` to `config/pilot_cities.json`,
then

```bash
python3 radar/discover_news.py --city <key>
python3 radar/build_pilot_leads.py
python3 radar/research_developer.py && python3 radar/check_marketing.py && python3 radar/enrich_contacts_pilot.py
python3 radar/build_pilot_leads.py
```

**Hessen municipality:** `data/reference/hessen_planning_index.json` is the state portal's A–Z list (422
municipalities, 374 with a "plans in progress" link). Add a `pages` source whose entry URL is the town's
`in_progress` link and an `include` pattern for its plan pages.

**City with an OParl API:** find the endpoint in the official directory
(github.com/OParl/resources, `endpoints.yml`), open `<system>` → `bodies` and use the body's `paper` URL as
`papers_url` with the `oparl` adapter. Known working: Münster, Wuppertal. Bonn's API sits behind a CAPTCHA and
Aachen's endpoint is gone.

Then add the key to the crawl line in `radar/run_pilot.sh`, run
`python3 radar/crawl_pilot.py --city <key>` and `python3 radar/extract_pilot.py --city <key> --dry-run`.

---

## Costs and the OpenAI key

- Model: **gpt-5.4-mini** for every step (`DEFAULT_MODEL` in `radar/llm_extract.py`; override with `OPENAI_MODEL`
  or `--model`).
- Steps 2 (extraction) uses Chat Completions with structured output; steps 3, 5, 6 and 7 use the Responses API
  with OpenAI's built-in `web_search` tool. Changing provider means replacing that web search.
- The marketing check is the most expensive step (about 15k input tokens and 3–5 searches per lead, more with the
  double-check). News discovery costs four searches per city.
- Every paid script has `--dry-run`. Use it before large runs.
- Usage is stored per result in the caches (`usage`, `web_searches` fields). There is no complete usage ledger yet;
  the billed amount is on the OpenAI usage page for the key.
- Keep `.env` at `chmod 600`, use a project-scoped key with a monthly budget limit, and never paste the key into
  code, logs or tickets.

---

## Data sources, access rules and compliance

- **Public sources only:** municipal planning pages, official journals, council APIs (OParl), state portals, press
  releases, developer websites, and web search results.
- **No bypassing of protections.** The crawler identifies itself, waits between requests, and logs and skips any
  403 / Cloudflare / CAPTCHA page. Sites that block crawlers are handled by manual downloads or skipped
  (frankfurt.de, Bonn's council API).
- **robots.txt is respected** (for example Frankfurt's council system PARLIS forbids automated search, so it is not
  crawled).
- **Property portals are not scraped.** ImmoScout24, Immowelt and Kleinanzeigen forbid scraping in their terms; the
  marketing check reaches them only through web search. The optional `--direct` mode re-opens listing URLs only for
  portals switched on in `config/portals.json`, obeys robots.txt and stops at a bot challenge; it is off for all
  portals.
- **Frankfurt planAS:** the planning office's public map service is read one plan at a time (about 140 small
  requests). Frankfurt has switched off bulk downloads (WFS) there; asking the planning office for the list is the
  cleaner long-term route.
- **Personal data:** contacts are company addresses from Impressum pages; managing directors' names can appear. Keep
  lead files out of public places (that is why `data/` is not in git) and note the processing in the GDPR records.
  Email outreach in Germany needs prior consent (UWG §7).

---

## The Köln pilot (Phase A)

Köln was the first city and has its own crawlers. They feed `build_leads.py`, whose output is merged into the main
pipeline with the sales team's Köln verdicts.

```bash
python3 radar/check_oparl.py          # is the council system (OParl) reachable? needs a German IP / VPN
python3 radar/crawl_koeln_index.py    # city planning index, ~45 min (use --limit 5 to test)
python3 radar/crawl_koeln_portal.py   # NRW participation portal, ~8 min
python3 radar/crawl_koeln_press.py    # city press releases Sep 2024 – Oct 2026, ~60 min
python3 radar/crawl_koeln_council.py  # council papers for the candidates (VPN)
python3 radar/llm_extract.py --dry-run && python3 radar/llm_extract.py   # fact extraction (OpenAI)
python3 radar/build_leads.py          # filter, merge, score -> data/leads/
python3 radar/audit_leads.py          # quality audit of the Köln leads
```

Köln sources (checked 22 Oct 2026):

| Source | Status | Notes |
|---|---|---|
| City planning index | OK | 250 projects, 248 PDFs (72 image-only). Developers are rarely named; about 50 entries are cancellations. |
| NRW participation portal (`nw.bauleitplanung-online.de`) | OK, best source | JSON list at `/verfahren/suche/ajax?orgaSlug=koeln`; only open consultations, but with full documents that often name the developer (Vorhabenträger). Only Köln uses this portal among the large NRW cities. |
| City press releases | OK | Sequential IDs; multi-plan digests are split per project. |
| Council system (OParl) | German IP only | `buergerinfo.stadt-koeln.de/oparl/system`; used through a VPN. |

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `OPENAI_API_KEY not found` | Put it in `.env` or export it. |
| `blocked (HTTP 403)` in `crawl.log` | The site has bot protection. Do not work around it; use the `manual` adapter or skip the source. |
| `Unterminated string` in news discovery | The answer hit the output limit; re-run the same city and intent (`--intent planning`). |
| `Temporary failure in name resolution` / timeouts | Network dropped. Re-run: every step skips what is already cached. |
| A city shows `entry_section not found` | The city changed its page layout; update the regex in `config/pilot_cities.json`. |
| `export_sheet.py` fails | Install LibreOffice (`soffice` must be on the PATH). |
| Köln council papers time out | Connect the VPN (the API answers German IPs only). |
| A step was interrupted | Just run it again; caches make every step resumable. |

---

## Open items

- Load the current leads into Supabase (run the migration first).
- Usage ledger for OpenAI calls (one line per call) and a key with a budget limit.
- Test cheaper models for the marketing check (largest cost).
- Contacts for the 33 clean leads without email or phone (tool decision pending: Hunter.io or an alternative).
- Remaining Hessen municipalities, more OParl cities (Berlin districts, Leipzig, Dresden, Krefeld, Freiburg), priority
  groups 2 and 3.
- Weekly scheduled run with a Teams notification.
- Move from the single `leads` table to the full schema in `db/later/`.
