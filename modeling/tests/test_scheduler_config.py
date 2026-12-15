"""TEST scheduler branch setting (supabase/test-only/scheduler_ref, scripts/scheduler-config.sh) in a scratch Postgres.

Each test gets a fresh database built from the real scheduler migrations (20261104, 20261106, 20261113) on top of
stand-ins for pg_net / Vault / pg_cron (fake_supabase.sql). net.http_post only records the request, so the tests read
exactly which branch a dispatch would have asked GitHub to run. Nothing here touches a real project.

Needs MODELROOM_TEST_PG: libpq key=value settings for a scratch server where databases may be created and dropped,
e.g. "host=/var/tmp/pg port=55432 user=postgres" (skipped otherwise).
"""
import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
D = ROOT / "supabase" / "test-only" / "scheduler_ref"
SCRIPT = ROOT / "scripts" / "scheduler-config.sh"
MIGRATIONS = ["20261104000100_refresh_scheduler", "20261106000100_scheduler_health_split", "20261113000100_scheduler_wake"]
ORIG, NEW = "bc43bf62833713201a77a683fb09ab0e", "7ee37d95aec3b758eda1cdd139dce7c5"
BASE = os.environ.get("MODELROOM_TEST_PG", "")
pytestmark = pytest.mark.skipif(not BASE or shutil.which("psql") is None, reason="needs MODELROOM_TEST_PG and psql")


def body(sql: str) -> str:
    return sql.split("as $$", 1)[1].split("$$;", 1)[0]


# ---------------------------------------------------------------- file checks (no database needed beyond the marker)
def test_original_copy_is_the_migration_byte_for_byte():
    mig = (ROOT / "supabase/migrations/20261113000100_scheduler_wake.sql").read_text()
    a = mig.index("create or replace function scheduler.dispatch_refresh()")
    end = "revoke all on function scheduler.dispatch_refresh() from public, anon, authenticated;\n"
    block = mig[a:mig.index(end) + len(end)]
    assert (D / "original_dispatch_refresh.sql").read_text().split("-- ---- original ----\n", 1)[1] == block
    assert hashlib.md5(body(block).encode()).hexdigest() == ORIG


def test_installed_body_differs_from_the_original_in_one_expression_only():
    inst = (D / "install.sql").read_text()
    new_fn = inst[inst.index("create or replace function scheduler.dispatch_refresh()"):]
    b = body(new_fn)
    assert hashlib.md5(b.encode()).hexdigest() == NEW
    assert b.replace("scheduler.dispatch_ref()", "'main'") == body((D / "original_dispatch_refresh.sql").read_text())
    for f in ("install.sql", "set_ref.sql", "uninstall.sql"):
        t = (D / f).read_text()
        assert ORIG in t or f == "set_ref.sql"
        assert NEW in t
    s = SCRIPT.read_text()
    assert ORIG in s and NEW in s


# ---------------------------------------------------------------- scratch database
@pytest.fixture
def db():
    name = "sched_" + uuid.uuid4().hex[:10]
    subprocess.run(["psql", f"{BASE} dbname=postgres", "-qc", f"create database {name}"], check=True, capture_output=True)
    url = f"{BASE} dbname={name}"
    run = lambda sql: subprocess.run(["psql", url, "-v", "ON_ERROR_STOP=1", "-q"], input=sql, text=True, check=True, capture_output=True)  # noqa: E731
    run((D / "tests" / "fake_supabase.sql").read_text())
    for m in MIGRATIONS:
        run("\n".join(l for l in (ROOT / f"supabase/migrations/{m}.sql").read_text().splitlines() if not l.startswith("create extension")))
    run("insert into private.app_settings values ('refresh_scheduler', 'on'), ('test_account_controls', 'on');"
        " insert into vault.secrets (name, secret) values ('model_room_github_dispatch', 'x');")
    yield url
    subprocess.run(["psql", f"{BASE} dbname=postgres", "-qc", f"drop database {name} with (force)"], capture_output=True)


def sql(url, q):
    return subprocess.run(["psql", url, "-qtAX", "-v", "ON_ERROR_STOP=1", "-c", q], text=True, check=True, capture_output=True).stdout.strip()


def cfg(url, tmp_path, *args, check=True):
    env = {**os.environ, "MODELROOM_ODDS_DB_URL": url, "SCHEDCFG_BACKUP_DIR": str(tmp_path / "backup")}
    env.pop("GITHUB_ACTIONS", None)
    r = subprocess.run(["bash", str(SCRIPT), *args], env=env, text=True, capture_output=True)
    assert (r.returncode == 0) == check, r.stdout + r.stderr
    return r


def live(url):
    return {"md5": sql(url, "select md5(prosrc) from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure"),
            "def": sql(url, "select pg_get_functiondef('scheduler.dispatch_refresh()'::regprocedure)"),
            "acl": sql(url, "select coalesce(proacl::text, '') from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure"),
            "ref_fn": sql(url, "select to_regprocedure('scheduler.dispatch_ref()') is not null"),
            "row": sql(url, "select coalesce((select value from private.app_settings where key = 'refresh_ref'), '<none>')")}


def dispatched_ref(url):
    """Call the real dispatch function (wake time due, no recent dispatch) and return the branch it asked for."""
    sql(url, "update scheduler.plan set next_check_at = now() - interval '1 minute', updated_at = now(); delete from scheduler.dispatch_log;")
    sql(url, "select scheduler.dispatch_refresh()")
    return sql(url, "select body->>'ref' from net.sent order by id desc limit 1")


def test_install_changes_nothing_until_the_setting_is_written(db, tmp_path):
    before = live(db)
    assert before["md5"] == ORIG and dispatched_ref(db) == "main"
    r = cfg(db, tmp_path, "install")
    assert "before: dispatch_refresh: original" in r.stdout and "after:  dispatch_refresh: installed" in r.stdout
    after = live(db)
    assert after["md5"] == NEW and after["ref_fn"] == "t" and after["row"] == "<none>" and after["acl"] == before["acl"]
    assert sql(db, "select prosecdef::text || ' ' || proconfig::text from pg_proc where oid = 'scheduler.dispatch_refresh()'::regprocedure") == 'true {"search_path=\\"\\""}'
    assert sql(db, "select has_function_privilege('anon', 'scheduler.dispatch_ref()', 'execute')") == "f"
    assert dispatched_ref(db) == "main"                                         # still main: no row yet
    assert sql(db, "select enabled from scheduler.health") == "on"              # health view untouched
    cfg(db, tmp_path, "install")                                                # idempotent
    assert live(db)["md5"] == NEW


def test_switching_and_switching_back(db, tmp_path):
    cfg(db, tmp_path, "install")
    r = cfg(db, tmp_path, "ref", "test/pipeline")
    assert "dispatches ask for: test/pipeline" in r.stdout
    assert dispatched_ref(db) == "test/pipeline"
    cfg(db, tmp_path, "ref", "main")
    assert dispatched_ref(db) == "main" and live(db)["row"] == "main"
    # Anything else is refused by the script and by the SQL itself, and a bad value in the row falls back to main.
    cfg(db, tmp_path, "ref", "feature/x", check=False)
    bad = subprocess.run(["psql", db, "--single-transaction", "-v", "ON_ERROR_STOP=1", "-v", "ref=other", "-qf", "set_ref.sql"],
                         cwd=D, text=True, capture_output=True)
    assert bad.returncode != 0 and "ref must be main or test/pipeline" in bad.stderr and live(db)["row"] == "main"
    sql(db, "update private.app_settings set value = 'x; drop table y' where key = 'refresh_ref'")
    assert dispatched_ref(db) == "main"


def test_set_ref_is_refused_before_install(db, tmp_path):
    r = cfg(db, tmp_path, "ref", "test/pipeline", check=False)
    assert "install.sql is not in place" in r.stderr
    assert live(db)["row"] == "<none>" and dispatched_ref(db) == "main"


def test_uninstall_restores_the_exact_original(db, tmp_path):
    original = live(db)
    cfg(db, tmp_path, "install")
    cfg(db, tmp_path, "ref", "test/pipeline")
    r = cfg(db, tmp_path, "uninstall")
    assert "after:  dispatch_refresh: original" in r.stdout
    restored = live(db)
    assert restored == original                                                 # body, full definition, privileges, no row
    assert dispatched_ref(db) == "main"


def test_restore_from_the_saved_backup(db, tmp_path):
    original = live(db)
    cfg(db, tmp_path, "install")                                               # saves the pre-install state
    bk = sorted((tmp_path / "backup").glob("*-install"))[0]
    assert json.loads((bk / "state.json").read_text())["dispatch_refresh_md5"] == ORIG
    assert subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=bk, capture_output=True).returncode == 0
    subprocess.run(["psql", db, "--single-transaction", "-v", "ON_ERROR_STOP=1", "-qf", str(bk / "scheduler_functions.sql")],
                   check=True, capture_output=True)
    assert live(db)["md5"] == ORIG and live(db)["def"] == original["def"]


@pytest.mark.parametrize("step", ["install.sql", "uninstall.sql"])
def test_a_failure_halfway_changes_nothing(db, tmp_path, step):
    if step == "uninstall.sql":
        cfg(db, tmp_path, "install")
        cfg(db, tmp_path, "ref", "test/pipeline")
    before = live(db)
    # The real file, then an error after all of its statements have run: the whole transaction must roll back.
    r = subprocess.run(["psql", db, "--single-transaction", "-v", "ON_ERROR_STOP=1", "-q", "-f", step, "-c", "select 1/0"],
                       cwd=D, text=True, capture_output=True)
    assert r.returncode != 0 and "division by zero" in r.stderr
    assert live(db) == before


def test_a_dropped_connection_halfway_changes_nothing(db, tmp_path):
    before = live(db)
    tag = "schedcfg_" + uuid.uuid4().hex[:8]
    p = subprocess.Popen(["psql", db, "--single-transaction", "-v", "ON_ERROR_STOP=1", "-q", "-c", f"set application_name = {tag}",
                          "-f", "install.sql", "-c", "select pg_sleep(30)"], cwd=D, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for _ in range(50):                                                         # wait until install.sql has run inside the transaction
        if sql(db, f"select count(*) from pg_stat_activity where application_name = '{tag}' and query like '%pg_sleep%'") == "1":
            break
        time.sleep(0.2)
    assert sql(db, f"select pg_terminate_backend(pid) from pg_stat_activity where application_name = '{tag}'") == "t"
    p.wait(timeout=20)
    assert p.returncode != 0
    assert live(db) == before


def test_an_unknown_live_version_is_refused(db, tmp_path):
    sql(db, "create or replace function scheduler.dispatch_refresh() returns void language plpgsql security definer set search_path = '' as $$ begin null; end $$")
    before = live(db)
    for args in (["install"], ["uninstall"]):
        r = cfg(db, tmp_path, *args, check=False)
        assert "not a version this script knows" in r.stderr
        assert live(db) == before


def test_the_duplicate_dispatch_guard_is_unchanged(db, tmp_path):
    cfg(db, tmp_path, "install")
    cfg(db, tmp_path, "ref", "test/pipeline")
    sql(db, "update scheduler.plan set next_check_at = now() - interval '1 minute', updated_at = now(); delete from scheduler.dispatch_log; delete from net.sent;")
    sql(db, "select scheduler.dispatch_refresh()")
    sql(db, "update scheduler.plan set next_check_at = now() - interval '1 minute'")   # due again at once
    sql(db, "select scheduler.dispatch_refresh()")                                  # within 4 minutes: no second dispatch
    assert sql(db, "select count(*) from net.sent") == "1"
    assert sql(db, "select reason from scheduler.plan") == "dispatched; waiting for the run to report"


# ---------------------------------------------------------------- TEST-database guard and owner reporting (2026-12-12)
@pytest.mark.parametrize("setting", [None, "off", "ON", " on", "true", ""])
def test_install_is_refused_outside_the_test_database(db, tmp_path, setting):
    sql(db, "delete from private.app_settings where key = 'test_account_controls'")
    if setting is not None:
        sql(db, f"insert into private.app_settings values ('test_account_controls', '{setting}')")
    before = live(db)
    r = cfg(db, tmp_path, "install", check=False)
    assert "this is not the Model Room TEST database, refusing" in r.stderr
    assert ("<missing>" if setting is None else f"test_account_controls is {setting},") in r.stderr
    assert live(db) == before and dispatched_ref(db) == "main"                    # nothing changed
    assert "NOT the TEST database: install and switching are refused" in cfg(db, tmp_path, "check").stdout


def test_switching_is_refused_outside_the_test_database(db, tmp_path):
    cfg(db, tmp_path, "install")
    sql(db, "update private.app_settings set value = 'off' where key = 'test_account_controls'")
    before = live(db)
    r = cfg(db, tmp_path, "ref", "test/pipeline", check=False)
    assert "not the Model Room TEST database" in r.stderr and live(db) == before and dispatched_ref(db) == "main"


def test_a_missing_settings_table_is_refused(db, tmp_path):
    before = live(db)
    sql(db, "alter table private.app_settings rename to app_settings_moved")
    r = subprocess.run(["psql", db, "--single-transaction", "-v", "ON_ERROR_STOP=1", "-qf", "install.sql"], cwd=D, text=True, capture_output=True)
    assert r.returncode != 0 and "private.app_settings does not exist" in r.stderr
    sql(db, "alter table private.app_settings_moved rename to app_settings")
    assert live(db) == before


def test_uninstall_still_works_if_the_test_flag_is_off(db, tmp_path):
    """Rollback must never be blocked: uninstall does not require the TEST flag (it only restores the original)."""
    original = live(db)
    cfg(db, tmp_path, "install")
    sql(db, "update private.app_settings set value = 'off' where key = 'test_account_controls'")
    cfg(db, tmp_path, "uninstall")
    assert live(db) == original


def test_check_reports_user_owner_and_permissions(db, tmp_path):
    out = cfg(db, tmp_path, "check").stdout
    assert "test_account_controls=on (TEST database)" in out
    assert "current_user=postgres session_user=postgres" in out
    assert "dispatch_refresh owner=postgres | can replace it: True | can create in scheduler: True" in out


def test_a_user_without_ownership_is_reported_and_install_fails_safely(db, tmp_path):
    role = "sched_reader_" + uuid.uuid4().hex[:6]
    sql(db, f"create role {role} login; grant usage on schema private, scheduler to {role}; grant select on private.app_settings to {role}")
    try:
        as_reader = f"{db} user={role}"
        out = cfg(as_reader, tmp_path, "check").stdout
        assert f"current_user={role} session_user={role}" in out
        assert "dispatch_refresh owner=postgres | can replace it: False | can create in scheduler: False" in out
        before = live(db)
        r = cfg(as_reader, tmp_path, "install", check=False)
        assert "permission denied" in r.stderr or "must be owner" in r.stderr
        assert live(db) == before and dispatched_ref(db) == "main"
    finally:
        sql(db, f"drop owned by {role}; drop role {role}")


# ---------------------------------------------------------------- backup-only mode (2026-12-14)
def catalog(url):
    """Everything backup mode must leave untouched: scheduler functions (full definitions and ACLs), schema ACL,
    settings rows, and the table list."""
    return sql(url, """select json_build_object(
      'fns', (select json_agg(pg_get_functiondef(p.oid) || coalesce(p.proacl::text, '') order by p.proname)
              from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'scheduler'),
      'schema_acl', (select nspacl::text from pg_namespace where nspname = 'scheduler'),
      'settings', (select json_agg(json_build_array(key, value) order by key) from private.app_settings),
      'tables', (select json_agg(c.oid::regclass::text order by 1) from pg_class c join pg_namespace n on n.oid = c.relnamespace
                 where n.nspname in ('scheduler', 'private') and c.relkind in ('r', 'v')))""")


def test_backup_mode_saves_and_changes_nothing(db, tmp_path):
    before = catalog(db)
    r = cfg(db, tmp_path, "backup")
    assert "backup only: nothing installed, uninstalled or switched" in r.stdout and "after:" not in r.stdout
    assert catalog(db) == before
    bk = sorted((tmp_path / "backup").glob("*-backup"))[0]
    assert sorted(p.name for p in bk.iterdir()) == ["SHA256SUMS", "privileges.txt", "scheduler_functions.sql", "state.json"]
    assert "schema scheduler " in (bk / "privileges.txt").read_text()
    assert json.loads((bk / "state.json").read_text())["dispatch_refresh_md5"] == ORIG


def test_backup_mode_is_refused_outside_the_test_database(db, tmp_path):
    sql(db, "update private.app_settings set value = 'off' where key = 'test_account_controls'")
    before = catalog(db)
    r = cfg(db, tmp_path, "backup", check=False)
    assert r.returncode == 3 and "backup refused" in r.stdout
    assert not (tmp_path / "backup").exists() and catalog(db) == before


def test_reads_run_in_read_only_transactions(db):
    s = SCRIPT.read_text()
    assert 'q() { PGCONNECT_TIMEOUT=10 PGOPTIONS="-c default_transaction_read_only=on" psql' in s
    # The same connection option makes the database itself refuse a write.
    r = subprocess.run(["psql", db, "-v", "ON_ERROR_STOP=1", "-qc", "insert into private.app_settings values ('x', 'y')"],
                       env={**os.environ, "PGOPTIONS": "-c default_transaction_read_only=on"}, text=True, capture_output=True)
    assert r.returncode != 0 and "read-only transaction" in r.stderr
    assert sql(db, "select count(*) from private.app_settings where key = 'x'") == "0"


def test_verify_backup_passes_on_an_intact_copy_anywhere(db, tmp_path):
    cfg(db, tmp_path, "backup")
    bk = sorted((tmp_path / "backup").glob("*-backup"))[0]
    copy = tmp_path / "downloaded" / bk.name
    shutil.copytree(bk, copy)                                                      # like the artifact download
    r = cfg(db, tmp_path, "verify-backup", str(copy))
    assert "checksums: OK (3 files)" in r.stdout
    assert f"fingerprint: backup {ORIG} | recorded at backup time {ORIG} | live now {ORIG} | 20261113 original {ORIG}" in r.stdout
    assert "fingerprint: OK" in r.stdout


def test_verify_backup_fails_on_a_changed_file(db, tmp_path):
    cfg(db, tmp_path, "backup")
    bk = sorted((tmp_path / "backup").glob("*-backup"))[0]
    with open(bk / "privileges.txt", "a") as f:
        f.write("tampered\n")
    r = cfg(db, tmp_path, "verify-backup", str(bk), check=False)
    assert r.returncode != 0 and "checksums: FAILED" in r.stdout and "fingerprint" not in r.stdout


def test_verify_backup_fails_when_the_body_does_not_match(db, tmp_path):
    cfg(db, tmp_path, "backup")
    bk = sorted((tmp_path / "backup").glob("*-backup"))[0]
    fn = bk / "scheduler_functions.sql"
    fn.write_text(fn.read_text().replace("'main'", "'other'", 1))                   # a backup of a different body
    subprocess.run("sha256sum scheduler_functions.sql privileges.txt state.json > SHA256SUMS", shell=True, cwd=bk, check=True)
    r = cfg(db, tmp_path, "verify-backup", str(bk), check=False)
    assert r.returncode != 0 and "checksums: OK" in r.stdout and "fingerprint: MISMATCH" in r.stdout


def test_verify_backup_fails_once_the_live_function_has_changed(db, tmp_path):
    cfg(db, tmp_path, "backup")
    bk = sorted((tmp_path / "backup").glob("*-backup"))[0]
    cfg(db, tmp_path, "install")                                                    # live is no longer the original
    r = cfg(db, tmp_path, "verify-backup", str(bk), check=False)
    assert r.returncode != 0 and f"live now {NEW}" in r.stdout and "fingerprint: MISMATCH" in r.stdout


def test_verify_backup_refuses_outside_the_test_database(db, tmp_path):
    cfg(db, tmp_path, "backup")
    bk = sorted((tmp_path / "backup").glob("*-backup"))[0]
    sql(db, "update private.app_settings set value = 'off' where key = 'test_account_controls'")
    r = cfg(db, tmp_path, "verify-backup", str(bk), check=False)
    assert r.returncode == 3 and "refused" in r.stdout
