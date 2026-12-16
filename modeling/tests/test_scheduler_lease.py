"""TEST scheduler lease heartbeat (supabase/test-only/lease_heartbeat, scripts/scheduler-heartbeat.sh), 2026-12-15.

Each database test gets a fresh scratch database built from the real scheduler migrations, the installed TEST branch
setting (scheduler_ref/install.sql, refresh_ref = test/pipeline, as live on TEST) and the lease heartbeat install, on
top of stand-ins for pg_net / Vault / pg_cron (scheduler_ref/tests/fake_supabase.sql). net.http_post only records the
request; like the real pg_net it is part of the caller's transaction. Nothing here touches a real project.

Needs MODELROOM_TEST_PG (libpq key=value settings for a scratch server), as test_scheduler_config.py.
"""
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SR = ROOT / "supabase" / "test-only" / "scheduler_ref"
LH = ROOT / "supabase" / "test-only" / "lease_heartbeat"
CFG = ROOT / "scripts" / "scheduler-config.sh"
HB = ROOT / "scripts" / "scheduler-heartbeat.sh"
WF = ROOT / ".github" / "workflows" / "preview.yml"
MIGRATIONS = ["20261104000100_refresh_scheduler", "20261106000100_scheduler_health_split", "20261113000100_scheduler_wake"]
ORIG, NEW, LEASE = "bc43bf62833713201a77a683fb09ab0e", "7ee37d95aec3b758eda1cdd139dce7c5", "0001fc73647d309a0a91eba6a584dd9e"
BASE = os.environ.get("MODELROOM_TEST_PG", "")
needs_pg = pytest.mark.skipif(not BASE or shutil.which("psql") is None, reason="needs MODELROOM_TEST_PG and psql")


def body(sql: str) -> str:
    return sql.split("as $$", 1)[1].split("$$;", 1)[0]


def fn_block(text: str, name: str = "scheduler.dispatch_refresh()") -> str:
    a = text.index(f"create or replace function {name}")
    end = f"revoke all on function {name} from public, anon, authenticated;\n"
    return text[a:text.index(end, a) + len(end)]


# ---------------------------------------------------------------- file checks (no database)
def test_the_restore_copy_is_the_installed_version_byte_for_byte():
    installed = fn_block((SR / "install.sql").read_text())
    copy = (LH / "installed_dispatch_refresh.sql").read_text().split("-- ---- installed ----\n", 1)[1]
    assert copy == installed
    assert hashlib.md5(body(copy).encode()).hexdigest() == NEW


def test_the_lease_version_changes_only_the_reviewed_lines():
    new = body(fn_block((SR / "install.sql").read_text()))
    lease = body(fn_block((LH / "install.sql").read_text()))
    assert hashlib.md5(lease.encode()).hexdigest() == LEASE
    diff = [l for l in difflib.ndiff(new.splitlines(), lease.splitlines()) if l[:2] in ("- ", "+ ")]
    removed = [l[2:].strip() for l in diff if l.startswith("- ")]
    # Exactly three lines of the installed version are replaced: the unlocked plan read, the request body, and the
    # dispatch_log insert (now returning its id). Everything else - guards, URL, headers, the lease, the back-off,
    # the error handler - is unchanged, so GitHub gets the same request and still answers 204.
    assert removed == [
        "select * into p from scheduler.plan where id;",
        "body := jsonb_build_object('ref', scheduler.dispatch_ref(), 'inputs', jsonb_build_object('mode', 'plan', 'trigger', 'supabase')),",
        "insert into scheduler.dispatch_log (request_id) values (rid);",
    ]
    added = "\n".join(l[2:] for l in diff if l.startswith("+ "))
    assert "select * into p from scheduler.plan where id for update;" in added
    assert "ref <> 'main'" in added and "'lease_heartbeat'" in added and "to_regclass('scheduler.lease') is not null" in added
    assert "insert into scheduler.dispatch_log (request_id) values (rid) returning id into lid;" in added
    assert "'lease token not stored: '" in added


def test_fingerprints_agree_everywhere():
    for f in ("install.sql", "uninstall.sql", "set_lease.sql"):
        assert LEASE in (LH / f).read_text(), f
    assert NEW in (LH / "install.sql").read_text() and NEW in (LH / "uninstall.sql").read_text()
    assert LEASE in (SR / "set_ref.sql").read_text()                     # branch switching still works with the lease
    assert LEASE not in (SR / "install.sql").read_text()                 # ...but scheduler_ref install/uninstall refuse it
    assert LEASE not in (SR / "uninstall.sql").read_text()
    s = CFG.read_text()
    assert f"LEASE={LEASE}" in s and f"NEW={NEW}" in s and f"ORIG={ORIG}" in s


def test_uninstall_restores_the_function_before_dropping_the_table():
    u = (LH / "uninstall.sql").read_text()
    assert u.index("\\ir installed_dispatch_refresh.sql") < u.index("drop table if exists scheduler.lease")
    assert "test_account_controls" not in u                              # rollback is never blocked by the TEST flag


# ---------------------------------------------------------------- scratch database
def psql(url, *args, inp=None, cwd=None, check=True):
    r = subprocess.run(["psql", url, "-v", "ON_ERROR_STOP=1", "-qtAX", *args], input=inp, cwd=cwd, text=True, capture_output=True)
    if check:
        assert r.returncode == 0, r.stderr
    return r


def sql(url, q):
    return psql(url, "-c", q).stdout.strip()


def apply(url, d, f, *args, check=True):
    return psql(url, "--single-transaction", *args, "-f", f, cwd=d, check=check)


def build(lease=True, ref="test/pipeline"):
    name = "lease_" + uuid.uuid4().hex[:10]
    subprocess.run(["psql", f"{BASE} dbname=postgres", "-qc", f"create database {name}"], check=True, capture_output=True)
    url = f"{BASE} dbname={name}"
    psql(url, inp=(SR / "tests" / "fake_supabase.sql").read_text())
    for m in MIGRATIONS:
        psql(url, inp="\n".join(l for l in (ROOT / f"supabase/migrations/{m}.sql").read_text().splitlines() if not l.startswith("create extension")))
    sql(url, "insert into private.app_settings values ('refresh_scheduler', 'on'), ('test_account_controls', 'on');"
             " insert into vault.secrets (name, secret) values ('model_room_github_dispatch', 'x');")
    apply(url, SR, "install.sql")
    if ref:
        apply(url, SR, "set_ref.sql", "-v", f"ref={ref}")
    if lease:
        apply(url, LH, "install.sql")
    return name, url


def drop(name):
    subprocess.run(["psql", f"{BASE} dbname=postgres", "-qc", f"drop database {name} with (force)"], capture_output=True)


@pytest.fixture
def db():
    """Installed branch setting on test/pipeline + lease heartbeat installed, setting still off (no row)."""
    name, url = build()
    yield url
    drop(name)


@pytest.fixture
def db_on(db):
    """As db, with lease_heartbeat switched on (through the real set_lease.sql)."""
    apply(db, LH, "set_lease.sql", "-v", "state=on")
    return db


@pytest.fixture
def db_installed_only():
    """The state live on TEST today: installed branch setting (7ee37d95) on test/pipeline, no lease heartbeat."""
    name, url = build(lease=False)
    yield url
    drop(name)


def cfg(url, tmp_path, *args, check=True):
    env = {**os.environ, "MODELROOM_ODDS_DB_URL": url, "SCHEDCFG_BACKUP_DIR": str(tmp_path / "backup")}
    env.pop("GITHUB_ACTIONS", None)
    r = subprocess.run(["bash", str(CFG), *args], env=env, text=True, capture_output=True)
    assert (r.returncode == 0) == check, r.stdout + r.stderr
    return r


def md5(url):
    return sql(url, "select md5(prosrc) from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure")


def live(url):
    return {"md5": md5(url),
            "def": sql(url, "select pg_get_functiondef('scheduler.dispatch_refresh()'::regprocedure)"),
            "acl": sql(url, "select coalesce(proacl::text, '') from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure"),
            "ref_fn": sql(url, "select to_regprocedure('scheduler.dispatch_ref()') is not null"),
            "ref_row": sql(url, "select coalesce((select value from private.app_settings where key = 'refresh_ref'), '<none>')"),
            "lease_row": sql(url, "select coalesce((select value from private.app_settings where key = 'lease_heartbeat'), '<none>')"),
            "lease_table": sql(url, "select to_regclass('scheduler.lease') is not null"),
            "lease_fns": sql(url, "select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace"
                                  " where n.nspname = 'scheduler' and p.proname in ('claim_lease', 'renew_lease', 'release_lease')")}


def make_due(url):
    """The scheduler's wake time has come and the last dispatch is older than the 4-minute guard."""
    sql(url, "update scheduler.plan set next_check_at = now() - interval '1 minute', updated_at = now();"
             " update scheduler.dispatch_log set requested_at = requested_at - interval '5 minutes';")
    if sql(url, "select to_regclass('scheduler.lease') is not null") == "t":
        sql(url, "update scheduler.lease set issued_at = issued_at - interval '5 minutes'")


def dispatch(url):
    """One real dispatch_refresh() call when due; returns (request body, token or None)."""
    make_due(url)
    n = int(sql(url, "select count(*) from net.sent"))
    sql(url, "select scheduler.dispatch_refresh()")
    assert int(sql(url, "select count(*) from net.sent")) == n + 1, sql(url, "select error from scheduler.dispatch_log order by id desc limit 1")
    b = json.loads(sql(url, "select body from net.sent order by id desc limit 1"))
    return b, b["inputs"].get("lease")


def lapse(url, minutes=16):
    """Time passes with nobody renewing: the dispatch, its token and any claim are `minutes` older."""
    sql(url, f"update scheduler.dispatch_log set requested_at = requested_at - interval '{minutes} minutes';"
             f" update scheduler.lease set issued_at = issued_at - interval '{minutes} minutes',"
             f"   claimed_at = claimed_at - interval '{minutes} minutes', hard_until = hard_until - interval '{minutes} minutes';"
             f" update scheduler.plan set next_check_at = next_check_at - interval '{minutes} minutes'")


def claim(url, tok, run, att=1):
    return sql(url, f"select scheduler.claim_lease('{tok}', {run}, {att})")


def renew(url, tok, run, att=1):
    return sql(url, f"select scheduler.renew_lease('{tok}', {run}, {att})")


def release(url, tok, run, att=1):
    return sql(url, f"select scheduler.release_lease('{tok}', {run}, {att})")


def report(url, run, minutes=180, why="next slot afternoon"):
    """The run's final scheduler report (scripts/scheduler-next.sh -> set_next_check)."""
    return sql(url, f"select scheduler.set_next_check(now() + interval '{minutes} minutes', '{why}', '{run}')")


def plan(url):
    r = sql(url, "select json_build_object('next', next_check_at, 'mins', round(extract(epoch from next_check_at - now()) / 60, 1),"
                 " 'reason', reason, 'updated_at', updated_at, 'updated_by', updated_by, 'n', dispatches_since_update)"
                 " from scheduler.plan")
    return json.loads(r)


def lease_row(url, tok):
    return json.loads(sql(url, f"select row_to_json(l) from scheduler.lease l where token = '{tok}'"))


# ---------------------------------------------------------------- install / uninstall / setting
@needs_pg
def test_install_changes_no_dispatch_until_switched_on(db_installed_only, tmp_path):
    url = db_installed_only
    before_body, _ = dispatch(url)
    r = cfg(url, tmp_path, "lease-install")
    assert "before: dispatch_refresh: installed (branch" in r.stdout
    assert "after:  dispatch_refresh: installed + lease heartbeat" in r.stdout
    assert "lease heartbeat: setting=off | lease table: True | dispatches carry a lease token: False" in r.stdout
    after = live(url)
    assert after["md5"] == LEASE and after["lease_row"] == "<none>" and after["ref_row"] == "test/pipeline"
    assert sql(url, "select prosecdef::text || ' ' || proconfig::text from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure") == 'true {"search_path=\\"\\""}'
    after_body, tok = dispatch(url)
    assert after_body == before_body and tok is None                   # byte for byte the installed request
    assert sql(url, "select count(*) from scheduler.lease") == "0"
    cfg(url, tmp_path, "lease-install")                                  # idempotent
    assert md5(url) == LEASE


@needs_pg
def test_install_needs_the_installed_branch_setting(tmp_path):
    name, url = build(lease=False, ref=None)
    try:
        apply(url, SR, "uninstall.sql")                                   # back to the 20261113 original
        assert md5(url) == ORIG
        r = cfg(url, tmp_path, "lease-install", check=False)
        assert "needs scheduler_ref/install.sql in place" in r.stderr and md5(url) == ORIG
        assert sql(url, "select to_regclass('scheduler.lease') is null") == "t"
    finally:
        drop(name)


@needs_pg
def test_install_refuses_an_unknown_version(db_installed_only, tmp_path):
    url = db_installed_only
    sql(url, "create or replace function scheduler.dispatch_refresh() returns void language plpgsql security definer set search_path = '' as $$ begin null; end $$")
    before = live(url)
    for mode in ("lease-install", "lease-uninstall"):
        r = cfg(url, tmp_path, mode, check=False)
        assert "not a version this script knows" in r.stderr
        assert live(url) == before


@needs_pg
@pytest.mark.parametrize("setting", [None, "off", "ON", ""])
def test_install_and_switching_are_refused_outside_the_test_database(db_installed_only, tmp_path, setting):
    url = db_installed_only
    sql(url, "delete from private.app_settings where key = 'test_account_controls'")
    if setting is not None:
        sql(url, f"insert into private.app_settings values ('test_account_controls', '{setting}')")
    before = live(url)
    r = cfg(url, tmp_path, "lease-install", check=False)
    assert "this is not the Model Room TEST database, refusing" in r.stderr and live(url) == before


@needs_pg
def test_switching_on_and_off(db, tmp_path):
    r = cfg(db, tmp_path, "lease", "on")
    assert "lease heartbeat: setting=on | lease table: True | dispatches carry a lease token: True" in r.stdout
    assert dispatch(db)[1] is not None
    r = cfg(db, tmp_path, "lease", "off")                                  # first rollback step: effective at once
    assert "dispatches carry a lease token: False" in r.stdout
    assert dispatch(db)[1] is None
    cfg(db, tmp_path, "lease", "maybe", check=False)
    bad = apply(db, LH, "set_lease.sql", "-v", "state=maybe", check=False)
    assert bad.returncode != 0 and "state must be on or off" in bad.stderr and live(db)["lease_row"] == "off"


@needs_pg
def test_switching_is_refused_before_install_and_outside_test(db_installed_only, db, tmp_path):
    r = cfg(db_installed_only, tmp_path, "lease", "on", check=False)
    assert "lease_heartbeat/install.sql is not in place" in r.stderr and live(db_installed_only)["lease_row"] == "<none>"
    sql(db, "update private.app_settings set value = 'off' where key = 'test_account_controls'")
    r = cfg(db, tmp_path, "lease", "on", check=False)
    assert "not the Model Room TEST database" in r.stderr and live(db)["lease_row"] == "<none>"


@needs_pg
def test_uninstall_restores_the_installed_version_exactly(db_installed_only, tmp_path):
    url = db_installed_only
    before = live(url)
    before_body, _ = dispatch(url)
    cfg(url, tmp_path, "lease-install")
    cfg(url, tmp_path, "lease", "on")
    dispatch(url)
    r = cfg(url, tmp_path, "lease-uninstall")
    assert "after:  dispatch_refresh: installed (branch from the refresh_ref setting) | dispatches ask for: test/pipeline" in r.stdout
    assert live(url) == before                                            # 7ee37d95, definition, privileges, branch row kept
    assert dispatch(url)[0] == before_body


@needs_pg
def test_uninstall_works_with_the_test_flag_off(db_on, tmp_path):
    sql(db_on, "update private.app_settings set value = 'off' where key = 'test_account_controls'")
    cfg(db_on, tmp_path, "lease-uninstall")
    assert md5(db_on) == NEW and live(db_on)["lease_table"] == "f"


@needs_pg
@pytest.mark.parametrize("step", ["install.sql", "uninstall.sql"])
def test_a_failure_halfway_changes_nothing(db_installed_only, step):
    url = db_installed_only
    if step == "uninstall.sql":
        apply(url, LH, "install.sql")
        apply(url, LH, "set_lease.sql", "-v", "state=on")
    before = live(url)
    r = psql(url, "--single-transaction", "-f", step, "-c", "select 1/0", cwd=LH, check=False)
    assert r.returncode != 0 and "division by zero" in r.stderr
    assert live(url) == before


@needs_pg
def test_branch_switching_still_works_and_scheduler_ref_uninstall_waits(db_on, tmp_path):
    r = cfg(db_on, tmp_path, "ref", "main")                               # scheduler-ref keeps working with the lease
    assert "dispatches ask for: main" in r.stdout and md5(db_on) == LEASE
    b, tok = dispatch(db_on)
    assert b["ref"] == "main" and tok is None                             # main never gets a token
    cfg(db_on, tmp_path, "ref", "test/pipeline")
    assert dispatch(db_on)[0]["ref"] == "test/pipeline"
    for mode in ("uninstall", "install"):                                 # scheduler_ref files refuse the lease version
        r = cfg(db_on, tmp_path, mode, check=False)
        assert "not a version this script knows" in r.stderr and md5(db_on) == LEASE


@needs_pg
def test_verify_backup_checks_the_expected_version(db_installed_only, tmp_path):
    url = db_installed_only
    cfg(url, tmp_path, "backup")
    bk = sorted((tmp_path / "backup").glob("*-backup"))[0]
    r = cfg(url, tmp_path, "verify-backup", str(bk), "installed")
    assert f"live now {NEW} | installed (scheduler_ref) {NEW}" in r.stdout and "fingerprint: OK (backup = live = installed (scheduler_ref))" in r.stdout
    r = cfg(url, tmp_path, "verify-backup", str(bk), check=False)        # default stays the 20261113 original
    assert "fingerprint: MISMATCH" in r.stdout
    cfg(url, tmp_path, "lease-install")
    cfg(url, tmp_path, "backup")
    bk2 = sorted((tmp_path / "backup").glob("*-backup"))[-1]
    assert "fingerprint: OK" in cfg(url, tmp_path, "verify-backup", str(bk2), "lease").stdout
    assert "fingerprint: MISMATCH" in cfg(url, tmp_path, "verify-backup", str(bk2), "installed", check=False).stdout
    cfg(url, tmp_path, "verify-backup", str(bk2), "bogus", check=False)


# ---------------------------------------------------------------- the dispatch: token, gate, 204, atomicity
@needs_pg
def test_a_dispatch_carries_its_own_token(db_on):
    b, tok = dispatch(db_on)
    assert b == {"ref": "test/pipeline", "inputs": {"mode": "plan", "trigger": "supabase", "lease": tok}}
    uuid.UUID(tok)
    assert sql(db_on, "select count(*) from scheduler.dispatch_log where request_id is not null") == "1"
    assert sql(db_on, f"select l.dispatch_id = d.id from scheduler.lease l join scheduler.dispatch_log d on d.id = l.dispatch_id where l.token = '{tok}'") == "t"
    assert plan(db_on)["n"] == 1 and plan(db_on)["reason"] == "dispatched; waiting for the run to report"
    tok2 = dispatch(db_on)[1]
    assert tok2 != tok and sql(db_on, "select count(*) from scheduler.lease") == "2"


@needs_pg
def test_no_token_when_off_or_to_main(db):
    assert dispatch(db)[1] is None                                       # setting absent = off
    apply(db, LH, "set_lease.sql", "-v", "state=off")
    assert dispatch(db)[1] is None                                       # setting off
    apply(db, LH, "set_lease.sql", "-v", "state=on")
    db_on = db
    sql(db_on, "update private.app_settings set value = 'main' where key = 'refresh_ref'")
    b, tok = dispatch(db_on)
    assert b == {"ref": "main", "inputs": {"mode": "plan", "trigger": "supabase"}} and tok is None
    assert sql(db_on, "select count(*) from scheduler.lease") == "0"


@needs_pg
def test_a_missing_lease_table_never_stops_a_dispatch(db_on):
    sql(db_on, "drop table scheduler.lease")
    b, tok = dispatch(db_on)
    assert tok is None and b["ref"] == "test/pipeline"
    assert sql(db_on, "select count(*) from scheduler.dispatch_log where error is not null") == "0"


@needs_pg
def test_a_token_that_cannot_be_stored_never_stops_a_dispatch(db_on):
    sql(db_on, "create function scheduler.fail_lease() returns trigger language plpgsql as $$ begin raise exception 'disk full'; end $$;"
               " create trigger t before insert on scheduler.lease for each row execute function scheduler.fail_lease();")
    b, tok = dispatch(db_on)
    assert tok is not None                                                # the request went out
    assert sql(db_on, "select error from scheduler.dispatch_log where error is not null") == "lease token not stored: disk full"
    assert plan(db_on)["n"] == 1                                          # the lease was still taken
    assert claim(db_on, tok, 1) == "refused: unknown token"               # the run refreshes without a lease


@needs_pg
def test_a_later_failure_rolls_back_request_log_and_token_together(db_on):
    sql(db_on, "create function scheduler.fail_plan() returns trigger language plpgsql as $$ begin raise exception 'plan write failed'; end $$;"
               " create trigger t before update on scheduler.plan for each row when (new.reason like 'dispatched%') execute function scheduler.fail_plan();")
    make_due(db_on)
    sql(db_on, "select scheduler.dispatch_refresh()")
    assert sql(db_on, "select count(*) from net.sent") == "0"             # nothing queued for pg_net
    assert sql(db_on, "select count(*) from scheduler.lease") == "0"
    assert sql(db_on, "select count(*) || ' ' || max(error) from scheduler.dispatch_log") == "1 plan write failed"


@needs_pg
def test_the_204_bookkeeping_is_unchanged(db_on):
    dispatch(db_on)
    sql(db_on, "insert into net._http_response (id, status_code, content) select request_id, 204, '' from scheduler.dispatch_log where request_id is not null;"
               " select scheduler.check_dispatches();")
    h = json.loads(sql(db_on, "select row_to_json(h) from scheduler.health h"))
    assert h["last_accepted"] is not None and h["failures_24h"] == 0 and h["awaiting_response"] == 0


def bg(url, *statements, tag):
    """One session running `statements` (e.g. begin; ...; pg_sleep; commit) in the background."""
    args = ["psql", url, "-v", "ON_ERROR_STOP=1", "-qtAX", "-c", f"set application_name = {tag}"]
    for s in statements:
        args += ["-c", s]
    return subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def wait_for(url, tag, what="pg_sleep"):
    for _ in range(100):
        if sql(url, f"select count(*) from pg_stat_activity where application_name = '{tag}' and query like '%{what}%'") == "1":
            return
        time.sleep(0.05)
    raise AssertionError(f"{tag} never reached {what}")


@needs_pg
def test_the_token_is_never_visible_before_the_request_can_be_sent(db_on):
    make_due(db_on)
    p = bg(db_on, "begin", "select scheduler.dispatch_refresh()", "select pg_sleep(1.5)", "commit", tag="disp")
    wait_for(db_on, "disp")
    # Inside the open transaction: pg_net's worker cannot see the queued request, and a run could not see the token.
    assert sql(db_on, "select (select count(*) from net.sent) || ' ' || (select count(*) from scheduler.lease) || ' ' ||"
                      " (select count(*) from scheduler.dispatch_log)") == "0 0 0"
    p.wait(timeout=20)
    assert p.returncode == 0, p.stderr.read()
    assert sql(db_on, "select (select count(*) from net.sent) || ' ' || (select count(*) from scheduler.lease) || ' ' ||"
                      " (select count(*) from scheduler.dispatch_log)") == "1 1 1"


@needs_pg
def test_overlapping_dispatch_calls_send_only_one_request(db_on):
    make_due(db_on)
    p = bg(db_on, "begin", "select scheduler.dispatch_refresh()", "select pg_sleep(1.5)", "commit", tag="first")
    wait_for(db_on, "first")
    t0 = time.monotonic()
    sql(db_on, "select scheduler.dispatch_refresh()")                    # waits on the plan-row lock, then sees the lease
    waited = time.monotonic() - t0
    p.wait(timeout=20)
    assert waited >= 1.0, waited
    assert sql(db_on, "select count(*) from net.sent") == "1" and sql(db_on, "select count(*) from scheduler.lease") == "1"


# ---------------------------------------------------------------- claim / renew / release
@needs_pg
def test_claim_renew_release(db_on):
    _, tok = dispatch(db_on)
    assert claim(db_on, tok, 101) == f"claimed dispatch {lease_row(db_on, tok)['dispatch_id']}"
    assert claim(db_on, tok, 101).startswith("claimed (already)")          # the same run again: fine
    assert claim(db_on, tok, 202) == "refused: already claimed by run 101 attempt 1"
    assert claim(db_on, tok, 101, 2) == "refused: already claimed by run 101 attempt 1"   # a re-run attempt
    assert claim(db_on, str(uuid.uuid4()), 101) == "refused: unknown token"
    before = plan(db_on)
    assert renew(db_on, tok, 101).startswith("renewed until")
    after = plan(db_on)
    assert 14.5 <= after["mins"] <= 15.1 and after["updated_at"] == before["updated_at"] and after["n"] == before["n"] == 1
    assert after["reason"] == "lease renewed by run 101"
    assert renew(db_on, tok, 202) == "refused: not the owner" and renew(db_on, tok, 101, 2) == "refused: not the owner"
    assert release(db_on, tok, 202) == "nothing to release"
    assert release(db_on, tok, 101) == "released" and release(db_on, tok, 101) == "nothing to release"
    assert renew(db_on, tok, 101) == "refused: released"
    assert claim(db_on, tok, 101) == "refused: already claimed by run 101 attempt 1"


@needs_pg
def test_renewal_never_shortens_and_never_exceeds_sixty_minutes(db_on):
    _, tok = dispatch(db_on)
    claim(db_on, tok, 1)
    sql(db_on, "update scheduler.plan set next_check_at = now() + interval '30 minutes'")   # the 12-dispatch back-off
    renew(db_on, tok, 1)
    assert 29.5 <= plan(db_on)["mins"] <= 30.1                            # not shortened to 15
    sql(db_on, "update scheduler.plan set next_check_at = now(); update scheduler.lease set claimed_at = now() - interval '50 minutes', hard_until = now() + interval '1 minute'")
    renew(db_on, tok, 1)
    assert 9.5 <= plan(db_on)["mins"] <= 10.1                             # capped at claimed_at + 60 minutes


@needs_pg
def test_renewal_lifetime_limits(db_on):
    _, tok = dispatch(db_on)
    claim(db_on, tok, 1)
    for i in range(9):
        assert renew(db_on, tok, 1).startswith("renewed"), i
    assert renew(db_on, tok, 1) == "refused: lifetime reached (9 renewals)"
    sql(db_on, "update scheduler.lease set renewals = 0, hard_until = now() - interval '1 second'")
    assert renew(db_on, tok, 1) == "refused: lifetime reached (45 minutes)"
    assert lease_row(db_on, tok)["hard_until"] is not None


@needs_pg
def test_a_claim_needs_a_dispatch_still_waiting_and_not_too_old(db_on):
    _, tok = dispatch(db_on)
    sql(db_on, "update scheduler.lease set issued_at = now() - interval '61 minutes'")
    assert claim(db_on, tok, 1) == "refused: dispatch too old"
    _, tok2 = dispatch(db_on)
    report(db_on, 1)                                                      # its own run reported before claiming
    assert claim(db_on, tok2, 1) == "refused: no dispatch waiting"


# ---------------------------------------------------------------- an older run can never hold a newer run's lease
@needs_pg
def test_a_running_while_b_is_dispatched_and_queued(db_on):
    _, ta = dispatch(db_on)                                               # run A (id 1000) starts
    assert claim(db_on, ta, 1000).startswith("claimed") and renew(db_on, ta, 1000).startswith("renewed")
    lapse(db_on)                                                          # A's renewals stall past the lease
    _, tb = dispatch(db_on)                                               # Supabase dispatches B; B waits in the queue
    lease_b = plan(db_on)
    assert renew(db_on, ta, 1000) == "refused: superseded by a newer dispatch"
    assert claim(db_on, ta, 1000) == "refused: superseded by a newer dispatch"
    # (A can never present B's token: it exists only in B's own workflow inputs.)
    assert plan(db_on)["next"] == lease_b["next"]                          # B's lease untouched by A
    assert lease_row(db_on, tb)["run_id"] is None
    assert claim(db_on, tb, 2000).startswith("claimed") and renew(db_on, tb, 2000).startswith("renewed")
    assert renew(db_on, ta, 1000) == "refused: superseded by a newer dispatch"
    assert lease_row(db_on, tb)["run_id"] == 2000 and lease_row(db_on, ta)["run_id"] == 1000


@needs_pg
def test_a_late_starting_older_run_cannot_take_the_newer_dispatch(db_on):
    """Round-3 scenario: A queued behind another deploy for over 15 minutes, B dispatched meanwhile, A starts first."""
    _, ta = dispatch(db_on)
    lapse(db_on)
    _, tb = dispatch(db_on)
    assert claim(db_on, ta, 1000) == "refused: superseded by a newer dispatch"     # A only holds its own token
    assert renew(db_on, ta, 1000) == "refused: not the owner"
    assert claim(db_on, tb, 2000).startswith("claimed")


@needs_pg
def test_b_claims_before_any_report(db_on):
    _, ta = dispatch(db_on)
    lapse(db_on)
    _, tb = dispatch(db_on)
    assert plan(db_on)["n"] == 2
    assert claim(db_on, tb, 2000).startswith("claimed")
    assert claim(db_on, ta, 1000) == "refused: superseded by a newer dispatch"


@needs_pg
def test_same_slot_a_reports_before_b_starts(db_on, tmp_path, monkeypatch):
    """Today's 20:45 case: A finishes midday and reports; B (queued, also planned midday) starts 7 seconds later."""
    _, ta = dispatch(db_on)
    claim(db_on, ta, 1000)
    renew(db_on, ta, 1000)
    lapse(db_on)
    _, tb = dispatch(db_on)
    report(db_on, 1000, minutes=190, why="next slot afternoon:2026-12-15")
    before = plan(db_on)
    r = claim(db_on, tb, 2000)
    assert r.startswith("refused: answered by run 1000 at") and r.endswith("refreshing without a lease")
    after = plan(db_on)
    assert after == before and after["n"] == 0 and after["reason"] == "next slot afternoon:2026-12-15"
    assert renew(db_on, ta, 1000) == "refused: run already reported"
    # B's deploy re-check: the slot it planned is already done, so it publishes nothing.
    assert pending(tmp_path, monkeypatch, [{"slot": "midday:2026-12-15", "status": "success"}], ["midday:2026-12-15"]) == []


@needs_pg
def test_different_slot_a_reports_before_b_starts(db_on, tmp_path, monkeypatch):
    """B planned midday plus a pregame slot that opened after A planned: B still refreshes the pregame, unleased."""
    _, ta = dispatch(db_on)
    claim(db_on, ta, 1000)
    lapse(db_on)
    _, tb = dispatch(db_on)
    report(db_on, 1000, minutes=10, why="retry: pregame:nba:2026-12-16T00:00:00+00:00")   # A's planner sees it due
    assert claim(db_on, tb, 2000).startswith("refused: answered by run 1000")
    left = pending(tmp_path, monkeypatch, [{"slot": "midday:2026-12-15", "status": "success"}],
                   ["midday:2026-12-15", "pregame:nba:2026-12-16T00:00:00+00:00"])
    assert left == ["pregame:nba:2026-12-16T00:00:00+00:00"]              # B refreshes it, exactly as before the heartbeat
    # The planner's retry time is NOT overridden: run C may be dispatched while B works (today's behaviour) and its
    # own deploy re-check then finds the slot done. B's refusal never touched the plan.
    assert 9.5 <= plan(db_on)["mins"] <= 10.1
    sql(db_on, "update scheduler.plan set next_check_at = now() - interval '1 second'")
    sql(db_on, "update scheduler.dispatch_log set requested_at = requested_at - interval '5 minutes'")
    sql(db_on, "select scheduler.dispatch_refresh()")
    tc = sql(db_on, "select token from scheduler.lease order by dispatch_id desc limit 1")
    assert tc not in (ta, tb)
    assert claim(db_on, tb, 2000) == "refused: superseded by a newer dispatch"
    report(db_on, 2000)                                                   # B finishes and reports
    assert claim(db_on, tc, 3000).startswith("refused: answered by run 2000")
    assert pending(tmp_path, monkeypatch, [{"slot": "midday:2026-12-15", "status": "success"},
                                           {"slot": "pregame:nba:2026-12-16T00:00:00+00:00", "status": "success"}],
                   ["pregame:nba:2026-12-16T00:00:00+00:00"]) == []


def pending(tmp_path, monkeypatch, rows, slot_ids):
    from modelroom import refresh_plan as R
    log = tmp_path / "refresh_log.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(R, "LOG", log)
    return R.pending(slot_ids)


# ---------------------------------------------------------------- the final report racing a renewal
@needs_pg
def test_race_renewal_first_then_final_report(db_on):
    _, tok = dispatch(db_on)
    claim(db_on, tok, 1)
    p = bg(db_on, "begin", f"select scheduler.renew_lease('{tok}', 1, 1)", "select pg_sleep(1.5)", "commit", tag="hbfirst")
    wait_for(db_on, "hbfirst")
    t0 = time.monotonic()
    report(db_on, 1, minutes=120, why="planner time")                     # waits for the renewal's row lock
    waited = time.monotonic() - t0
    p.wait(timeout=20)
    assert p.returncode == 0 and waited >= 1.0, waited
    after = plan(db_on)
    assert 119.5 <= after["mins"] <= 120.1 and after["reason"] == "planner time" and after["n"] == 0 and after["updated_by"] == "1"
    assert renew(db_on, tok, 1) == "refused: run already reported"


@needs_pg
def test_race_final_report_first_then_renewal(db_on):
    _, tok = dispatch(db_on)
    claim(db_on, tok, 1)
    renewals = lease_row(db_on, tok)["renewals"]
    p = bg(db_on, "begin", "select scheduler.set_next_check(now() + interval '120 minutes', 'planner time', '1')",
           "select pg_sleep(1.5)", "commit", tag="repfirst")
    wait_for(db_on, "repfirst")
    t0 = time.monotonic()
    r = renew(db_on, tok, 1)                                              # waits, then sees the committed report
    waited = time.monotonic() - t0
    p.wait(timeout=20)
    assert p.returncode == 0 and waited >= 1.0, waited
    assert r == "refused: run already reported"
    after = plan(db_on)
    assert 119.5 <= after["mins"] <= 120.1 and after["reason"] == "planner time" and after["n"] == 0
    assert lease_row(db_on, tok)["renewals"] == renewals


# ---------------------------------------------------------------- crash and recovery
@needs_pg
def test_a_crashed_run_is_retried_once_its_renewals_stop(db_on):
    _, ta = dispatch(db_on)
    claim(db_on, ta, 1000)
    renew(db_on, ta, 1000)
    sql(db_on, "select scheduler.dispatch_refresh()")                    # still leased: nothing sent
    assert sql(db_on, "select count(*) from net.sent") == "1"
    # The runner disappears: no more renewals, no final report. 16 minutes later the lease has lapsed.
    lapse(db_on)
    sql(db_on, "update scheduler.dispatch_log set requested_at = requested_at - interval '5 minutes'")
    sql(db_on, "select scheduler.dispatch_refresh()")
    sql(db_on, "select scheduler.dispatch_refresh()")                    # a second tick: the guard and the new lease hold
    assert sql(db_on, "select count(*) from net.sent") == "2"            # exactly one retry
    tb = sql(db_on, "select token from scheduler.lease order by dispatch_id desc limit 1")
    assert tb != ta and plan(db_on)["n"] == 2
    assert renew(db_on, ta, 1000) == "refused: superseded by a newer dispatch"   # if A comes back, it cannot hold on
    assert claim(db_on, tb, 2000).startswith("claimed") and renew(db_on, tb, 2000).startswith("renewed")
    report(db_on, 2000)                                                   # recovery: the retry reports, back to normal
    assert plan(db_on)["n"] == 0


@needs_pg
def test_retention_removes_tokens_with_their_dispatch(db_on):
    _, tok = dispatch(db_on)
    sql(db_on, "update scheduler.dispatch_log set requested_at = now() - interval '31 days'; select scheduler.check_dispatches()")
    assert sql(db_on, "select count(*) from scheduler.lease") == "0"


@needs_pg
def test_only_the_owner_can_touch_the_lease(db_on):
    _, tok = dispatch(db_on)
    for role in ("anon", "authenticated", "owner_reader"):
        for f in ("claim_lease", "renew_lease", "release_lease"):
            assert sql(db_on, f"select has_function_privilege('{role}', 'scheduler.{f}(uuid, bigint, integer)', 'execute')") == "f", (role, f)
        assert sql(db_on, f"select has_table_privilege('{role}', 'scheduler.lease', 'select')") == "f", role
    assert sql(db_on, "select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'scheduler'"
                      " and p.proname in ('claim_lease', 'renew_lease', 'release_lease') and p.prosecdef and p.proconfig = array['search_path=\"\"']") == "3"
    assert sql(db_on, "select relrowsecurity from pg_class where oid = 'scheduler.lease'::regclass") == "t"


# ---------------------------------------------------------------- scripts/scheduler-heartbeat.sh against the scratch database
def hb(url, tmp_path, mode, token="", run="555", attempt="1", interval="1", extra_env=None, timeout=30):
    env = {k: v for k, v in os.environ.items() if k not in ("SUPABASE_DB_URL", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")}
    env.update({"MODELROOM_ODDS_DB_URL": url or "", "HEARTBEAT_DIR": str(tmp_path), "HEARTBEAT_INTERVAL": interval,
                "LEASE_TOKEN": token, "RUN_ID": run, "RUN_ATTEMPT": attempt, **(extra_env or {})})
    r = subprocess.run(["/bin/bash", str(HB), mode], env=env, text=True, capture_output=True, timeout=timeout)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout + r.stderr


def wait_log(tmp_path, pattern, timeout=20):
    log = tmp_path / "lease-heartbeat.log"
    for _ in range(int(timeout * 10)):
        if log.exists() and re.search(pattern, log.read_text()):
            return log.read_text()
        time.sleep(0.1)
    raise AssertionError(f"{pattern!r} not in log: {log.read_text() if log.exists() else '(none)'}")


@needs_pg
def test_script_start_renews_in_the_background_and_stop_releases(db_on, tmp_path):
    _, tok = dispatch(db_on)
    t0 = time.monotonic()
    out = hb(db_on, tmp_path, "start", token=tok)                         # returns at once: the step does not hang
    assert time.monotonic() - t0 < 10 and "claim: claimed dispatch" in out and "renewing in the background" in out
    pid = int((tmp_path / "lease-heartbeat.pid").read_text())
    wait_log(tmp_path, r"renew 2: renewed")                               # still running after the start step exited
    os.kill(pid, 0)
    assert lease_row(db_on, tok)["renewals"] >= 2
    out = hb(db_on, tmp_path, "stop", token=tok)
    assert f"stopped the background renewals (pid {pid})" in out and "release: released" in out
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert lease_row(db_on, tok)["released_at"] is not None and renew(db_on, tok, 555) == "refused: released"


@needs_pg
def test_script_loop_stops_at_the_first_refusal(db_on, tmp_path):
    _, tok = dispatch(db_on)
    hb(db_on, tmp_path, "start", token=tok, interval="1")
    wait_log(tmp_path, r"renew 1: renewed")
    report(db_on, 555)                                                    # the run's final report lands first
    log = wait_log(tmp_path, r"stopping: refused: run already reported")
    assert "renew 9" not in log
    pid = int((tmp_path / "lease-heartbeat.pid").read_text())
    out = hb(db_on, tmp_path, "stop", token=tok)
    assert "had already ended" in out or f"stopped the background renewals (pid {pid})" in out
    assert lease_row(db_on, tok)["renewals"] == 1


@needs_pg
def test_script_makes_at_most_nine_renewals(db_on, tmp_path):
    _, tok = dispatch(db_on)
    hb(db_on, tmp_path, "start", token=tok, interval="1")
    log = wait_log(tmp_path, r"stopping: 9 renewals made", timeout=30)
    assert log.count(": renewed") == 9 and lease_row(db_on, tok)["renewals"] == 9
    hb(db_on, tmp_path, "stop", token=tok)


@needs_pg
def test_script_keeps_going_through_a_database_blip(db_on, tmp_path):
    _, tok = dispatch(db_on)
    sql(db_on, "alter function scheduler.renew_lease(uuid, bigint, integer) rename to renew_lease_away")
    hb(db_on, tmp_path, "start", token=tok, interval="1")
    wait_log(tmp_path, r"renew 1: database call failed")
    sql(db_on, "alter function scheduler.renew_lease_away(uuid, bigint, integer) rename to renew_lease")
    log = wait_log(tmp_path, r"renew \d: renewed")
    assert "stopping" not in log.split("database call failed")[0]
    hb(db_on, tmp_path, "stop", token=tok)


@needs_pg
def test_script_does_nothing_when_the_claim_is_refused(db_on, tmp_path):
    _, ta = dispatch(db_on)
    lapse(db_on)
    dispatch(db_on)
    out = hb(db_on, tmp_path, "start", token=ta)
    assert "claim: refused: superseded by a newer dispatch" in out
    assert not (tmp_path / "lease-heartbeat.pid").exists()
    out = hb(db_on, tmp_path, "stop", token=ta)
    assert "stopped" not in out and "release: nothing to release" in out


@needs_pg
def test_script_does_nothing_without_the_lease_functions(db_installed_only, tmp_path):
    out = hb(db_installed_only, tmp_path, "start", token=str(uuid.uuid4()))
    assert "the lease functions are not installed here: nothing to do" in out
    assert not (tmp_path / "lease-heartbeat.pid").exists()


def test_script_does_nothing_without_a_token_url_or_psql(tmp_path):
    assert "no lease token" in hb("", tmp_path, "start")
    assert "not a UUID" in hb("x", tmp_path, "start", token="1; drop table y")
    assert "no run id" in hb("x", tmp_path, "start", token=str(uuid.uuid4()), run="")
    assert "no database URL" in hb("", tmp_path, "start", token=str(uuid.uuid4()))
    assert "psql not available" in hb("host=nowhere", tmp_path, "start", token=str(uuid.uuid4()), extra_env={"PATH": "/nonexistent"})
    assert hb("", tmp_path, "stop") == ""                                 # a normal run without a token: silent
    assert "usage" in hb("", tmp_path, "bogus")
    assert not (tmp_path / "lease-heartbeat.pid").exists()


@needs_pg
def test_script_never_prints_the_database_url(db_on, tmp_path):
    _, tok = dispatch(db_on)
    secret_url = f"{db_on} password=SUPERSECRET123 application_name=hb"
    out = hb(secret_url, tmp_path, "start", token=tok)
    wait_log(tmp_path, r"renew 1: renewed")
    out += hb(secret_url, tmp_path, "stop", token=tok)
    assert "SUPERSECRET123" not in out and "SUPERSECRET123" not in (tmp_path / "lease-heartbeat.log").read_text()


# ---------------------------------------------------------------- workflow structure (no database)
yaml = pytest.importorskip("yaml")


def wf():
    d = yaml.safe_load(WF.read_text())
    return d, d[True] if True in d else d["on"]


def test_workflow_inputs_for_the_lease():
    _, on = wf()
    i = on["workflow_dispatch"]["inputs"]
    assert i["lease"] == {"description": "set by the TEST scheduler only (per-dispatch lease token); leave empty",
                          "required": False, "default": "", "type": "string"}
    assert i["lease_heartbeat"]["options"] == ["off", "on"] and i["lease_heartbeat"]["default"] == "off"
    assert i["backup_expect"]["options"] == ["original", "installed", "lease"] and i["backup_expect"]["default"] == "original"
    assert {"scheduler-lease-install", "scheduler-lease", "scheduler-lease-uninstall"} <= set(i["mode"]["options"])
    assert len(i) <= 25


def test_heartbeat_steps_are_placed_gated_and_never_fail_the_refresh():
    d, _ = wf()
    steps = d["jobs"]["deploy"]["steps"]
    names = [s.get("name", s.get("uses")) for s in steps]
    start = names.index("Keep the scheduler lease while this refresh runs")
    stop = names.index("Stop the scheduler lease heartbeat")
    assert names[start - 1] == "Connect to the sportsbook snapshot store (TEST Supabase; nothing printed)"
    assert names[start + 1] == "Download, validate and project"
    assert names[stop + 1] == "Tell the scheduler when to wake next"
    assert stop > names.index("Publish Gemini decisions to the preview branch")
    s, t = steps[start], steps[stop]
    assert s["if"] == ("steps.plan.outputs.data == 'yes' && github.event_name == 'workflow_dispatch'"
                       " && github.event.inputs.trigger == 'supabase' && github.event.inputs.lease != ''")
    assert t["if"] == "always()"
    for st, mode in ((s, "start"), (t, "stop")):
        assert st["continue-on-error"] is True and st["run"] == f"bash scripts/scheduler-heartbeat.sh {mode}"
        assert st["env"] == {"LEASE_TOKEN": "${{ github.event.inputs.lease }}", "RUN_ID": "${{ github.run_id }}",
                             "RUN_ATTEMPT": "${{ github.run_attempt }}"}      # the token reaches the script only via env
    assert "secrets" not in json.dumps(s) and "secrets" not in json.dumps(t)
    assert d["jobs"]["deploy"]["concurrency"] == {"group": "preview", "cancel-in-progress": False}


def test_scheduler_job_runs_the_lease_modes():
    d, _ = wf()
    job = d["jobs"]["scheduler-config"]
    step = next(s for s in job["steps"] if s.get("name", "").startswith("Scheduler setting"))
    run = re.sub(r"\s+", " ", step["run"])
    assert "scheduler-lease-install) bash scripts/scheduler-config.sh lease-install ;;" in run
    assert 'scheduler-lease) bash scripts/scheduler-config.sh lease "$LEASE_STATE" ;;' in run
    assert "scheduler-lease-uninstall) bash scripts/scheduler-config.sh lease-uninstall ;;" in run
    assert step["env"]["LEASE_STATE"] == "${{ github.event.inputs.lease_heartbeat }}"
    ver = next(s for s in job["steps"] if s.get("name") == "Verify the saved backup (scheduler-backup only)")
    assert ver["env"]["EXPECT"] == "${{ github.event.inputs.backup_expect || 'original' }}"
    assert 'verify-backup "$d" "$EXPECT"' in ver["run"]
    assert job["if"] == "startsWith(github.event.inputs.mode, 'scheduler-') && github.ref_name != 'main'"


# ---------------------------------------------------------------- end-to-end backup verification (review of PR #30)
def script_regex():
    """The exact pattern verify_backup() in scripts/scheduler-config.sh uses to find the function body."""
    m = re.search(r're\.compile\(r"(.+?)", re\.S\)', CFG.read_text())
    return re.compile(m.group(1), re.S)


def parsed_md5(text):
    i = text.find("CREATE OR REPLACE FUNCTION scheduler.dispatch_refresh()")
    m = script_regex().search(text, i)
    return hashlib.md5(m.group(2).encode()).hexdigest(), m.group(1)


def new_backup(url, tmp_path):
    cfg(url, tmp_path, "backup")
    return sorted((tmp_path / "backup").glob("*-backup"))[-1]


def resum(bk):
    subprocess.run("sha256sum scheduler_functions.sql privileges.txt state.json > SHA256SUMS", shell=True, cwd=bk, check=True)


@needs_pg
@pytest.mark.parametrize("version", ["installed", "lease"])
def test_real_backup_verifies_against_its_expected_version(version, tmp_path):
    """Steps 1-3: a real backup() of each live version, verified end to end (checksums, saved body, state, live)."""
    name, url = build(lease=(version == "lease"))
    try:
        want = {"installed": NEW, "lease": LEASE}[version]
        assert md5(url) == want
        bk = new_backup(url, tmp_path)
        assert json.loads((bk / "state.json").read_text())["dispatch_refresh_md5"] == want
        copy = tmp_path / "downloaded" / bk.name
        shutil.copytree(bk, copy)                                        # as the workflow's artifact download
        r = cfg(url, tmp_path, "verify-backup", str(copy), version)
        label = {"installed": "installed (scheduler_ref)", "lease": "installed + lease heartbeat"}[version]
        assert "checksums: OK (3 files)" in r.stdout
        assert f"fingerprint: backup {want} | recorded at backup time {want} | live now {want} | {label} {want}" in r.stdout
        assert f"fingerprint: OK (backup = live = {label})" in r.stdout
        # Independently of the script: the saved body is byte for byte the live prosrc.
        assert parsed_md5((copy / "scheduler_functions.sql").read_text()) == (want, "$function$")
        # Every other expected version is rejected for the same backup.
        for other in {"original", "installed", "lease"} - {version}:
            r = cfg(url, tmp_path, "verify-backup", str(copy), other, check=False)
            assert r.returncode == 1 and "fingerprint: MISMATCH" in r.stdout, other
        # The saved definitions replay to the identical function (the backup is a usable restore point).
        before = live(url)
        sql(url, "create or replace function scheduler.dispatch_refresh() returns void language plpgsql security definer set search_path = '' as $$ begin null; end $$")
        psql(url, "--single-transaction", "-f", str(copy / "scheduler_functions.sql"))
        assert live(url) == before
    finally:
        drop(name)


@needs_pg
@pytest.mark.parametrize("version", ["installed", "lease"])
def test_a_corrupted_saved_definition_is_rejected(version, tmp_path):
    """Step 4: one character changed inside the saved dispatch_refresh() body."""
    name, url = build(lease=(version == "lease"))
    try:
        bk = new_backup(url, tmp_path)
        fn = bk / "scheduler_functions.sql"
        text = fn.read_text()
        a = text.index("CREATE OR REPLACE FUNCTION scheduler.dispatch_refresh()")
        b = text.index("'dispatched; waiting for the run to report'", a)
        fn.write_text(text[:b] + text[b:].replace("dispatched;", "dispatched,", 1))
        r = cfg(url, tmp_path, "verify-backup", str(bk), version, check=False)    # as saved: checksums catch it
        assert r.returncode == 1 and "checksums: FAILED" in r.stdout and "fingerprint" not in r.stdout
        resum(bk)                                                          # even with matching checksums...
        r = cfg(url, tmp_path, "verify-backup", str(bk), version, check=False)
        assert r.returncode == 1 and "checksums: OK" in r.stdout and "fingerprint: MISMATCH" in r.stdout
        assert f"live now {md5(url)}" in r.stdout and re.search(r"fingerprint: backup ([0-9a-f]{32})", r.stdout).group(1) != md5(url)
        # A truncated definition (no closing dollar quote) is rejected too, never read as a body.
        fn.write_text(text[:text.index("$function$", a) + len("$function$")] + "\ndeclare\n")
        resum(bk)
        r = cfg(url, tmp_path, "verify-backup", str(bk), version, check=False)
        assert r.returncode == 1 and "scheduler.dispatch_refresh() not found in the backup" in r.stdout
    finally:
        drop(name)


@needs_pg
def test_a_backup_of_a_different_fingerprint_is_rejected(tmp_path):
    """Step 5: a backup of the installed version (7ee37d95) does not pass once the lease version is live, either way."""
    name, url = build(lease=False)
    try:
        bk = new_backup(url, tmp_path)                                     # saved: 7ee37d95
        apply(url, LH, "install.sql")                                      # live:  0001fc73
        for want in ("lease", "installed"):
            r = cfg(url, tmp_path, "verify-backup", str(bk), want, check=False)
            assert r.returncode == 1 and "checksums: OK" in r.stdout
            assert f"fingerprint: backup {NEW} | recorded at backup time {NEW} | live now {LEASE}" in r.stdout
            assert "fingerprint: MISMATCH" in r.stdout
        # A state.json edited to claim the live version (with matching checksums) is still caught by the saved body.
        st = json.loads((bk / "state.json").read_text())
        st["dispatch_refresh_md5"] = LEASE
        (bk / "state.json").write_text(json.dumps(st))
        resum(bk)
        r = cfg(url, tmp_path, "verify-backup", str(bk), "lease", check=False)
        assert r.returncode == 1 and f"fingerprint: backup {NEW} | recorded at backup time {LEASE} | live now {LEASE}" in r.stdout
        # And a saved body swapped for a different function's definition is caught by its md5.
        text = (bk / "scheduler_functions.sql").read_text()
        live_def = sql(url, "select pg_get_functiondef('scheduler.dispatch_refresh()'::regprocedure)")
        a = text.index("CREATE OR REPLACE FUNCTION scheduler.dispatch_refresh()")
        e = text.index("$function$", text.index("AS $function$", a) + 13) + len("$function$")
        (bk / "scheduler_functions.sql").write_text(text[:a] + live_def + text[e:])
        resum(bk)
        r = cfg(url, tmp_path, "verify-backup", str(bk), "lease")          # now genuinely a backup of the live version
        assert "fingerprint: OK" in r.stdout
        r = cfg(url, tmp_path, "verify-backup", str(bk), "installed", check=False)
        assert r.returncode == 1 and "fingerprint: MISMATCH" in r.stdout
    finally:
        drop(name)


@needs_pg
def test_the_parser_matches_postgresql_function_definition_output(db_on, tmp_path):
    """Step 6: the script's pattern against PostgreSQL 16's exact pg_get_functiondef() text."""
    pat = script_regex()
    assert pat.pattern == r"\nAS (\$[A-Za-z_]*\$)(.*?)\1"
    d = sql(db_on, "select pg_get_functiondef('scheduler.dispatch_refresh()'::regprocedure)")
    # The exact header PostgreSQL writes; the body starts right after "AS $function$" and ends at the closing tag.
    assert d.startswith("CREATE OR REPLACE FUNCTION scheduler.dispatch_refresh()\n RETURNS void\n LANGUAGE plpgsql\n"
                        " SECURITY DEFINER\n SET search_path TO ''\nAS $function$\n")
    assert d.endswith("\n$function$")
    m = pat.search(d)
    assert m.group(1) == "$function$"
    assert m.group(2) == psql(db_on, "-c", "select prosrc from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure").stdout[:-1]
    prosrc_md5 = md5(db_on)
    assert hashlib.md5(m.group(2).encode()).hexdigest() == prosrc_md5 == LEASE
    # Bodies containing $function$, $$ or other tags: PostgreSQL picks another tag ($functionx$) and the
    # backreference still closes on the right one, so the extracted text is exactly prosrc.
    bodies = {
        "plain": "begin null; end",
        "has_function_tag": "begin perform '$function$ and $$ and $x$'; end",
        "has_functionx_too": "begin perform '$function$ $functionx$'; end",
        "nested_quote": "begin execute $q$select 1$q$; end",
        "ends_with_newlines": "\nbegin\n  null;\nend\n\n",
    }
    for i, (k, b) in enumerate(bodies.items()):
        sql(db_on, f"create function scheduler.zz_parse_{i}() returns void language plpgsql as $outer${b}$outer$")
        d = sql(db_on, f"select pg_get_functiondef('scheduler.zz_parse_{i}()'::regprocedure)")
        m = pat.search(d)
        assert m.group(2) == b, k
        assert hashlib.md5(m.group(2).encode()).hexdigest() == sql(db_on, f"select md5(prosrc) from pg_proc where oid = 'scheduler.zz_parse_{i}()'::regprocedure"), k
    # Inside a real backup, functions are saved in name order; the lazy match stops at dispatch_refresh's own
    # closing tag and never runs into the next function (claim_lease sorts before it, release_lease/renew_lease after).
    bk = new_backup(db_on, tmp_path)
    text = (bk / "scheduler_functions.sql").read_text()
    assert text.index("FUNCTION scheduler.claim_lease") < text.index("FUNCTION scheduler.dispatch_refresh()") < text.index("FUNCTION scheduler.renew_lease")
    got, tag = parsed_md5(text)
    assert (got, tag) == (LEASE, "$function$")
    assert "fingerprint: OK" in cfg(db_on, tmp_path, "verify-backup", str(bk), "lease").stdout


# ---------------------------------------------------------------- scheduler-check: lease security (2026-12-16)
@needs_pg
def test_check_reports_lease_security_all_pass(db, tmp_path):
    before = live(db)
    r = cfg(db, tmp_path, "check")
    out = r.stdout
    assert "lease security (read-only; intended privileged role = the owner, postgres):" in out
    for line in ("PASS  RLS on scheduler.lease: enabled=True, policies=0",
                 "PASS  table privileges: owner only",
                 "PASS  PUBLIC on scheduler.lease: no privileges",
                 "PASS  anon on scheduler.lease: no access", "PASS  anon EXECUTE on the lease functions: none",
                 "PASS  authenticated on scheduler.lease: no access", "PASS  authenticated EXECUTE on the lease functions: none",
                 "PASS  owner_reader on scheduler.lease: no access", "PASS  owner_reader EXECUTE on the lease functions: none",
                 "PASS  lease functions present: claim_lease, release_lease, renew_lease",
                 "PASS  claim_lease EXECUTE: owner postgres; granted to postgres",
                 "PASS  renew_lease SECURITY DEFINER, empty search_path: definer=True, config=['search_path=\"\"']",
                 "lease security: all checks passed"):
        assert line in out, line
    assert "FAIL" not in out
    assert live(db) == before                                              # read-only


@needs_pg
def test_check_without_the_lease_has_nothing_to_check(db_installed_only, tmp_path):
    r = cfg(db_installed_only, tmp_path, "check")
    assert "lease security: the lease heartbeat is not installed (nothing to check)" in r.stdout


@needs_pg
@pytest.mark.parametrize("tamper, fail", [
    ("alter table scheduler.lease disable row level security", "RLS on scheduler.lease"),
    ("grant select on scheduler.lease to owner_reader", "owner_reader on scheduler.lease"),
    ("grant select on scheduler.lease to public", "PUBLIC on scheduler.lease"),
    ("grant select (token) on scheduler.lease to authenticated", "table privileges"),
    ("grant update on scheduler.lease to anon", "anon on scheduler.lease"),
    ("grant execute on function scheduler.renew_lease(uuid, bigint, integer) to anon", "anon EXECUTE on the lease functions"),
    ("grant execute on function scheduler.claim_lease(uuid, bigint, integer) to public", "claim_lease EXECUTE"),
    ("grant execute on function scheduler.release_lease(uuid, bigint, integer) to owner_reader", "owner_reader EXECUTE on the lease functions"),
    ("alter function scheduler.claim_lease(uuid, bigint, integer) set search_path = public", "claim_lease SECURITY DEFINER, empty search_path"),
    ("alter function scheduler.release_lease(uuid, bigint, integer) security invoker", "release_lease SECURITY DEFINER, empty search_path"),
    ("drop function scheduler.release_lease(uuid, bigint, integer)", "lease functions present"),
    ("grant execute on function scheduler.renew_lease(uuid, bigint, integer) to {extra}", "renew_lease EXECUTE"),
])
def test_check_fails_on_any_weakened_lease_security(db, tmp_path, tamper, fail):
    extra = "lease_extra_" + uuid.uuid4().hex[:8]                         # roles are server-wide: unique, removed after
    if "{extra}" in tamper:
        sql(db, f"create role {extra}")
    sql(db, tamper.format(extra=extra))
    before = live(db)
    r = cfg(db, tmp_path, "check", check=False)
    assert r.returncode == 1
    assert f"FAIL  {fail}" in r.stdout, r.stdout
    assert "::error::lease security: FAILED:" in r.stdout
    assert live(db) == before                                              # the check reports, never repairs
    if "{extra}" in tamper:
        sql(db, f"drop owned by {extra}; drop role {extra}")
