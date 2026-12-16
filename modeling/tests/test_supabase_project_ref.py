"""Project-ref check (scripts/supabase_project_ref.py) and its use in scripts/scheduler-config.sh, 2026-12-16.

The check prints only the Supabase project ref taken from the database address and, with --expect (the workflow's
SCHEDCFG_EXPECT_REF), refuses any other project before scheduler-config.sh runs a single query. The addresses below
are made up; none of them is the real connection string.
"""
import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "supabase_project_ref.py"
CFG = ROOT / "scripts" / "scheduler-config.sh"
WF = ROOT / ".github" / "workflows" / "preview.yml"
TEST_REF = "vrkulxnmjhunvftdcexa"
OTHER = "abcdefghijklmnopqrst"
SECRET = "Sup3r[se@cret]:/#?pw"            # a password with every awkward character

spec = importlib.util.spec_from_file_location("supabase_project_ref", HELPER)
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)


@pytest.mark.parametrize("url", [
    f"postgresql://postgres:{SECRET}@db.{TEST_REF}.supabase.co:5432/postgres",
    f"postgres://postgres:{SECRET}@db.{TEST_REF}.supabase.co/postgres?sslmode=require",
    f"postgresql://postgres.{TEST_REF}:{SECRET}@aws-0-us-east-2.pooler.supabase.com:5432/postgres",
    f"postgresql://postgres.{TEST_REF}:{SECRET}@aws-1-eu-west-1.pooler.supabase.com:6543/postgres",
    f"postgresql://postgres.{TEST_REF}:{SECRET}@db.{TEST_REF}.supabase.co:5432/postgres",   # host and user agree
    f"postgresql://postgres:{SECRET}@DB.{TEST_REF.upper()}.SUPABASE.CO:5432/postgres",       # hostnames ignore case
    f"  postgresql://postgres:{SECRET}@db.{TEST_REF}.supabase.co.:5432/postgres \n",         # spaces, trailing dot
    f"host=db.{TEST_REF}.supabase.co port=5432 user=postgres password='{SECRET}' dbname=postgres",
    f"host=aws-0-us-east-2.pooler.supabase.com user=postgres.{TEST_REF} password=x dbname=postgres",
])
def test_the_ref_is_taken_from_a_supabase_address(url):
    assert P.project_ref(url) == (TEST_REF, None)


@pytest.mark.parametrize("url, reason", [
    ("", "no database address"),
    ("   \n", "no database address"),
    (None, "no database address"),
    ("not a url at all", "not a database address this check understands"),
    ("https://example.com", "not a database address this check understands"),
    (f"postgresql://postgres:{SECRET}@localhost:5432/postgres", "not a Supabase database address"),
    (f"postgresql://postgres.{TEST_REF}:{SECRET}@localhost:5432/postgres", "not a Supabase database address"),
    ("host=/var/tmp/pg port=55432 user=postgres", "not a Supabase database address"),
    (f"postgresql://postgres:pw@db.{TEST_REF}.supabase.co.attacker.net:5432/postgres", "not a Supabase database address"),
    (f"postgresql://postgres:pw@evil-db.{TEST_REF}.supabase.co:5432/postgres", "not a Supabase database address"),
    (f"postgresql://postgres:pw@db.{TEST_REF}.supabase.com:5432/postgres", "not a Supabase database address"),
    (f"postgresql://postgres.{TEST_REF}:pw@pooler.supabase.com.attacker.net:5432/postgres", "not a Supabase database address"),
    ("postgresql://postgres:pw@aws-0-us-east-2.pooler.supabase.com:5432/postgres", "not a Supabase database address"),
    ("postgresql://postgres:pw@db.short.supabase.co:5432/postgres", "not a valid Supabase project ref"),
    (f"postgresql://postgres:pw@db.{TEST_REF}x.supabase.co:5432/postgres", "not a valid Supabase project ref"),
    ("postgresql://postgres.ab_cdefghijklmnopqrs:pw@aws-0-us-east-2.pooler.supabase.com:5432/postgres", "not a valid Supabase project ref"),
    (f"postgresql://postgres.{OTHER}:pw@db.{TEST_REF}.supabase.co:5432/postgres", "the host and the user name name different projects"),
    ("host='unterminated user=postgres", "not a database address this check understands"),
])
def test_anything_else_is_unknown(url, reason):
    assert P.project_ref(url) == (None, reason)


def run(args=(), url=None, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k != "PROJECT_DB_URL"}
    if url is not None:
        env["PROJECT_DB_URL"] = url
    env.update(env_extra or {})
    return subprocess.run(["python3", str(HELPER), *args], env=env, text=True, capture_output=True)


def test_the_output_is_the_ref_and_nothing_else():
    url = f"postgresql://postgres.{TEST_REF}:{SECRET}@aws-0-us-east-2.pooler.supabase.com:5432/postgres"
    r = run(url=url)
    assert r.returncode == 0 and r.stdout == f"project ref: {TEST_REF}\n" and r.stderr == ""
    for part in (SECRET, "Sup3r", "pooler", "aws-0", "postgres.", "5432"):
        assert part not in r.stdout


@pytest.mark.parametrize("url", [None, "", "garbage", f"postgresql://u:{SECRET}@db.example.org:5432/p",
                                 f"postgresql://postgres:{SECRET}@db.{TEST_REF}.supabase.co.attacker.net/p"])
def test_unknown_output_never_echoes_the_address(url):
    r = run(url=url)
    assert r.returncode == 0 and r.stdout.startswith("project ref: unknown (")
    for part in (SECRET, "Sup3r", "example.org", "attacker", "garbage", "u:"):
        assert part not in r.stdout + r.stderr


def test_expect_passes_only_for_exactly_that_project():
    good = f"postgresql://postgres:{SECRET}@db.{TEST_REF}.supabase.co:5432/postgres"
    r = run(["--expect", TEST_REF], url=good)
    assert r.returncode == 0 and r.stdout == f"project ref: {TEST_REF}\nproject ref: OK (expected {TEST_REF})\n"
    other = f"postgresql://postgres.{OTHER}:{SECRET}@aws-0-us-east-2.pooler.supabase.com:5432/postgres"
    r = run(["--expect", TEST_REF], url=other)
    assert r.returncode == 1 and f"project ref: {OTHER}" in r.stdout
    assert f"::error::project ref: not the expected project {TEST_REF}; refusing" in r.stdout
    for bad in (None, "", "host=/var/tmp/pg user=postgres"):
        r = run(["--expect", TEST_REF], url=bad)
        assert r.returncode == 1 and "project ref: unknown (" in r.stdout and "refusing" in r.stdout
    assert SECRET not in r.stdout


@pytest.mark.parametrize("args", [["--expect"], ["--expect", "VRK"], ["--expect", TEST_REF, "x"], ["--bogus"]])
def test_bad_arguments_are_refused(args):
    assert run(args, url="").returncode == 2


# ---------------------------------------------------------------- scripts/scheduler-config.sh
def cfg(url, *args, expect=None, tmp_path=None):
    env = {k: v for k, v in os.environ.items() if k not in ("SCHEDCFG_EXPECT_REF", "SUPABASE_DB_URL", "GITHUB_ACTIONS")}
    env["MODELROOM_ODDS_DB_URL"] = url
    if tmp_path:
        env["SCHEDCFG_BACKUP_DIR"] = str(tmp_path / "backup")
    if expect is not None:
        env["SCHEDCFG_EXPECT_REF"] = expect
    return subprocess.run(["bash", str(CFG), *args], env=env, text=True, capture_output=True, timeout=60)


@pytest.mark.parametrize("mode", [["check"], ["install"], ["lease", "on"], ["lease-uninstall"], ["backup"]])
def test_every_mode_refuses_another_project_before_any_query(mode, tmp_path):
    # A pooler address of a different project: refused by the ref check, so psql is never even started (no
    # connection timeout, no "before:" state line) and nothing can be read or written.
    url = f"postgresql://postgres.{OTHER}:{SECRET}@aws-0-us-east-2.pooler.supabase.com:5432/postgres"
    r = cfg(url, *mode, expect=TEST_REF, tmp_path=tmp_path)
    assert r.returncode == 1
    assert r.stdout.startswith(f"project ref: {OTHER}\n::error::project ref: not the expected project {TEST_REF}; refusing")
    assert "before:" not in r.stdout and SECRET not in r.stdout + r.stderr
    assert not (tmp_path / "backup").exists()


def test_an_unrecognisable_address_is_refused_when_a_project_is_expected(tmp_path):
    r = cfg("host=/nowhere port=1 user=postgres", "check", expect=TEST_REF, tmp_path=tmp_path)
    assert r.returncode == 1 and "project ref: unknown (not a Supabase database address)" in r.stdout
    assert "before:" not in r.stdout


BASE = os.environ.get("MODELROOM_TEST_PG", "")


@pytest.mark.skipif(not BASE or shutil.which("psql") is None, reason="needs MODELROOM_TEST_PG and psql")
def test_without_an_expectation_the_ref_is_only_reported(tmp_path):
    # The scratch server is not a Supabase address: reported as unknown, and the check carries on to its first
    # read-only query (this bare database has no scheduler schema, so that query is what fails).
    r = cfg(f"{BASE} dbname=postgres", "check", tmp_path=tmp_path)
    assert r.stdout.startswith("project ref: unknown (not a Supabase database address)\n")
    assert "refusing" not in r.stdout
    assert 'relation "private.app_settings" does not exist' in r.stderr


def test_the_workflow_expects_the_test_project_in_every_scheduler_step():
    yaml = pytest.importorskip("yaml")
    job = yaml.safe_load(WF.read_text())["jobs"]["scheduler-config"]
    runs_script = [s for s in job["steps"] if "scheduler-config.sh" in s.get("run", "")]
    assert [s["name"] for s in runs_script] == ["Scheduler setting (${{ github.event.inputs.mode }})",
                                                "Verify the saved backup (scheduler-backup only)"]
    for s in runs_script:
        assert s["env"]["SCHEDCFG_EXPECT_REF"] == TEST_REF
    assert "scripts" in job["steps"][0]["with"]["sparse-checkout"]          # the helper is checked out


# ---------------------------------------------------------------- the job-level guard (before any connection)
GUARD = "Check this is the TEST Supabase project (prints the ref only)"
CONNECT = "Connect to the TEST project (nothing printed)"


def job_steps():
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(WF.read_text())["jobs"]["scheduler-config"]["steps"]


def test_the_guard_is_the_first_step_after_checkout():
    steps = job_steps()
    names = [s.get("name", s.get("uses")) for s in steps]
    assert names[0] == "actions/checkout@v4" and names[1] == GUARD and names[2] == CONNECT
    g = steps[1]
    assert g["run"] == 'python3 scripts/supabase_project_ref.py --expect "$SCHEDCFG_EXPECT_REF"'
    assert g["env"] == {"PROJECT_DB_URL": "${{ secrets.SUPABASE_DB_URL }}", "SCHEDCFG_EXPECT_REF": TEST_REF}
    assert "if" not in g and "continue-on-error" not in g                  # a failure stops the job
    # Every later step that can reach the database runs only after earlier steps succeeded.
    for s in steps[2:]:
        if "psql" in s.get("run", "") or ".sh" in s.get("run", "") or "secrets." in str(s.get("env", {})):
            assert "always()" not in s.get("if", "") and "failure()" not in s.get("if", ""), s.get("name")
            assert not s.get("continue-on-error"), s.get("name")
    # Checkout (the only step before the guard) never sees the database secret.
    assert "secrets" not in str(steps[0])


def run_job(tmp_path, secret, mode="scheduler-check"):
    """Run the scheduler-config job's `run:` steps in order, as GitHub does (stop after a failure; only
    `if: always()` steps still run), with a recording `psql` first on PATH. Returns (log, psql calls)."""
    import re as _re
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    calls = tmp_path / "psql-calls"
    (bin_ / "psql").write_text(f'#!/bin/sh\necho call >> "{calls}"\nexit 0\n')
    (bin_ / "psql").chmod(0o755)
    gh_env = tmp_path / "github_env"
    gh_env.write_text("")
    values = {"secrets.SUPABASE_DB_URL": secret, "github.event.inputs.mode": mode, "github.run_id": "1"}
    sub = lambda t: _re.sub(r"\$\{\{\s*([^}]+?)\s*\}\}", lambda m: values.get(m.group(1), ""), t)
    log, failed = [], False
    for s in job_steps():
        if "run" not in s:
            continue
        cond = s.get("if", "success()")
        if failed and "always()" not in cond:
            log.append(("skipped", s["name"], ""))
            continue
        if not failed and "scheduler-backup" in cond and mode != "scheduler-backup":
            continue
        env = {k: v for k, v in os.environ.items() if k not in ("SUPABASE_DB_URL", "MODELROOM_ODDS_DB_URL", "PROJECT_DB_URL",
                                                               "SCHEDCFG_EXPECT_REF", "GITHUB_ACTIONS")}
        env.update({"PATH": f"{bin_}:{env['PATH']}", "GITHUB_ENV": str(gh_env), "RUNNER_TEMP": str(tmp_path)})
        for line in gh_env.read_text().splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                env[k] = v
        env.update({k: sub(str(v)) for k, v in (s.get("env") or {}).items()})
        r = subprocess.run(["bash", "-e", "-c", sub(s["run"])], cwd=ROOT, env=env, text=True, capture_output=True, timeout=120)
        log.append(("ok" if r.returncode == 0 else "failed", s["name"], r.stdout + r.stderr))
        failed = failed or r.returncode != 0
    n = len(calls.read_text().splitlines()) if calls.exists() else 0
    return log, n


@pytest.mark.parametrize("secret", [
    f"postgresql://postgres:{SECRET}@db.{OTHER}.supabase.co:5432/postgres",                       # another project
    f"postgresql://postgres.{OTHER}:{SECRET}@aws-0-us-east-2.pooler.supabase.com:5432/postgres",   # another, via pooler
    f"postgresql://postgres:{SECRET}@db.{TEST_REF}.supabase.co.attacker.net:5432/postgres",       # lookalike host
    f"postgresql://postgres:{SECRET}@localhost:5432/postgres",                                     # not Supabase
    "",                                                                                            # secret missing
])
@pytest.mark.parametrize("mode", ["scheduler-check", "scheduler-lease", "scheduler-uninstall"])
def test_a_wrong_or_unknown_project_stops_the_job_before_any_database_query(tmp_path, secret, mode):
    log, psql_calls = run_job(tmp_path, secret, mode)
    assert log[0][:2] == ("failed", GUARD), log
    assert "refusing" in log[0][2]
    assert psql_calls == 0                                                 # not one connection attempt
    assert ("skipped", CONNECT, "") in log
    assert all(status == "skipped" for status, _, _ in log[1:]), log       # nothing else ran
    out = "".join(o for _, _, o in log)
    assert SECRET not in out and "attacker" not in out and "localhost" not in out


def test_the_test_project_passes_the_guard_and_only_then_connects(tmp_path):
    log, psql_calls = run_job(tmp_path, f"postgresql://postgres:{SECRET}@db.{TEST_REF}.supabase.co:5432/postgres")
    assert log[0] == ("ok", GUARD, f"project ref: {TEST_REF}\nproject ref: OK (expected {TEST_REF})\n")
    assert log[1][1] == CONNECT and log[1][0] == "ok"
    assert psql_calls > 0                                                  # connections start only after the guard
    assert SECRET not in "".join(o for _, _, o in log[:1])
