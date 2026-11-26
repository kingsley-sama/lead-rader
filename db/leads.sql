-- Supabase: the single central leads table (for now).
-- Every crawler run and CSV import writes here, whatever the country or city.
-- Reference data (states, cities, sources, criteria) stays in Takoua's Excel sheets:
--   data/reference/DACH_sources_by_state.xlsx, data/reference/Leads_evaluation.xlsx
-- Allowed values follow Leads_evaluation.xlsx. The full 25-table design is kept in db/later/.

create table leads (
    id                  bigserial primary key,
    dedupe_key          text not null unique,    -- pipeline|country|city|normalised name: re-imports update, never duplicate
    pipeline            text not null,           -- 'cologne pilot', 'immoscout csv', ...
    import_run          text not null,           -- run label or file name, e.g. '2026-10-22 leads.csv'
    source_record_id    text,                    -- id or rank in the source
    raw                 jsonb,                   -- the original row, untouched

    -- location: plain columns, one table for all cities
    country_code        char(2) not null check (country_code in ('DE', 'AT', 'CH')),
    state               text not null,           -- Bundesland / Kanton
    city                text not null,
    district            text,
    address             text,                    -- approximate allowed, never invented
    postal_code         text,
    planning_reference  text,

    -- project
    project_name        text not null,
    project_type        text,                    -- residential, mixed-use, office, hotel ... as extracted
    type_priority       text check (type_priority in ('P1', 'P2', 'P3')),
    tenure              text not null default 'unknown' check (tenure in ('for sale', 'rental', 'mixed sale/rental', 'unknown')),
    is_subsidised       boolean,
    public_involvement  text not null default 'none' check (public_involvement in (
        'none', 'publicly owned land', 'publicly funded residential', 'municipal developer', 'public-private partnership')),
    units_min           int,
    units_max           int,
    units_are_rooms     boolean not null default false,   -- hotel rooms, not homes
    floor_area_m2       numeric,
    size_priority       text check (size_priority in ('P1', 'P2', 'P3', 'P4')),

    -- stage (1 idea, 2 initiated, 3 early participation, 4 draft published, 5 adopted / permit,
    --        6 marketing started, 7 under construction, 8 completed)
    project_stage       smallint check (project_stage between 1 and 8),
    planning_stage_raw  text,
    last_activity_date  date,
    next_recheck_at     date,

    -- marketing check
    marketing_status    text not null default 'unknown' check (marketing_status in (
        'unknown', 'not marketed', 'teaser / coming soon', 'marketing live', 'sold / let out', 'cancelled / failed')),
    marketing_url       text,
    marketing_checked_at timestamptz,
    project_website     text,

    -- parties & contact
    developer_name      text,
    developer_group     text,
    developer_type      text,                    -- private developer, housing cooperative, municipal housing company ...
    landowner_name      text,
    architect_name      text,
    contact_email       text,
    phone               text,
    website             text,
    managing_directors  text,
    contact_source      text,

    -- triage (Takoua's review)
    verdict             text check (verdict in (
        'A. Qualified - prioritize', 'B. Qualified - verify first', 'C. Commercial / lower priority',
        'L. Late stage - marketing started', 'D. Developer unknown - research', 'E. Outside criteria - keep and enrich', 'F. Not qualified')),
    drop_code           text check (drop_code in ('D1','D2','D3','D4','D5','D6','D7','D8','D9','D10')),
    exclusion_treatment text check (exclusion_treatment in ('watch', 'review', 'keep')),
    verdict_by          text check (verdict_by in ('takoua', 'classifier', 'reviewer')),
    duplicate_of        bigint references leads(id),
    score               smallint,
    score_breakdown     jsonb,
    why                 text,
    next_action         text,
    data_issues         text,
    enrichment_needs    text[],                  -- what is still missing before the lead can be A or B
    review_status       text not null default 'unreviewed' check (review_status in (
        'unreviewed', 'reviewed', 'contacted', 'archived')),

    -- provenance
    source_url          text not null,
    source_title        text,
    other_sources       text[],
    evidence            text,
    published_at        date,
    first_seen_at       timestamptz not null default now(),
    updated_at          timestamptz not null default now(),

    constraint d9_needs_original check (drop_code is distinct from 'D9' or duplicate_of is not null)
);

create index leads_location_idx on leads (country_code, state, city);
create index leads_triage_idx   on leads (verdict, type_priority, size_priority, score desc);

-- counts per country / state / city / verdict
create view leads_by_location with (security_invoker = on) as
select country_code, state, city, coalesce(verdict, 'unreviewed') as verdict,
       count(*) as leads,
       sum(coalesce(units_max, units_min)) filter (where not units_are_rooms) as known_homes
from leads
group by 1, 2, 3, 4
order by 1, 2, 3, 4;

-- Supabase access: signed-in team members can read; pipelines write with the service-role key
-- (which bypasses RLS), so no insert/update policy is needed yet.
alter table leads enable row level security;
create policy leads_read on leads for select to authenticated using (true);
