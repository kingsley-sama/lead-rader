-- Supabase access policies (PRD §2.3 / §14). Run after schema.sql.
-- Pipelines (crawlers, matching, Instantly sync) use the service_role key, which bypasses RLS.
-- People sign in through Supabase Auth and get a row in profiles with their role:
--   viewer      read everything
--   sales       read everything, edit contacts and saved lists
--   researcher  read and edit all data
--   admin       everything, including deletes and lifting a suppression

create or replace function app_role() returns text
language sql stable security definer set search_path = public as $$
    select role from profiles where id = auth.uid()
$$;

-- a new auth user gets a viewer profile; an admin promotes them
create or replace function handle_new_user() returns trigger
language plpgsql security definer set search_path = public as $$
begin
    insert into profiles (id, full_name) values (new.id, new.raw_user_meta_data ->> 'full_name')
    on conflict (id) do nothing;
    return new;
end $$;
create trigger on_auth_user_created after insert on auth.users
    for each row execute function handle_new_user();

do $$
declare
    t text;
    editors text;
begin
    foreach t in array array[
        'countries', 'regions', 'municipalities', 'sources', 'import_batches', 'leads',
        'projects', 'companies', 'company_relationships', 'contacts', 'project_companies',
        'contact_companies', 'contact_projects', 'observations', 'duplicate_candidates',
        'audit_log', 'outreach_events', 'profiles', 'import_mappings', 'marketing_checks',
        'crawl_jobs', 'monitored_pages', 'campaigns', 'saved_lists', 'list_members']
    loop
        execute format('alter table %I enable row level security', t);
        execute format('create policy read_all on %I for select to authenticated using (app_role() is not null)', t);

        editors := case
            when t in ('contacts', 'contact_companies', 'contact_projects', 'saved_lists', 'list_members')
                then $q$('admin', 'researcher', 'sales')$q$
            when t in ('profiles', 'audit_log', 'outreach_events', 'campaigns', 'crawl_jobs')
                then $q$('admin')$q$                       -- written by pipelines or admins only
            else $q$('admin', 'researcher')$q$
        end;
        execute format('create policy write_insert on %I for insert to authenticated with check (app_role() in %s)', t, editors);
        execute format('create policy write_update on %I for update to authenticated using (app_role() in %s)', t, editors);
        execute format($f$create policy write_delete on %I for delete to authenticated using (app_role() = 'admin')$f$, t);
    end loop;
end $$;

-- views run with the caller's rights, so they respect the policies above
alter view leads_by_location  set (security_invoker = on);
alter view coverage_by_region set (security_invoker = on);
alter view project_dashboard  set (security_invoker = on);
