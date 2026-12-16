-- TEST Supabase only (Model Room, prepared 2026-12-15, not applied). Run ONLY through scripts/scheduler-config.sh
-- (mode lease on|off), as ONE transaction. psql variable :state must be on or off.
--
-- on:  dispatches to a branch other than main carry a per-dispatch lease token (workflow input `lease`). Only switch
--      on once the dispatched branch's preview.yml declares that input: GitHub refuses a dispatch with an undeclared
--      input, so every dispatch would fail. main never gets a token, whatever this says.
-- off: takes effect on the very next dispatch; the request is then exactly the installed version's. This is the
--      first rollback step, before lease_heartbeat/uninstall.sql or reverting the workflow.
-- Refused unless the lease version of scheduler.dispatch_refresh() (0001fc73647d309a0a91eba6a584dd9e) is live.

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
begin
  if (select md5(prosrc) from pg_proc where oid = to_regprocedure('scheduler.dispatch_refresh()')) is distinct from '0001fc73647d309a0a91eba6a584dd9e' then
    raise exception 'scheduler.dispatch_refresh() is not the lease version: refusing to change lease_heartbeat (lease_heartbeat/install.sql is not in place)';
  end if;
end $guard$;

select set_config('modelroom.lease', :'state', true) as lease_for_this_transaction \gset
do $check$
begin
  if current_setting('modelroom.lease') not in ('on', 'off') then
    raise exception 'state must be on or off, got %', current_setting('modelroom.lease');
  end if;
end $check$;
insert into private.app_settings (key, value) values ('lease_heartbeat', current_setting('modelroom.lease'))
on conflict (key) do update set value = excluded.value;
