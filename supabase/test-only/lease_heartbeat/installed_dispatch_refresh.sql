-- INSTALLED scheduler.dispatch_refresh() (md5 7ee37d95aec3b758eda1cdd139dce7c5), copied byte for byte from
-- supabase/test-only/scheduler_ref/install.sql (lines below the marker): the version live on TEST before the lease
-- heartbeat. Used by lease_heartbeat/uninstall.sql to put it back exactly. A test checks it still matches install.sql.
-- ---- installed ----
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
