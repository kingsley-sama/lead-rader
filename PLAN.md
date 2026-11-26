# Lead Radar: Gap-Closing Plan and Database Phase

Sources: the ClickUp list *DACH New construction database* (tasks *Resources*, *Research*, *Development, revisions, calls*), the 15 Oct and latest review call transcripts, the Cologne developer brief, and the current output in `data/leads/` (78 candidates: 16 ready, 43 check first, 19 not a lead).

> **Criteria source:** Takoua's `Leads_evaluation.xlsx` (tabs: lead verdicts A–F for all 78 Cologne leads, project type priority P1–P3, size priority P1–P4, drop list D1–D10, conditional exclusions, project stages 1–8). Of our 16 "ready" leads she rates 6 A, 3 B, 3 C (commercial) and 4 E (GAG, Kölner Wohnungsgenossenschaft, Vivawest ×2). The pasted transcript skips 1:42–18:25 and 19:58–39:50.

### Rules from the sheet that the pipeline must implement
- **Verdicts:** A prioritize · B verify first · C commercial / lower priority · D developer unknown, research · E outside criteria, keep and enrich (public, cooperative, rental-only; keep for rental with 50+ units) · F not qualified, drop.
- **Drop list:** D1 public infrastructure · D2 public own-use buildings (schools, universities, hospitals) · D3 corporate own-use (HQ, campus) · D4 parks / green belts · D5 zoning change without a project · D6 car dealers / petrol / logistics · D7 cancelled (Aufhebung, Einstellung) · D8 below minimum size (rental < 50 units, for sale < 100 m²) · D9 duplicate · D10 completed.
- **Conditional exclusions:** publicly owned land and publicly funded residential → watch. Municipal developer and PPP → review. Subsidised housing → keep (never drop for subsidies alone).
- **Size priority:** 100+ and 50–99 units P1 · 30–49 and 20–29 P2 · 10–19 P3 · 1–9 P4 (exception only, minimum 100 m²).
- **Type priority:** P1 multifamily / large residential for sale and mixed-use with substantial housing · P2 luxury, student / micro, senior, large build-to-rent · P3 hotel, office, retail, logistics (manual check).
- **Stages:** 1 idea → 2 initiated → 3 early participation → 4 Offenlage (= ready, reach out) → 5 adopted / permit → 6 marketing started (late pitch or drop) → 7 under construction → 8 completed (archive). Re-check monthly, weekly while a consultation is open, quarterly at stage 7.
- **Data issues she found:** hotel rooms counted as homes (#9), unit typo "200–2015" (#25), scraped menu text in the managing-director field (#21, #27, #36), a jobs page used as contact source (#32), duplicates not merged (#16/#17 Parkstadt Süd), and GAG labelled "private developer".

## 1. Gaps between current output and the checklist

| # | Requirement (source) | Current state | Gap |
|---|---|---|---|
| G1 | Filter out housing cooperatives, municipal housing companies, church associations, school sites, own-use, and renovation / extra-floor projects (Takoua, 0:03) | Only `PUBLIC_BODY` (Stadt, Erzbistum, …) and a hard-coded `OWNER_OCCUPIER` list. **GAG Immobilien AG** (#3) and **Kölner Wohnungsgenossenschaft eG** (#11) are marked *ready* | No cooperative, municipal-housing or renovation category |
| G2 | Keep public, social and full-rental projects in the pipeline and keep enriching them (Takoua, 18:25) | Excluded projects are dropped to `excluded.csv` and never revisited | Need a `watchlist` status that is re-checked every run |
| G3 | Separate enrichment step that checks marketing status on portals and developer/project websites (Takoua, 0:31) | 78 / 78 `marketing_status = Unknown` | No marketing check exists |
| G4 | The website check should cover all filter categories (Kingsley, 0:57) | `enrich_contacts.py` scrapes Impressum/Kontakt for email, phone and directors only | Classify the company from its site too (eG, municipal, church, owner-occupier) |
| G5 | Minimum project size (Takoua → Stephan, 19:48) | No threshold; 39 leads have no unit count | Configurable minimum, plus a fallback size signal (floor area or site area) |
| G6 | Stage of construction / permitting (Stephan, 1:42) | `planning_stage` only (B-Plan procedure). No permit or construction signal | Add `construction_stage`, and lead-stage criteria from Takoua's sheet |
| G7 | Number of leads (Stephan, 1:42) | Cologne only, 16 ready. OParl is unreachable | More sources and municipalities from the *Research* task |
| G8 | Continuous running, updating the database (Kingsley, 19:07; brief Phase B) | Run by hand on localhost, CSV output, no change detection | Scheduled runs, content hashes, and a database instead of CSV |
| G9 | Developer vs. parent group (audit: 30 flags); missing contacts (13); stale procedures (29 with no activity since 2023 or earlier) | Flagged but not resolved | Resolve parent group, contact fallback, and a stale → watchlist rule |
| G10 | Notify the team when a run finishes (15 Oct call: Teams instead of email) | None | Teams webhook with a new/changed leads summary |

## 2. Implementation plan

> **Status 9 Nov — 5-city pilot prepared** (Köln, Frankfurt am Main, Darmstadt, München, Nürnberg). Done: Takoua's criteria as config (`config/criteria.json`), the five cities' sources and her example projects (`config/pilot_cities.json`), the crawler (`crawl_pilot.py`), multi-project extraction (`extract_pilot.py`), the classifier (`classify.py`, 82 % agreement with her Cologne verdicts), the marketing check (`check_marketing.py`), developer research for unnamed developers (`research_developer.py`), contact-data cleaning, and the builder with enrichment to-do lists and a coverage report (`build_pilot_leads.py`). Run with `radar/run_pilot.sh`. This covers most of Steps 1–3 below for these cities.

Due date: next weekly check-in, one week from the review call. Work is split between Kingsley (pipeline/classification) and Olawale (enrichment/infra), as suggested below.

### Step 1: Classification and drop list (G1, G2, G4, G5). Owner: Kingsley
- New module `radar/classify.py`, called from `build_leads.py`, which returns `company_category`, `tenure`, `project_category` and `lead_status` + `drop_reason`.
- Company category rules, matched on the developer name, its legal form and the parent group:
  - `housing cooperative`: legal form `eG`, or *Genossenschaft* / *Wohnungsbaugenossenschaft*
  - `municipal housing company`: a maintained list (GAG Immobilien AG for Köln; per-city lists to confirm against Takoua's Drop list), *Wohnungsgesellschaft*, *Wohnungsbaugesellschaft der Stadt*, or the city as a shareholder
  - `church / religious body`: *Erzbistum, Kirchengemeinde, Diakonie, Caritas, Aachener Siedlungs- und Wohnungsgesellschaft*-type church housing companies
  - `owner-occupier`: the existing list plus *Eigennutzung / für den eigenen Bedarf / Firmensitz*
- Project rules on the document text:
  - `renovation / extra floor`: *Aufstockung, Dachgeschossausbau, Umbau, Sanierung, Bestandsergänzung*
  - school/Kita sites: the existing `PUBLIC_ONLY` rule
  - `social / subsidised` and `rental`: *öffentlich gefördert, Mietwohnungsbau, 100 % gefördert*
- Status rule (from the sheet): cooperative / municipal / rental-only landlord → verdict **E**, kept and enriched. Public land and publicly funded projects → watch. Municipal developer and PPP → review. Subsidised → keep. Church bodies, schools, infrastructure, own-use, zoning-only, cancelled and completed projects → **F** with a D1–D10 drop code. Renovation / extra floor isn't in the drop list, so it gets flagged for review rather than dropped.
- Minimum size per drop rule D8 (rental < 50 units, for sale < 100 m²) and size priority P1–P4 from the sheet, kept in config.
- Extend `enrich_contacts.py` so the same website fetch also returns the company category (an LLM field on the Impressum/About text: shareholder, legal form, "Genossenschaft").

### Step 2: Marketing-status enrichment (G3). Owner: Olawale
- New `radar/check_marketing.py`. For each ready/check lead, query a web search API (Brave / Bing / SerpAPI) with `"<project name>" OR "<street>" + <city> + Neubau / Eigentumswohnungen`, limited to `immobilienscout24.de`, `immowelt.de`, `kleinanzeigen.de`, the developer's domain, and any project microsite.
- The LLM classifies the top results as `not marketed (checked)`, `teaser / coming soon`, `marketing live` or `sold out`. Each result is stored as a `marketing_checks` row with its URL and snippet.
- `marketing live` / `sold out` → dropped (too late for us). `teaser` → ready with a high-priority flag.
- Use search results and the developers' own sites only. The portals have bot protection, and we don't scrape behind it.

### Step 3: Stage criteria and scoring (G6, G9). Owner: Kingsley
- Add `construction_stage` detection from press and news text: *Bauantrag, Baugenehmigung erteilt, Abriss, Spatenstich, Baubeginn, Richtfest, Fertigstellung*.
- Replace the stage points in `score()` with Takoua's lead-stage table (pending the sheet). The brief's 100-point split stays as the frame.
- Stale rule: no activity in more than 3 years and no construction signal → watchlist, not ready.
- Parent group: use the Handelsregister / Impressum "Gesellschafter" line to set `companies.parent_id`. Contact falls back to the parent's Vertrieb contact.

### Step 4: Database and scheduled runs (G8, G10). Owner: Olawale
- Create the schema in `db/schema.sql` on Supabase (see §3).
- New `radar/load_db.py` upserts `build_leads.py` output: matches on `municipality_id + planning_reference`, then on the name similarity rule already in `same_project()`. It writes `project_events` whenever a stage, developer or marketing status changes.
- Run on the droplet via cron (or n8n): crawl daily for the portal, weekly for index and press. The Teams webhook posts *N new / M changed / K now ready* with links.

### Step 5: More leads (G7). Owners: Kingsley + Olawale, sources from Takoua
- Generalise `crawl_koeln_portal.py` into a **DiPlanung adapter**. The same JSON endpoint pattern serves `nw.bauleitplanung-online.de` for other NRW cities (Leverkusen, Dortmund, Essen, Bonn) and `portal.diplanung.de`. This was the best Cologne source, and it names the *Vorhabenträger*.
- Add an **Amtsblatt PDF adapter** for Frankfurt, München and Nürnberg (Takoua's tested examples), and a **bauleitplanung.hessen.de** adapter for the Hessen A–Z list.
- Follow the priority order in the ClickUp checklists: NRW → Bayern → Hessen first. Each new municipality gets a `municipalities` row with `coverage_status`.
- Bonn has a working OParl endpoint, so retry the OParl adapter there (Cologne's is unreachable).

### Acceptance check for the next delivery
- No cooperative, municipal-housing, church, school, own-use or renovation project has `lead_status = ready`.
- Every ready lead has a marketing check with at least one channel recorded.
- Every ready lead has a unit count or floor area above the minimum, a developer with a quote, and a contact.
- Leads are stored in the database, with `leads_by_location` showing counts per country / state / city.
- At least one additional NRW city is crawled through the DiPlanung adapter.

## 3. Database phase (Supabase: `db/leads.sql`, `db/seed_leads.sql`)

**Decision (9 Nov):** for now, Supabase holds **one table, `leads`**. Every crawler run and CSV import writes there, whatever the country or city, with `country_code`, `state`, `city` and `district` as plain columns. Reference data stays in Takoua's Excel sheets (`data/reference/`): the state and city lists, the sources, and the criteria.

- Columns cover location, project facts, type and size priority, stage 1–8, marketing status, developer and contact, Takoua's verdict A–F with drop code D1–D10, why / next action / data issues, and the source URL with evidence. `raw` keeps the original row.
- `dedupe_key` makes re-imports update rows instead of duplicating them. A D9 duplicate must point to its original through `duplicate_of`.
- `leads_by_location` view: counts per country / state / city / verdict.
- Row-level security is on: signed-in team members can read, and pipelines write with the service-role key.
- The seed loads the 78 Cologne leads with Takoua's verdicts. Drop codes come from her reasons where one clearly applies; 8 F leads have no matching D-code and stay blank.

Nothing has been applied to Supabase. When ready:
```
python3 radar/seed_db.py
psql "$SUPABASE_DB_URL" -f db/leads.sql         # first time only
psql "$SUPABASE_DB_URL" -f db/seed_leads.sql    # safe to re-run
```

The full 25-table design from the requirements doc (projects, companies, contacts, relationships, evidence, Instantly, …) is kept in `db/later/` for when we outgrow one table. The *Project Radar Data Plan* page describes it.

## 4. Open questions for the next check-in
1. D8 says for-sale projects under 100 m² are dropped. Is that total floor area? 100 m² is roughly one house, so it may be a typo for 1,000 m².
2. Should *Product Requirements & Roadmap* (the other SharePoint sheet) add fields beyond this one?
3. Which search API and budget can we use for the marketing check?
