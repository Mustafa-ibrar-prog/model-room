-- TEST Supabase only (Model Room, prepared 2026-12-15, not applied). Run ONLY through scripts/scheduler-config.sh
-- (mode lease-install), which saves a backup of the live functions first and runs this file as ONE transaction
-- (psql --single-transaction -v ON_ERROR_STOP=1). Any error, or the connection dropping halfway, rolls back everything.
--
-- Known versions of scheduler.dispatch_refresh() (md5 of its body, pg_proc.prosrc):
--   original   bc43bf62833713201a77a683fb09ab0e  supabase/migrations/20261113000100_scheduler_wake.sql
--   installed  7ee37d95aec3b758eda1cdd139dce7c5  scheduler_ref/install.sql: branch from the refresh_ref setting
--   lease      0001fc73647d309a0a91eba6a584dd9e  this file: the installed version plus a per-dispatch lease token
--
-- What it adds (the 15-minute scheduler lease could lapse during a normal 20-minute refresh and start a second run):
--   * scheduler.lease: one row per dispatch that carried a token. The token is sent to GitHub as the workflow input
--     `lease`, so the run it starts (and only that run) can prove which dispatch it came from.
--   * claim_lease / renew_lease / release_lease: the run's heartbeat (scripts/scheduler-heartbeat.sh) keeps the lease
--     of ITS OWN dispatch alive while it works. An older run can never claim or renew a newer dispatch's lease.
--   * dispatch_refresh(): the installed version with three changes only. (1) The plan row is locked first, so two
--     overlapping calls cannot both dispatch. (2) A token is sent only when the setting lease_heartbeat is 'on', the
--     branch is not main (main's workflow does not declare the input, and GitHub refuses undeclared inputs) and the
--     lease table exists. (3) The token row is stored in the same transaction as the dispatch_log row; a failure to
--     store it is logged and never stops the dispatch. GitHub still answers 204: the request asks for nothing new.
-- Nothing is switched on here: lease_heartbeat stays off (no row) until set_lease.sql, so after install every
-- dispatch is byte for byte what it was. Rollback: set_lease.sql off (at once), then uninstall.sql.

-- TEST database only: refuse anywhere private.app_settings.test_account_controls is not exactly 'on'.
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

-- Only on top of the installed branch setting (or this version again): never on the original or anything unknown.
do $guard$
declare h text; sd boolean; cfg text[];
begin
  select md5(prosrc), prosecdef, proconfig into h, sd, cfg from pg_proc where oid = to_regprocedure('scheduler.dispatch_refresh()');
  if h is null then raise exception 'scheduler.dispatch_refresh() does not exist: refusing to install the lease heartbeat'; end if;
  if h not in ('7ee37d95aec3b758eda1cdd139dce7c5', '0001fc73647d309a0a91eba6a584dd9e') then
    raise exception 'scheduler.dispatch_refresh() is not a version this script knows (md5 %): refusing to install the lease heartbeat (it needs scheduler_ref/install.sql in place)', h;
  end if;
  if not sd or cfg is distinct from array['search_path=""'] then
    raise exception 'scheduler.dispatch_refresh() is not SECURITY DEFINER with an empty search_path: refusing to install the lease heartbeat';
  end if;
  if to_regprocedure('scheduler.dispatch_ref()') is null then
    raise exception 'scheduler.dispatch_ref() does not exist: refusing to install the lease heartbeat';
  end if;
end $guard$;

create table if not exists scheduler.lease (
  dispatch_id     bigint primary key references scheduler.dispatch_log (id) on delete cascade,
  token           uuid not null unique,
  issued_at       timestamptz not null default now(),
  run_id          bigint,
  run_attempt     integer,
  claimed_at      timestamptz,
  hard_until      timestamptz,
  renewals        integer not null default 0,
  last_renewed_at timestamptz,
  released_at     timestamptz
);
revoke all on table scheduler.lease from public, anon, authenticated;
alter table scheduler.lease enable row level security;  -- no policies: invisible to the API roles
comment on table scheduler.lease is 'Model Room TEST: per-dispatch lease token and the run that claimed it (lease heartbeat). No secrets.';

-- Every lease function locks the scheduler.plan row first, then the lease row, the same order as dispatch_refresh()
-- and set_next_check() (which locks only the plan row), so they serialise and can never deadlock.

-- A run claims the lease of the dispatch that started it. Refused (a reason, never an error) unless the token is
-- that of the NEWEST dispatch, that dispatch is still waiting for a run to report, and nobody else has claimed it.
create or replace function scheduler.claim_lease(p_token uuid, p_run bigint, p_attempt integer)
returns text
language plpgsql
security definer
set search_path = ''
as $$
declare p scheduler.plan%rowtype; l scheduler.lease%rowtype; g bigint;
begin
  select * into p from scheduler.plan where id for update;
  select * into l from scheduler.lease where token = p_token for update;
  if not found then return 'refused: unknown token'; end if;
  select max(id) into g from scheduler.dispatch_log where request_id is not null and error is null;
  if l.dispatch_id is distinct from g then
    return 'refused: superseded by a newer dispatch';
  end if;
  if l.run_id is not null then
    if l.run_id = p_run and l.run_attempt = p_attempt and l.released_at is null then
      return 'claimed (already) dispatch ' || l.dispatch_id;
    end if;
    return format('refused: already claimed by run %s attempt %s', l.run_id, l.run_attempt);
  end if;
  if p.id is null or p.dispatches_since_update = 0 then
    if p.id is not null and p.updated_at > l.issued_at and p.updated_by is distinct from p_run::text then
      return format('refused: answered by run %s at %s; refreshing without a lease', coalesce(p.updated_by, '?'), p.updated_at);
    end if;
    return 'refused: no dispatch waiting';
  end if;
  if now() > l.issued_at + interval '60 minutes' then
    return 'refused: dispatch too old';
  end if;
  update scheduler.lease
     set run_id = p_run, run_attempt = p_attempt, claimed_at = now(), hard_until = now() + interval '45 minutes'
   where dispatch_id = l.dispatch_id;
  return 'claimed dispatch ' || l.dispatch_id;
end;
$$;

-- Keep the claimed lease alive: next check no earlier than 15 minutes from now, never later than 60 minutes after
-- the claim, never shortened. Refused once the run has reported, a newer dispatch exists, the claim was released,
-- 45 minutes have passed (the deploy job's limit) or 9 renewals were made. updated_at is never touched, so the
-- scheduler's 6-hour "plan is broken" safety net and the 12-dispatch back-off work exactly as before.
create or replace function scheduler.renew_lease(p_token uuid, p_run bigint, p_attempt integer)
returns text
language plpgsql
security definer
set search_path = ''
as $$
declare p scheduler.plan%rowtype; l scheduler.lease%rowtype; g bigint; out_at timestamptz;
begin
  select * into p from scheduler.plan where id for update;
  select * into l from scheduler.lease where token = p_token for update;
  if not found then return 'refused: unknown token'; end if;
  if l.run_id is distinct from p_run or l.run_attempt is distinct from p_attempt then return 'refused: not the owner'; end if;
  if l.released_at is not null then return 'refused: released'; end if;
  if p.id is null or p.dispatches_since_update = 0 then return 'refused: run already reported'; end if;
  select max(id) into g from scheduler.dispatch_log where request_id is not null and error is null;
  if l.dispatch_id is distinct from g then return 'refused: superseded by a newer dispatch'; end if;
  if now() >= l.hard_until then return 'refused: lifetime reached (45 minutes)'; end if;
  if l.renewals >= 9 then return 'refused: lifetime reached (9 renewals)'; end if;
  out_at := greatest(p.next_check_at, least(now() + interval '15 minutes', l.claimed_at + interval '60 minutes'));
  update scheduler.plan set next_check_at = out_at, reason = left('lease renewed by run ' || p_run, 300) where id;
  update scheduler.lease set renewals = renewals + 1, last_renewed_at = now() where dispatch_id = l.dispatch_id;
  return 'renewed until ' || out_at;
end;
$$;

-- The run is done with its lease (its own final report, set_next_check(), sets the real next check).
create or replace function scheduler.release_lease(p_token uuid, p_run bigint, p_attempt integer)
returns text
language plpgsql
security definer
set search_path = ''
as $$
begin
  update scheduler.lease set released_at = now()
   where token = p_token and run_id = p_run and run_attempt = p_attempt and released_at is null;
  return case when found then 'released' else 'nothing to release' end;
end;
$$;

revoke all on function scheduler.claim_lease(uuid, bigint, integer) from public, anon, authenticated;
revoke all on function scheduler.renew_lease(uuid, bigint, integer) from public, anon, authenticated;
revoke all on function scheduler.release_lease(uuid, bigint, integer) from public, anon, authenticated;
do $owner_reader$
begin
  if exists (select 1 from pg_roles where rolname = 'owner_reader') then
    revoke all on table scheduler.lease from owner_reader;
    revoke all on function scheduler.claim_lease(uuid, bigint, integer), scheduler.renew_lease(uuid, bigint, integer),
                           scheduler.release_lease(uuid, bigint, integer) from owner_reader;
  end if;
end $owner_reader$;

-- scheduler.dispatch_refresh(): the installed version (7ee37d95) with the three changes described at the top.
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
  ref text;
  lt uuid;
  send_lease boolean;
  lid bigint;
begin
  if coalesce((select value from private.app_settings where key = 'refresh_scheduler'), 'off') <> 'on' then
    return;
  end if;
  -- Lease heartbeat (2026-12-15): lock the plan row first, so two overlapping calls cannot both dispatch.
  select * into p from scheduler.plan where id for update;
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
  -- Lease heartbeat: a token only when switched on, never to main (its workflow has no `lease` input) and only when
  -- the lease table exists. Otherwise the request is exactly the installed version's.
  ref := scheduler.dispatch_ref();
  send_lease := ref <> 'main'
                and coalesce((select value from private.app_settings where key = 'lease_heartbeat'), 'off') = 'on'
                and to_regclass('scheduler.lease') is not null;
  lt := case when send_lease then gen_random_uuid() end;
  select net.http_post(
    url := 'https://api.github.com/repos/Mustafa-ibrar-prog/model-room/actions/workflows/preview.yml/dispatches',
    body := jsonb_build_object('ref', ref, 'inputs', jsonb_build_object('mode', 'plan', 'trigger', 'supabase')
                                                 || case when send_lease then jsonb_build_object('lease', lt::text) else '{}'::jsonb end),
    headers := jsonb_build_object('Authorization', 'Bearer ' || tok, 'Accept', 'application/vnd.github+json',
                                  'X-GitHub-Api-Version', '2022-11-28', 'User-Agent', 'model-room-scheduler',
                                  'Content-Type', 'application/json'),
    timeout_milliseconds := 15000
  ) into rid;
  insert into scheduler.dispatch_log (request_id) values (rid) returning id into lid;
  -- The token row commits with the dispatch_log row and the queued request (pg_net sends only after commit), so the
  -- run can never ask for a token that does not exist yet. If it cannot be stored, the dispatch still goes out: the
  -- run's claim is then refused and it refreshes without a lease, as before.
  if send_lease then
    begin
      insert into scheduler.lease (dispatch_id, token) values (lid, lt);
    exception when others then
      insert into scheduler.dispatch_log (error) values (left('lease token not stored: ' || sqlerrm, 300));
    end;
  end if;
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
  if (select md5(prosrc) from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure) <> '0001fc73647d309a0a91eba6a584dd9e' then
    raise exception 'install check failed: scheduler.dispatch_refresh() is not the expected lease version (md5 %)',
      (select md5(prosrc) from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure);
  end if;
  if to_regclass('scheduler.lease') is null or to_regprocedure('scheduler.renew_lease(uuid, bigint, integer)') is null then
    raise exception 'install check failed: the lease table or functions are missing';
  end if;
end $verify$;
