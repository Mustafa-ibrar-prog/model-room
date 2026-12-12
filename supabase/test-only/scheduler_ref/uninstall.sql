-- TEST Supabase only (Model Room, prepared 2026-12-11, not applied). Run ONLY through scripts/scheduler-config.sh,
-- which runs this file as ONE transaction (psql --single-transaction -v ON_ERROR_STOP=1) after saving a backup of the
-- live function. Any error, or the connection dropping halfway, rolls back everything: the function stays as it was.
--
-- Known versions of scheduler.dispatch_refresh() (md5 of its body, pg_proc.prosrc):
--   original   bc43bf62833713201a77a683fb09ab0e  supabase/migrations/20261113000100_scheduler_wake.sql
--   installed  7ee37d95aec3b758eda1cdd139dce7c5  the same body with 'main' replaced by scheduler.dispatch_ref()
--
-- uninstall: put scheduler.dispatch_refresh() back exactly as in the 20261113 migration (byte for byte, from
-- original_dispatch_refresh.sql), drop scheduler.dispatch_ref() and remove the refresh_ref setting.

do $guard$
declare h text; sd boolean; cfg text[];
begin
  select md5(prosrc), prosecdef, proconfig into h, sd, cfg from pg_proc where oid = to_regprocedure('scheduler.dispatch_refresh()');
  if h is null then raise exception 'scheduler.dispatch_refresh() does not exist: refusing to uninstall'; end if;
  if h not in ('bc43bf62833713201a77a683fb09ab0e', '7ee37d95aec3b758eda1cdd139dce7c5') then
    raise exception 'scheduler.dispatch_refresh() is not a version this script knows (md5 %): refusing to uninstall', h;
  end if;
  if not sd or cfg is distinct from array['search_path=""'] then
    raise exception 'scheduler.dispatch_refresh() is not SECURITY DEFINER with an empty search_path: refusing to uninstall';
  end if;
end $guard$;

\ir original_dispatch_refresh.sql
drop function if exists scheduler.dispatch_ref();
delete from private.app_settings where key = 'refresh_ref';
do $verify$
begin
  if (select md5(prosrc) from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure) <> 'bc43bf62833713201a77a683fb09ab0e' then
    raise exception 'uninstall check failed: scheduler.dispatch_refresh() is not the original';
  end if;
end $verify$;
