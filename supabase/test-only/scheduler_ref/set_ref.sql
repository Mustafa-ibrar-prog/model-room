-- TEST Supabase only (Model Room, prepared 2026-12-11, not applied). Run ONLY through scripts/scheduler-config.sh,
-- which runs this file as ONE transaction (psql --single-transaction -v ON_ERROR_STOP=1) after saving a backup of the
-- live function. Any error, or the connection dropping halfway, rolls back everything: the function stays as it was.
--
-- Known versions of scheduler.dispatch_refresh() (md5 of its body, pg_proc.prosrc):
--   original   bc43bf62833713201a77a683fb09ab0e  supabase/migrations/20261113000100_scheduler_wake.sql
--   installed  7ee37d95aec3b758eda1cdd139dce7c5  the same body with 'main' replaced by scheduler.dispatch_ref()
--   lease      0001fc73647d309a0a91eba6a584dd9e  lease_heartbeat/install.sql (installed + per-dispatch lease token)
--
-- set_ref: choose the branch the TEST scheduler dispatches. psql variable :ref must be main or test/pipeline.
-- Requires install.sql to be in place. Rolling back = running this again with ref=main.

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
  if h is null then raise exception 'scheduler.dispatch_refresh() does not exist: refusing to change the branch (install.sql is not in place)'; end if;
  if h not in ('7ee37d95aec3b758eda1cdd139dce7c5', '0001fc73647d309a0a91eba6a584dd9e') then  -- installed, or installed + lease heartbeat
    raise exception 'scheduler.dispatch_refresh() is not a version this script knows (md5 %): refusing to change the branch (install.sql is not in place)', h;
  end if;
  if not sd or cfg is distinct from array['search_path=""'] then
    raise exception 'scheduler.dispatch_refresh() is not SECURITY DEFINER with an empty search_path: refusing to change the branch (install.sql is not in place)';
  end if;
end $guard$;

select set_config('modelroom.ref', :'ref', true) as ref_for_this_transaction \gset
do $check$
begin
  if current_setting('modelroom.ref') not in ('main', 'test/pipeline') then
    raise exception 'ref must be main or test/pipeline, got %', current_setting('modelroom.ref');
  end if;
end $check$;
insert into private.app_settings (key, value) values ('refresh_ref', current_setting('modelroom.ref'))
on conflict (key) do update set value = excluded.value;
do $verify$
begin
  if scheduler.dispatch_ref() <> current_setting('modelroom.ref') then
    raise exception 'set_ref check failed: scheduler.dispatch_ref() is %, expected %', scheduler.dispatch_ref(), current_setting('modelroom.ref');
  end if;
end $verify$;
