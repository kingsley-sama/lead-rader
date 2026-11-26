-- Run once on an existing Supabase leads table (db/leads.sql already has these for new installs).
-- Adds Takoua's 'L. Late stage' verdict and the 'cancelled / failed' marketing status (review of 10 Nov 2026).
alter table leads drop constraint if exists leads_verdict_check;
alter table leads add constraint leads_verdict_check check (verdict in (
    'A. Qualified - prioritize', 'B. Qualified - verify first', 'C. Commercial / lower priority',
    'L. Late stage - marketing started', 'D. Developer unknown - research',
    'E. Outside criteria - keep and enrich', 'F. Not qualified'));
alter table leads drop constraint if exists leads_marketing_status_check;
alter table leads add constraint leads_marketing_status_check check (marketing_status in (
    'unknown', 'not marketed', 'teaser / coming soon', 'marketing live', 'sold / let out', 'cancelled / failed'));
