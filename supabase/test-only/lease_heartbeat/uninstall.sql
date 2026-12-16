-- TEST Supabase only (Model Room, prepared 2026-12-15, not applied). Run ONLY through scripts/scheduler-config.sh
-- (mode lease-uninstall), which saves a backup first and runs this file as ONE transaction.
--
-- Known versions of scheduler.dispatch_refresh() (md5 of its body, pg_proc.prosrc):
--   installed  7ee37d95aec3b758eda1cdd139dce7c5  scheduler_ref/install.sql: branch from the refresh_ref setting
--   lease      0001fc73647d309a0a91eba6a584dd9e  lease_heartbeat/install.sql
--
-- uninstall: put scheduler.dispatch_refresh() back exactly as the INSTALLED version it replaced (7ee37d95, byte for
-- byte, from installed_dispatch_refresh.sql), keeping the refresh_ref branch setting and scheduler.dispatch_ref()
-- as they are; then drop the lease functions and table and remove the lease_heartbeat setting. The function is
-- restored BEFORE the table is dropped, in the same transaction, so no dispatch can ever see a half-removed state.
-- Not gated on the TEST flag: a rollback must never be blocked. To go all the way back to the 20261113 original,
-- run scheduler_ref/uninstall.sql afterwards (it refuses while the lease version is live).

do $guard$
declare h text; sd boolean; cfg text[];
begin
  select md5(prosrc), prosecdef, proconfig into h, sd, cfg from pg_proc where oid = to_regprocedure('scheduler.dispatch_refresh()');
  if h is null then raise exception 'scheduler.dispatch_refresh() does not exist: refusing to uninstall the lease heartbeat'; end if;
  if h not in ('7ee37d95aec3b758eda1cdd139dce7c5', '0001fc73647d309a0a91eba6a584dd9e') then
    raise exception 'scheduler.dispatch_refresh() is not a version this script knows (md5 %): refusing to uninstall the lease heartbeat', h;
  end if;
  if not sd or cfg is distinct from array['search_path=""'] then
    raise exception 'scheduler.dispatch_refresh() is not SECURITY DEFINER with an empty search_path: refusing to uninstall the lease heartbeat';
  end if;
end $guard$;

\ir installed_dispatch_refresh.sql
drop function if exists scheduler.claim_lease(uuid, bigint, integer);
drop function if exists scheduler.renew_lease(uuid, bigint, integer);
drop function if exists scheduler.release_lease(uuid, bigint, integer);
drop table if exists scheduler.lease;
delete from private.app_settings where key = 'lease_heartbeat';
do $verify$
begin
  if (select md5(prosrc) from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure) <> '7ee37d95aec3b758eda1cdd139dce7c5' then
    raise exception 'uninstall check failed: scheduler.dispatch_refresh() is not the installed (7ee37d95) version';
  end if;
  if to_regclass('scheduler.lease') is not null then
    raise exception 'uninstall check failed: scheduler.lease still exists';
  end if;
end $verify$;
