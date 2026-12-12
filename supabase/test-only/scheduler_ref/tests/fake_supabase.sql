-- Scratch-database stand-ins for the Supabase pieces the scheduler migrations use (pg_net, Vault, pg_cron, API
-- roles). Test use only: never applied to a real project. net.http_post records each request instead of sending it,
-- so a test can read exactly which branch a dispatch would have asked GitHub to run.
do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'anon') then create role anon; end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then create role authenticated; end if;
  if not exists (select 1 from pg_roles where rolname = 'owner_reader') then create role owner_reader; end if;
end $$;

create schema if not exists extensions;
create schema if not exists private;
create schema if not exists net;
create schema if not exists vault;
create schema if not exists cron;

create table if not exists private.app_settings (key text primary key, value text not null);

create table if not exists net.sent (id bigserial primary key, url text, body jsonb, sent_at timestamptz default now());
create table if not exists net._http_response (id bigint, status_code integer, content text, error_msg text, created timestamptz default now());
create or replace function net.http_post(url text, body jsonb, headers jsonb, timeout_milliseconds integer)
returns bigint language sql as $$ insert into net.sent (url, body) values (url, body) returning id $$;

create table if not exists vault.secrets (id uuid default gen_random_uuid(), name text, secret text);
create or replace view vault.decrypted_secrets as select id, name, secret as decrypted_secret from vault.secrets;

create or replace function cron.schedule(job text, sched text, cmd text) returns bigint language sql as $$ select 1::bigint $$;
