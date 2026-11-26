-- ExposéProfi Project Intelligence DB (Supabase / Postgres)
--
-- Layers, following the Product Requirements doc (§3) and Takoua's sheets:
--   1. reference : countries -> regions -> municipalities, sources   (DACH_sources_by_state.xlsx)
--   2. dump      : import_batches, leads  -- every crawler / CSV row lands here unchanged
--   3. canonical : projects, companies, contacts + relationship tables
--   4. quality   : observations (evidence), duplicate_candidates, audit_log, outreach_events
--   5. operations: profiles, import_mappings, marketing_checks, crawl_jobs, monitored_pages,
--                  campaigns, saved_lists, list_members
-- Access policies for Supabase live in db/policies.sql.
-- Triage values (verdict A-F, drop codes D1-D10, stages 1-8, P1-P4) come from Leads_evaluation.xlsx.

create extension if not exists pg_trgm;      -- fuzzy name matching for duplicate candidates

-- ====================================================================== 1. reference

create table countries (
    code        char(2) primary key,
    name        text not null,
    name_local  text not null
);
insert into countries values
    ('DE', 'Germany', 'Deutschland'),
    ('AT', 'Austria', 'Österreich'),
    ('CH', 'Switzerland', 'Schweiz');

create table regions (                       -- Bundesland / Kanton
    id              serial primary key,
    country_code    char(2) not null references countries(code),
    name            text not null,
    priority_group  text check (priority_group in ('1', '2', '3', 'later')),
    why             text,
    research_status text,                    -- e.g. 'Source tested manually (Darmstadt, Frankfurt). Not scraped.'
    main_source     text,
    note            text,
    unique (country_code, name)
);

create table municipalities (
    id                  serial primary key,
    region_id           int not null references regions(id),
    name                text not null,
    priority_rank       int,                 -- "Prio #" in the state tab
    official_key        text,                -- AGS (DE) / GKZ (AT) / BFS (CH)
    planning_links      text,                -- "Planning links found"
    main_link           text,
    manually_tested     boolean not null default false,
    crawled_by_devs     text,                -- 'No' / 'Pilot' / ...
    has_example_data    boolean not null default false,
    notes               text,
    coverage_status     text not null default 'not started' check (coverage_status in (
        'not started', 'researched', 'tested', 'crawling', 'live', 'blocked')),
    unique (region_id, name)
);

create table sources (
    id                  serial primary key,
    country_code        char(2) references countries(code),    -- null = covers several countries
    region_id           int references regions(id),             -- null = national / cross-border
    municipality_id     int references municipalities(id),     -- null = state-wide / national
    name                text not null,
    url                 text not null,
    source_type         text,                -- 'State planning portal', 'Official gazette (PDF)', 'property portal' ...
    what_it_gives       text,
    developer_named     text,
    assessment          text,
    crawled_by_devs     text,
    notes               text,
    adapter             text,                -- crawler module, e.g. 'diplanung', 'koeln_index'
    status              text not null default 'untested' check (status in (
        'untested', 'ok', 'unreachable', 'no developer data', 'retired')),
    last_crawled_at     timestamptz,
    unique (url)
);

-- ====================================================================== 2. dump

create table import_batches (                -- one per crawler run or CSV upload (PRD §5)
    id              bigserial primary key,
    pipeline        text not null,           -- 'cologne pilot', 'immoscout csv', 'instantly' ...
    source_id       int references sources(id),
    file_name       text,
    column_mapping  jsonb,                   -- reusable mapping for recurring CSV formats
    started_at      timestamptz not null default now(),
    finished_at     timestamptz,
    status          text not null default 'running' check (status in ('running', 'preview', 'committed', 'failed')),
    report          jsonb                    -- rows processed, new projects / companies / contacts, duplicates, failed ...
);

-- The central dump: one row per lead as a source produced it. Kept unchanged so it can be
-- audited and reprocessed; matching links it to a canonical project.
create table leads (
    id                  bigserial primary key,
    import_batch_id     bigint references import_batches(id),
    dedupe_key          text not null unique,    -- pipeline|country|city|normalised name, makes re-imports idempotent
    source_record_id    text,                    -- id in the source system, when it has one
    raw                 jsonb,                   -- the original row, untouched

    -- location
    country_code        char(2) not null references countries(code),
    state               text not null,
    city                text not null,
    municipality_id     int references municipalities(id),
    district            text,
    address             text,
    postal_code         text,
    planning_reference  text,

    -- project facts as extracted
    project_name        text not null,
    project_type        text,
    tenure              text,
    units_min           int,
    units_max           int,
    units_are_rooms     boolean not null default false,
    floor_area_m2       numeric,
    planning_stage_raw  text,
    project_stage       smallint check (project_stage between 1 and 8),
    last_activity_date  date,

    -- parties & contact as extracted
    developer_name      text,
    developer_group     text,
    developer_type      text,
    landowner_name      text,
    architect_name      text,
    contact_email       text,
    phone               text,
    website             text,
    managing_directors  text,
    contact_source      text,

    -- triage (Takoua's review sheet)
    verdict             text,
    why                 text,
    next_action         text,
    data_issues         text,
    score               smallint,
    score_breakdown     jsonb,

    -- provenance
    source_url          text not null,
    source_title        text,
    other_sources       text[],
    evidence            text,
    published_at        date,
    first_seen_at       timestamptz not null default now(),

    -- link to canonical record
    project_id          bigint,                  -- fk added below
    match_status        text not null default 'unmatched' check (match_status in (
        'unmatched', 'new project', 'auto-linked', 'needs review', 'linked manually', 'rejected'))
);
create index leads_location_idx on leads (country_code, state, city);
create index leads_match_idx    on leads (match_status);

-- ====================================================================== 3. canonical

create table projects (
    id                      bigserial primary key,
    canonical_name          text not null,
    alternative_names       text[] not null default '{}',
    commercial_name         text,
    description             text,

    country_code            char(2) not null references countries(code),
    region_id               int references regions(id),
    municipality_id         int references municipalities(id),
    district                text,
    street_address          text,                -- approximate allowed, never invented
    postal_code             text,
    latitude                numeric(9, 6),
    longitude               numeric(9, 6),
    planning_reference      text,

    project_type            text check (project_type in (
        'multifamily residential for sale', 'large residential development for sale',
        'mixed-use with substantial residential', 'luxury / premium residential',
        'student housing / micro-living', 'senior / assisted living', 'large build-to-rent',
        'hotel / aparthotel', 'office', 'retail', 'industrial / logistics', 'other', 'unclassified')),
    subcategory             text,
    type_priority           text check (type_priority in ('P1', 'P2', 'P3')),
    tenure                  text check (tenure in ('for sale', 'rental', 'mixed sale/rental', 'unknown')),
    is_subsidised           boolean,
    public_involvement      text check (public_involvement in (
        'none', 'publicly owned land', 'publicly funded residential', 'municipal developer', 'public-private partnership')),
    buildings               int,
    units_min               int,
    units_max               int,
    unit_mix                jsonb,               -- unit types and sizes
    floor_area_m2           numeric,
    size_priority           text check (size_priority in ('P1', 'P2', 'P3', 'P4')),

    project_stage           smallint check (project_stage between 1 and 8),
    sales_status            text check (sales_status in (
        'unknown', 'not marketed', 'teaser / coming soon', 'marketing live', 'sold / let out')),
    construction_status     text check (construction_status in (
        'unknown', 'not started', 'permit applied', 'permit granted', 'demolition', 'under construction', 'completed')),
    est_launch_date         date,
    est_completion_date     date,
    project_website         text,

    -- what marketing products the project already has (PRD §13 question); null = not checked
    has_renders             boolean,
    has_3d_tour             boolean,
    has_flatfinder          boolean,
    has_project_website     boolean,

    -- per-field "unknown" vs "not researched" vs "not applicable" (PRD §3.1)
    field_status            jsonb not null default '{}',   -- e.g. {"units": "not researched", "architect": "not applicable"}

    verdict                 text check (verdict in (
        'A. Qualified - prioritize', 'B. Qualified - verify first', 'C. Commercial / lower priority',
        'D. Developer unknown - research', 'E. Outside criteria - keep and enrich', 'F. Not qualified')),
    drop_code               text check (drop_code in ('D1','D2','D3','D4','D5','D6','D7','D8','D9','D10')),
    exclusion_treatment     text check (exclusion_treatment in ('watch', 'review', 'keep')),
    score                   smallint,
    score_breakdown         jsonb,
    completeness            smallint check (completeness between 0 and 100),
    review_status           text not null default 'unreviewed' check (review_status in (
        'unreviewed', 'in review', 'reviewed', 'archived')),
    next_action             text,
    notes                   text,
    merged_into             bigint references projects(id),     -- soft merge, never delete

    first_discovered_at     timestamptz not null default now(),
    last_observed_at        timestamptz,
    last_verified_at        timestamptz,
    last_meaningful_update  timestamptz,
    next_recheck_at         date,

    constraint f_needs_drop_code check (verdict is distinct from 'F. Not qualified' or drop_code is not null)
);
create index projects_geo_idx    on projects (country_code, region_id, municipality_id);
create index projects_new_idx    on projects (first_discovered_at desc);
create index projects_triage_idx on projects (verdict, type_priority, size_priority);
create index projects_name_trgm  on projects using gin (canonical_name gin_trgm_ops);

alter table leads add constraint leads_project_fk foreign key (project_id) references projects(id);

create table companies (
    id                  bigserial primary key,
    canonical_name      text not null,
    alternative_names   text[] not null default '{}',
    legal_form          text,
    website             text,
    domain              text unique,             -- normalised, used for deterministic matching
    hq_address          text,
    country_code        char(2) references countries(code),
    company_types       text[] not null default '{}',    -- a company can have several roles
    category            text not null default 'unknown' check (category in (   -- Takoua's filter categories
        'private developer', 'housing cooperative', 'municipal housing company', 'rental landlord',
        'investor / fund', 'owner-occupier', 'public body', 'church / religious body',
        'private person', 'unknown')),
    regions_active      text[] not null default '{}',
    is_previous_client  boolean not null default false,
    previous_client_projects int,
    relationship_status text,
    notes               text,
    merged_into         bigint references companies(id),
    first_discovered_at timestamptz not null default now(),
    last_verified_at    timestamptz,
    constraint company_types_valid check (company_types <@ array[
        'property developer', 'investor', 'property owner', 'architect / planning office',
        'general contractor / construction', 'project marketing agency', 'estate agency / broker',
        'other stakeholder']::text[])
);

create index companies_name_trgm on companies using gin (canonical_name gin_trgm_ops);

create table company_relationships (         -- SPV -> parent group, subsidiaries
    parent_id   bigint not null references companies(id),
    child_id    bigint not null references companies(id),
    relation    text not null default 'subsidiary' check (relation in ('subsidiary', 'project company', 'joint venture', 'brand')),
    source_url  text,
    primary key (parent_id, child_id, relation)
);

create table contacts (
    id                  bigserial primary key,
    honorific           text,
    full_name           text,
    job_title           text,
    role_area           text,
    email               text unique,             -- normalised lower-case
    email_deliverability text not null default 'unknown' check (email_deliverability in (
        'unknown', 'verified', 'invalid', 'risky / catch-all', 'other')),
    phone               text,
    profile_url         text,
    contact_source      text,
    -- Instantly (PRD §11.3: separate dimensions, never one status field)
    instantly_lead_id   text unique,
    outreach_status     text not null default 'not contacted' check (outreach_status in (
        'not contacted', 'added to campaign', 'campaign active', 'replied', 'campaign completed', 'other')),
    interest_status     text not null default 'unknown' check (interest_status in (
        'unknown', 'interested', 'meeting / follow-up planned', 'not interested', 'wrong contact', 'other')),
    suppression_status  text not null default 'none' check (suppression_status in (
        'none', 'unsubscribed', 'do not contact')),
    last_verified_at    timestamptz,
    notes               text,
    merged_into         bigint references contacts(id),
    first_discovered_at timestamptz not null default now()
);

-- PRD §11.5: an import or enrichment job must never silently lift a suppression.
create function keep_suppression() returns trigger language plpgsql as $$
begin
    if old.suppression_status <> 'none' and new.suppression_status = 'none'
       and coalesce(current_setting('app.allow_unsuppress', true), 'off') <> 'on' then
        raise exception 'contact % is %; set app.allow_unsuppress = on to change it', old.id, old.suppression_status;
    end if;
    return new;
end $$;
create trigger contacts_keep_suppression before update on contacts
    for each row execute function keep_suppression();

create table project_companies (             -- PRD §3.4
    id              bigserial primary key,
    project_id      bigint not null references projects(id),
    company_id      bigint not null references companies(id),
    role            text not null check (role in (
        'developer', 'investor', 'property owner', 'architect', 'planning office', 'general contractor',
        'construction company', 'project marketing agency', 'estate agency', 'sales partner')),
    verification    text not null default 'unverified' check (verification in ('confirmed', 'inferred', 'unverified')),
    source_lead_id  bigint references leads(id),
    evidence        text,
    discovered_at   timestamptz not null default now(),
    valid_from      date,
    valid_to        date,
    notes           text,
    unique (project_id, company_id, role)
);

create table contact_companies (             -- PRD §3.5: employment, current or previous
    id              bigserial primary key,
    contact_id      bigint not null references contacts(id),
    company_id      bigint not null references companies(id),
    relation        text not null check (relation in ('current employment', 'previous employment', 'inferred')),
    job_title       text,
    valid_from      date,
    valid_to        date,
    source_url      text,
    unique (contact_id, company_id, relation)
);

create table contact_projects (              -- a person's role on a specific project
    id              bigserial primary key,
    contact_id      bigint not null references contacts(id),
    project_id      bigint not null references projects(id),
    role            text,
    verification    text not null default 'unverified' check (verification in ('confirmed', 'inferred', 'unverified')),
    source_url      text,
    unique (contact_id, project_id, role)
);

-- ====================================================================== 4. quality & history

create table observations (                  -- PRD §6.2 / 6.3: every value with its evidence; conflicts kept side by side
    id              bigserial primary key,
    entity_type     text not null check (entity_type in ('project', 'company', 'contact', 'project_company')),
    entity_id       bigint not null,
    field           text not null,
    value           text,
    status          text not null default 'unverified' check (status in ('confirmed', 'inferred', 'unverified', 'rejected')),
    confidence      numeric(3, 2),
    method          text not null check (method in ('rule', 'llm', 'manual', 'import')),
    source_lead_id  bigint references leads(id),
    source_url      text,
    quote           text,
    observed_at     timestamptz not null default now()
);
create index observations_entity_idx on observations (entity_type, entity_id, field);

create table duplicate_candidates (          -- PRD §7: review queue, precision first
    id              bigserial primary key,
    entity_type     text not null check (entity_type in ('project', 'company', 'contact')),
    record_a        bigint not null,
    record_b        bigint not null,
    layer           text not null check (layer in ('deterministic', 'candidate', 'semantic')),
    score           numeric(4, 3),
    explanation     text,                    -- why they look the same and what contradicts it
    status          text not null default 'open' check (status in ('open', 'merged', 'not duplicate', 'auto-linked')),
    decided_by      text,
    decided_at      timestamptz,
    unique (entity_type, record_a, record_b)
);

create table audit_log (                     -- PRD §14
    id              bigserial primary key,
    entity_type     text not null,
    entity_id       bigint not null,
    field           text,
    old_value       text,
    new_value       text,
    change_source   text,                    -- import batch, crawler, user
    changed_by      text,
    evidence        text,
    changed_at      timestamptz not null default now()
);

create table outreach_events (               -- Instantly webhooks / reconciliation, idempotent
    id              bigserial primary key,
    contact_id      bigint references contacts(id),
    instantly_lead_id text,
    campaign_id     text,
    event           text not null,           -- sent, replied, bounced, unsubscribed, interested ...
    occurred_at     timestamptz not null,
    idempotency_key text not null unique,
    raw             jsonb
);


-- ====================================================================== 5. operations

create table profiles (                      -- one row per Supabase auth user
    id          uuid primary key,            -- = auth.users.id
    full_name   text,
    role        text not null default 'viewer' check (role in ('admin', 'researcher', 'sales', 'viewer')),
    created_at  timestamptz not null default now()
);

create table import_mappings (               -- PRD §5.2: reusable column mappings for recurring CSV formats
    id              serial primary key,
    name            text not null unique,    -- e.g. 'ImmoScout export v2'
    source_id       int references sources(id),
    header_signature text not null,          -- sorted, normalised header list, used to recognise the format
    mapping         jsonb not null,          -- {"Objekttitel": "project_name", "Anbieter": "developer_name", ...}
    approved_by     uuid references profiles(id),
    created_at      timestamptz not null default now()
);

create table marketing_checks (              -- the separate marketing-status enrichment step
    id          bigserial primary key,
    project_id  bigint references projects(id),
    lead_id     bigint references leads(id), -- before a lead is matched to a project
    channel     text not null check (channel in (
        'immoscout24', 'immowelt', 'kleinanzeigen', 'ohne-makler', 'developer website',
        'project website', 'news', 'web search', 'other portal')),
    found       boolean not null,
    url         text,
    snippet     text,
    result      text check (result in ('not marketed', 'teaser / coming soon', 'marketing live', 'sold / let out')),
    checked_at  timestamptz not null default now(),
    check (project_id is not null or lead_id is not null)
);

create table crawl_jobs (                    -- PRD §8.5 / §14: every crawler, enrichment and sync run
    id              bigserial primary key,
    job_type        text not null check (job_type in (
        'planning crawl', 'website monitor', 'portal crawl', 'search', 'enrichment', 'marketing check',
        'matching', 'instantly sync')),
    source_id       int references sources(id),
    company_id      bigint references companies(id),
    status          text not null default 'queued' check (status in ('queued', 'running', 'done', 'failed')),
    attempts        smallint not null default 0,
    started_at      timestamptz,
    finished_at     timestamptz,
    items_processed int,
    error           text,
    cost_usd        numeric(10, 4)           -- LLM / search API spend
);
create index crawl_jobs_status_idx on crawl_jobs (status, job_type);

create table monitored_pages (               -- PRD §8: pages of company websites, with change detection
    id              bigserial primary key,
    company_id      bigint references companies(id),
    url             text not null unique,
    page_kind       text,                    -- portfolio, project, news, impressum
    frequency       text not null default 'every 2 months' check (frequency in (
        'monthly', 'every 2 months', 'quarterly', 'manual')),
    enabled         boolean not null default true,
    content_hash    char(64),                -- skip unchanged pages
    last_crawled_at timestamptz,
    last_changed_at timestamptz,
    last_status     int,                     -- HTTP status; a 404 does not mean the project was cancelled
    project_id      bigint references projects(id)
);

create table campaigns (                     -- Instantly campaigns
    id                  text primary key,    -- Instantly campaign id
    name                text not null,
    status              text,
    synced_at           timestamptz
);

create table saved_lists (                   -- PRD §12: static snapshots or dynamic saved filters
    id          bigserial primary key,
    name        text not null,
    entity_type text not null check (entity_type in ('project', 'company', 'contact')),
    kind        text not null check (kind in ('static', 'dynamic')),
    filter      jsonb,                       -- dynamic lists: the saved filter
    owner_id    uuid references profiles(id),
    created_at  timestamptz not null default now()
);

create table list_members (                  -- static lists, and manual additions to dynamic ones
    list_id     bigint not null references saved_lists(id) on delete cascade,
    entity_id   bigint not null,
    added_at    timestamptz not null default now(),
    excluded    boolean not null default false,   -- manual removal from a dynamic list
    primary key (list_id, entity_id)
);

alter table outreach_events add constraint outreach_campaign_fk
    foreign key (campaign_id) references campaigns(id);

-- ====================================================================== views

create view leads_by_location as             -- the country / state / city breakdown of the dump
select country_code, state, city, coalesce(verdict, 'unreviewed') as verdict,
       count(*) as leads,
       sum(coalesce(units_max, units_min)) filter (where not units_are_rooms) as known_homes
from leads
group by 1, 2, 3, 4
order by 1, 2, 3, 4;

create view coverage_by_region as            -- Takoua's overview tab, live
select r.country_code, r.name as region, r.priority_group,
       count(m.id) as municipalities,
       count(m.id) filter (where m.manually_tested) as tested,
       count(m.id) filter (where m.coverage_status in ('crawling', 'live')) as crawling,
       (select count(*) from leads l where l.state = r.name) as leads
from regions r
left join municipalities m on m.region_id = r.id
group by r.id
order by r.priority_group, r.name;

create view project_dashboard as             -- PRD §4.1: project-first, newest discovery first
select p.id, p.canonical_name, p.country_code, r.name as region, m.name as municipality,
       p.project_type, p.project_stage, p.verdict,
       (select c.canonical_name from project_companies pc join companies c on c.id = pc.company_id
         where pc.project_id = p.id and pc.role = 'developer' order by pc.verification limit 1) as developer,
       (select count(*) from project_companies pc where pc.project_id = p.id) as companies,
       (select count(*) from contact_projects cp where cp.project_id = p.id) as contacts,
       p.first_discovered_at, p.last_meaningful_update, p.last_verified_at, p.completeness, p.review_status
from projects p
left join regions r on r.id = p.region_id
left join municipalities m on m.id = p.municipality_id
where p.merged_into is null
order by p.first_discovered_at desc;
