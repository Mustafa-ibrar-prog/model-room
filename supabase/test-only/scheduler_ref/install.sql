-- TEST Supabase only (Model Room, prepared 2026-12-11, not applied). Run ONLY through scripts/scheduler-config.sh,
-- which runs this file as ONE transaction (psql --single-transaction -v ON_ERROR_STOP=1) after saving a backup of the
-- live function. Any error, or the connection dropping halfway, rolls back everything: the function stays as it was.
--
-- Known versions of scheduler.dispatch_refresh() (md5 of its body, pg_proc.prosrc):
--   original   bc43bf62833713201a77a683fb09ab0e  supabase/migrations/20261113000100_scheduler_wake.sql
--   installed  7ee37d95aec3b758eda1cdd139dce7c5  the same body with 'main' replaced by scheduler.dispatch_ref()
--
-- install: lets the TEST scheduler's branch come from one settings row (private.app_settings key 'refresh_ref').
-- No row is written here, so after install every dispatch still asks for main: nothing changes until set_ref.sql.

-- TEST database only: refuse anywhere private.app_settings.test_account_controls is not exactly 'on'. Only the TEST
-- project's setup workflow sets it (supabase-preview.yml); a production database never has it.
do $test_only$
begin
  if to_regclass('private.app_settings') is null then
    raise exception 'private.app_settings does not exist: this is not the Model Room TEST database, refusing';
  end if;
  if coalesce((select value from private.app_settings where key = 'test_account_controls'), '<missing>') <> 'on' then
    raise exception 'private.app_settings.test_account_controls is %, not on: this is not the Model Room TEST database, refusing',
      coalesce((select value from private.app_settings where key = 'test_account_controls'), '<missing>');
  end if;
end $test_only$;

do $guard$
declare h text; sd boolean; cfg text[];
begin
  select md5(prosrc), prosecdef, proconfig into h, sd, cfg from pg_proc where oid = to_regprocedure('scheduler.dispatch_refresh()');
  if h is null then raise exception 'scheduler.dispatch_refresh() does not exist: refusing to install'; end if;
  if h not in ('bc43bf62833713201a77a683fb09ab0e', '7ee37d95aec3b758eda1cdd139dce7c5') then
    raise exception 'scheduler.dispatch_refresh() is not a version this script knows (md5 %): refusing to install', h;
  end if;
  if not sd or cfg is distinct from array['search_path=""'] then
    raise exception 'scheduler.dispatch_refresh() is not SECURITY DEFINER with an empty search_path: refusing to install';
  end if;
end $guard$;

-- The branch the scheduler dispatches: the 'refresh_ref' setting when it is a plain branch name, otherwise main.
create or replace function scheduler.dispatch_ref()
returns text
language sql
stable
security definer
set search_path = ''
as $$
  select case when v ~ '^[A-Za-z0-9._/-]{1,100}$' then v else 'main' end
  from (select coalesce((select value from private.app_settings where key = 'refresh_ref'), 'main') as v) s
$$;
revoke all on function scheduler.dispatch_ref() from public, anon, authenticated;
comment on function scheduler.dispatch_ref() is 'Model Room TEST: branch for scheduler dispatches (private.app_settings refresh_ref; default main).';

-- scheduler.dispatch_refresh(): the original body with exactly one change, 'ref' => scheduler.dispatch_ref().
create or replace function scheduler.dispatch_refresh()
returns void
language plpgsql
security definer
set search_path = ''
as $$
declare
  tok text;
  rid bigint;
  p scheduler.plan%rowtype;
  lease interval;
begin
  if coalesce((select value from private.app_settings where key = 'refresh_scheduler'), 'off') <> 'on' then
    return;
  end if;
  select * into p from scheduler.plan where id;
  -- The saving: nothing can be due yet, so no workflow is started. A plan nobody has updated for 6 hours is
  -- treated as broken and dispatched anyway.
  if p.id is not null and now() < p.next_check_at and p.updated_at > now() - interval '6 hours' then
    return;
  end if;
  -- Duplicate protection at the trigger: never two dispatches within 4 minutes (pg_cron catching up, a manual call).
  if exists (select 1 from scheduler.dispatch_log where requested_at > now() - interval '4 minutes' and error is null) then
    return;
  end if;
  select decrypted_secret into tok from vault.decrypted_secrets where name = 'model_room_github_dispatch' limit 1;
  if tok is null then
    if not exists (select 1 from scheduler.dispatch_log where error like 'no token%' and requested_at > now() - interval '1 hour') then
      insert into scheduler.dispatch_log (error) values ('no token in Vault (model_room_github_dispatch)');
    end if;
    return;
  end if;
  select net.http_post(
    url := 'https://api.github.com/repos/Mustafa-ibrar-prog/model-room/actions/workflows/preview.yml/dispatches',
    body := jsonb_build_object('ref', scheduler.dispatch_ref(), 'inputs', jsonb_build_object('mode', 'plan', 'trigger', 'supabase')),
    headers := jsonb_build_object('Authorization', 'Bearer ' || tok, 'Accept', 'application/vnd.github+json',
                                  'X-GitHub-Api-Version', '2022-11-28', 'User-Agent', 'model-room-scheduler',
                                  'Content-Type', 'application/json'),
    timeout_milliseconds := 15000
  ) into rid;
  insert into scheduler.dispatch_log (request_id) values (rid);
  -- Lease: hold the next check off while this run works. The run itself will set the real time when it finishes.
  lease := case when coalesce(p.dispatches_since_update, 0) >= 12 then interval '30 minutes' else interval '15 minutes' end;
  insert into scheduler.plan (id, next_check_at, reason, updated_at, dispatches_since_update)
       values (true, now() + lease, 'dispatched; waiting for the run to report', coalesce(p.updated_at, now()), 1)
  on conflict (id) do update
     set next_check_at = now() + lease,
         reason = 'dispatched; waiting for the run to report',
         dispatches_since_update = scheduler.plan.dispatches_since_update + 1;
  if coalesce(p.dispatches_since_update, 0) = 12
     and not exists (select 1 from scheduler.dispatch_log where error like 'no run has reported%' and requested_at > now() - interval '1 hour') then
    insert into scheduler.dispatch_log (error)
    values ('no run has reported back after 12 dispatches; checking every 30 minutes until one does');
  end if;
exception when others then
  insert into scheduler.dispatch_log (error) values (left(sqlerrm, 300));
end;
$$;
revoke all on function scheduler.dispatch_refresh() from public, anon, authenticated;

do $verify$
begin
  if (select md5(prosrc) from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure) <> '7ee37d95aec3b758eda1cdd139dce7c5' then
    raise exception 'install check failed: scheduler.dispatch_refresh() is not the expected installed version';
  end if;
  if not exists (select 1 from private.app_settings where key = 'refresh_ref') and scheduler.dispatch_ref() <> 'main' then
    raise exception 'install check failed: with no refresh_ref setting the branch must be main';
  end if;
end $verify$;
