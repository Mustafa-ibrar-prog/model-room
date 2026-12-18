"""Three reliability fixes (TEST, 2026-12-18), with regressions from the real runs that showed each problem.

1. Duplicate slot bookkeeping: runs 50189011503 and 50192098065 both recorded afternoon:2026-12-17 as a success.
2. Retry delay: a slot that opened while a run was busy waited the run's end PLUS 10 minutes.
3. Gemini: runs 50149669164 and 50321378432 lost the decisions to the deploy job's 45-minute limit, silently.
No network, no database.
"""
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from modelroom import refresh_plan as R

ROOT = Path(__file__).resolve().parents[2]
WF = ROOT / ".github" / "workflows" / "preview.yml"


def _plan(tmp_path, monkeypatch, rows=(), nfl=(), nba=()):
    monkeypatch.setattr(R, "LOG", tmp_path / "refresh_log.jsonl")
    monkeypatch.setattr(R, "PUBLISHED", tmp_path)
    R.LOG.write_text("".join(json.dumps(r) + "\n" for r in rows))
    (tmp_path / "nba.json").write_text(json.dumps({"upcoming": [{"start_time": t, "status": "scheduled"} for t in nba]}))
    (tmp_path / "nfl.json").write_text(json.dumps({"upcoming": [{"start_time": t, "status": "scheduled"} for t in nfl]}))


def lines(slot):
    return [r for r in R.log_entries() if r["slot"] == slot]


# ======================================================================== Fix 1: duplicate slot bookkeeping
AFT = "afternoon:2026-12-17"
PRE = "pregame:nfl:2026-12-18T01:15:00+00:00"
KICK = "2026-12-18T01:15:00+00:00"
T = lambda hm: datetime.fromisoformat(f"2026-12-18T{hm}+00:00")


def _dec17_evening(tmp_path, monkeypatch):
    """The refresh log as it stood at 00:05 UTC on Dec 18: everything earlier done, the 4:00 PM slot still due."""
    _plan(tmp_path, monkeypatch, nfl=[KICK])
    now = T("00:05:01")
    done = [s["id"] for s in R.due(now) if s["id"] not in (AFT, PRE)]
    R.record(done, "success", "earlier runs", now - timedelta(hours=1))
    return now


def test_runs_50189011503_and_50192098065_record_the_afternoon_slot_once(tmp_path, monkeypatch):
    now = _dec17_evening(tmp_path, monkeypatch)
    plan_a = [s["id"] for s in R.due(now)]                              # run A plans at 00:07
    assert plan_a == [AFT]
    plan_b = [s["id"] for s in R.due(T("00:27:07"))]                   # run B plans at 00:27, before A records
    assert plan_b == [AFT, PRE]
    R.record(R.pending(plan_a), "success", "supabase run 50189011503", T("00:30:56"))    # A finishes the slot
    left_b = R.pending(plan_b)                                         # B's deploy starts at 00:39:33: the re-check
    assert left_b == [PRE]
    R.record(left_b, "success", "supabase run 50192098065", T("00:52:39"))              # the fix: only what survived
    assert [r["note"] for r in lines(AFT)] == ["supabase run 50189011503"]
    assert [r["note"] for r in lines(PRE)] == ["supabase run 50192098065"]


def test_even_the_old_full_list_cannot_record_a_second_success(tmp_path, monkeypatch):
    # The planner's own guard: a run that still passed every planned slot (the old workflow) adds no duplicate.
    _dec17_evening(tmp_path, monkeypatch)
    R.record([AFT], "success", "supabase run 50189011503", T("00:30:56"))
    wrote = R.record([AFT, PRE], "success", "supabase run 50192098065", T("00:52:39"))
    assert wrote == [PRE] and len(lines(AFT)) == 1 and len(lines(PRE)) == 1


def test_failures_are_always_logged_and_a_later_success_still_counts(tmp_path, monkeypatch):
    _plan(tmp_path, monkeypatch)
    assert R.record(["midday:2026-12-17"], "failed", "a", T("00:00:00")) == ["midday:2026-12-17"]
    assert R.record(["midday:2026-12-17"], "failed", "b", T("00:10:00")) == ["midday:2026-12-17"]   # every attempt kept
    assert R.record(["midday:2026-12-17", "midday:2026-12-17"], "success", "c", T("00:20:00")) == ["midday:2026-12-17"]
    assert [r["status"] for r in lines("midday:2026-12-17")] == ["failed", "failed", "success"]
    assert R.record(["", "midday:2026-12-17"], "success", "d") == []


def test_the_record_command_says_what_it_left_out(tmp_path, monkeypatch):
    log = tmp_path / "ledger" / "refresh_log.jsonl"
    log.parent.mkdir()
    log.write_text(json.dumps({"slot": AFT, "status": "success", "at": "2026-12-18T00:30:56+00:00", "note": "A"}) + "\n")
    env = {"PATH": "/usr/bin:/bin", "MODELROOM_LEDGER_DIR": str(log.parent), "PYTHONPATH": str(ROOT / "modeling")}
    r = subprocess.run([sys.executable, "modelroom/refresh_plan.py", "record", "--slots", f"{AFT},{PRE}", "--status", "success",
                        "--note", "B"], cwd=ROOT / "modeling", env=env, text=True, capture_output=True)
    assert r.returncode == 0, r.stderr
    assert f"already done, not recorded again: {AFT}" in r.stderr
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert [(x["slot"], x["note"]) for x in rows] == [(AFT, "A"), (PRE, "B")]


# ======================================================================== Fix 2: the retry delay
def test_a_slot_that_opens_during_a_long_run_is_asked_for_at_once(tmp_path, monkeypatch):
    # Run A's report at 00:39:27 on Dec 18: it covered the afternoon slot; the NFL pregame window opened at 00:15.
    _dec17_evening(tmp_path, monkeypatch)
    R.record([AFT], "success", "supabase run 50189011503", T("00:30:56"))
    now = T("00:39:27")
    at, why = R.next_check(now, {AFT})
    assert at == now and why == f"due now: {PRE}"                       # was 00:49:27 ("retry: ...")
    # Without the run's list (an old caller) the slot was never tried either: also at once.
    assert R.next_check(now)[0] == now


def test_a_slot_the_run_covered_still_waits_the_retry_delay(tmp_path, monkeypatch):
    # The run that just failed the pregame refresh: no tight loop, the 10-minute retry as before.
    _dec17_evening(tmp_path, monkeypatch)
    R.record([AFT], "success", "A", T("00:30:56"))
    R.record([PRE], "failed", "B: nfl data delayed", T("00:52:39"))
    now = T("00:52:45")
    at, why = R.next_check(now, {PRE})
    assert at == now + R.RETRY_AFTER and why == f"retry: {PRE}"


def test_a_recent_failure_by_another_run_also_waits(tmp_path, monkeypatch):
    _dec17_evening(tmp_path, monkeypatch)
    R.record([AFT], "success", "A", T("00:30:56"))
    R.record([PRE], "failed", "B", T("00:50:00"))
    assert R.next_check(T("00:55:00"), {AFT}) == (T("00:55:00") + R.RETRY_AFTER, f"retry: {PRE}")   # 5 min ago: wait
    assert R.next_check(T("01:01:00"), {AFT}) == (T("01:01:00"), f"due now: {PRE}")                   # 11 min ago: now


def test_never_earlier_than_now_and_repeated_reports_cannot_loop(tmp_path, monkeypatch):
    _dec17_evening(tmp_path, monkeypatch)
    now = T("00:39:27")
    for i in range(30):                                                 # every run that covered the slot and failed it
        t = now + timedelta(minutes=10 * i)
        R.record([AFT], "failed", f"run {i}", t)
        at, _ = R.next_check(t, {AFT})
        assert at >= t + R.RETRY_AFTER or at == t and AFT not in _      # only a different, untried slot is ever "now"
    for t in (T("00:00:00"), T("12:00:00"), T("23:59:59")):
        assert R.next_check(t, {AFT})[0] >= t


def test_the_scheduler_report_passes_the_run_s_slots():
    wf = WF.read_text()
    d = __import__("yaml").safe_load(wf)
    step = next(s for s in d["jobs"]["deploy"]["steps"] if s.get("name") == "Tell the scheduler when to wake next")
    assert step["if"] == "always()" and step["env"]["ATTEMPTED"] == "${{ needs.plan.outputs.slots }}"
    sh = (ROOT / "scripts" / "scheduler-next.sh").read_text()
    assert 'refresh_plan.py next --attempted "${ATTEMPTED:-}"' in sh
    # the plan job (nothing due) reports without a list: nothing is due there, so nothing changes
    plan_step = next(s for s in d["jobs"]["plan"]["steps"] if s.get("name") == "Tell the scheduler when to wake next")
    assert "ATTEMPTED" not in (plan_step.get("env") or {})


def test_the_next_command_takes_the_attempted_list(tmp_path):
    led = tmp_path / "ledger"
    led.mkdir()
    (led / "refresh_log.jsonl").write_text("")
    env = {"PATH": "/usr/bin:/bin", "MODELROOM_LEDGER_DIR": str(led), "PYTHONPATH": str(ROOT / "modeling")}
    r = subprocess.run([sys.executable, "modelroom/refresh_plan.py", "next", "--now", "2026-12-18T00:39:27+00:00",
                        "--attempted", AFT], cwd=ROOT / "modeling", env=env, text=True, capture_output=True)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["at"] >= "2026-12-18T00:39:27+00:00" and out["reason"]


# ======================================================================== Fix 1 in the workflow
def _deploy():
    return __import__("yaml").safe_load(WF.read_text())["jobs"]["deploy"]


def test_the_publish_step_records_only_the_rechecked_slots():
    steps = _deploy()["steps"]
    pub = next(s for s in steps if s.get("name") == "Publish projections to the preview branch")
    assert pub["env"]["PLANNED"] == "${{ needs.plan.outputs.slots }}"
    assert pub["env"]["PENDING"] == "${{ steps.plan.outputs.pending }}"
    assert "SLOTS" not in pub["env"]
    run = pub["run"]
    assert 'if [ -n "$PLANNED" ]; then ALL="$PENDING"; else ALL="manual:' in run
    assert '[ -n "$ALL" ] || ST=skipped' in run
    assert "$SLOTS" not in run
    # the re-check that sets steps.plan.outputs.pending is the `pending` command with GITHUB_OUTPUT
    dec = next(s for s in steps if s.get("id") == "plan")
    assert 'refresh_plan.py pending --slots "$SLOTS"' in dec["run"]


def test_the_pending_command_writes_the_step_output(tmp_path):
    led = tmp_path / "ledger"
    led.mkdir()
    (led / "refresh_log.jsonl").write_text(json.dumps({"slot": AFT, "status": "success", "at": "2026-12-18T00:30:56+00:00"}) + "\n")
    out = tmp_path / "gh_output"
    env = {"PATH": "/usr/bin:/bin", "MODELROOM_LEDGER_DIR": str(led), "PYTHONPATH": str(ROOT / "modeling"), "GITHUB_OUTPUT": str(out)}
    r = subprocess.run([sys.executable, "modelroom/refresh_plan.py", "pending", "--slots", f"{AFT},{PRE}"], cwd=ROOT / "modeling",
                       env=env, text=True, capture_output=True)
    assert r.returncode == 0 and json.loads(r.stdout) == {"pending": [PRE]}
    assert out.read_text() == f"pending={PRE}\n"


# ======================================================================== Fix 3: Gemini time budget
from modelroom.gemini import client, decide  # noqa: E402


def _ok(opps):
    return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps({"evaluations": [
        {"o": o["o"], "decision": "pass", "side": "over", "quality": "low", "reason": "x"} for o in opps]})}]}}],
        "usageMetadata": {"candidatesTokenCount": 3}}


def _cands(n_players, game="g1"):
    base = {"kind": "prop", "game_id": game, "line": 24.5, "start_time": "2026-12-19T00:00:00+00:00", "model": {"mean": 27.3},
            "sides": {"over": {"model_prob": 0.61, "price": -115, "market_prob_novig": 0.52, "edge": 0.09},
                      "under": {"model_prob": 0.39, "price": -105, "market_prob_novig": 0.48, "edge": -0.09}},
            "context": {}, "price_source": {}, "line_kind": "model_threshold"}
    return [{**base, "id": f"{game}|p{i}|{m}", "player_id": f"p{i}", "player": f"P{i}", "market": m}
            for i in range(n_players) for m in ("points", "rebounds", "assists", "threes")]


G = {"game_id": "g1", "start_time": "2026-12-19T00:00:00+00:00", "home": "AAA", "away": "BBB"}
NOW = datetime(2026, 12, 18, 16, tzinfo=timezone.utc)


def test_no_deadline_means_exactly_the_old_behaviour(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("MODELROOM_GEMINI_DEADLINE", raising=False)
    assert client.remaining() is None
    calls = []
    o = client.generate_json("s", "u", {"type": "object"}, post=lambda m, b: calls.append(m) or _ok([]))
    assert o.ok and len(calls) == 1


def test_no_request_starts_after_the_deadline(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("MODELROOM_GEMINI_DEADLINE", str(time.time() + client.MIN_REQUEST_S - 1))
    calls = []
    o = client.generate_json("s", "u", {"type": "object"}, post=lambda m, b: calls.append(m) or _ok([]))
    assert not o.ok and o.reason == "budget" and calls == []
    monkeypatch.setenv("MODELROOM_GEMINI_DEADLINE", "not a number")
    assert client.remaining() is None


def test_each_request_is_bounded_by_the_deadline_including_a_trickling_answer(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("MODELROOM_GEMINI_DEADLINE", str(time.time() + 40))

    class Trickle:                                                      # 1 byte every 0.5 s, forever
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1):
            time.sleep(0.5)
            return b" "
    seen = {}

    def fake_urlopen(req, timeout):
        seen["timeout"] = timeout
        return Trickle()
    monkeypatch.setattr(client.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(client, "models", lambda: ["m1"])
    t0 = time.time()
    with pytest.raises(TimeoutError):
        client._post("m1", {}, limit=2)
    assert time.time() - t0 < 4                                        # cut off near its 2-second limit
    assert seen["timeout"] == 2
    # through generate_json: the limit comes from the deadline (40 s left, minus 5), never more than TIMEOUT
    monkeypatch.setattr(client, "_read_by", lambda r, until: (_ for _ in ()).throw(TimeoutError("cut")))
    o = client.generate_json("s", "u", {"type": "object"})
    assert o.reason == "timeout" and 30 <= seen["timeout"] <= 35


def test_progress_lines_never_carry_the_key_the_prompt_or_the_answer(monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "SECRET-KEY-123")
    monkeypatch.setenv("MODELROOM_GEMINI_DEADLINE", str(time.time() + 600))
    answer = {"evaluations": [{"o": "x", "decision": "pass", "reason": "PRIVATE-ANSWER"}]}
    seq = iter([(429, {}), (200, {"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]})])
    o = client.generate_json("SYSTEM-PROMPT", "USER-PROMPT-TEXT", {"type": "object"}, post=lambda m, b: next(seq))
    err = capsys.readouterr().err
    assert o.ok
    assert re.search(r"gemini: request \S+: quota \(429\) in [\d.]+s \[\d+s left\]", err)
    assert re.search(r"gemini: request \S+: ok in [\d.]+s \(0 output tokens\) \[\d+s left\]", err)
    for secret in ("SECRET-KEY-123", "SYSTEM-PROMPT", "USER-PROMPT-TEXT", "PRIVATE-ANSWER"):
        assert secret not in err


def _remaining_after(n_ok, monkeypatch):
    """remaining(): plenty for the first n_ok requests, then 5 seconds (the deadline is near)."""
    state = {"n": 0}

    def post(model, body):
        state["n"] += 1
        return _ok(json.loads(body["contents"][0]["parts"][0]["text"])["OPPORTUNITIES"])
    monkeypatch.setattr(client, "remaining", lambda: 900 if state["n"] < n_ok else 5)
    orig = client.generate_json
    monkeypatch.setattr(client, "generate_json", lambda *a, **k: orig(*a, **{**k, "post": post}))
    return state


def test_a_game_the_deadline_cuts_short_is_not_ok_and_never_half_decided(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    state = _remaining_after(1, monkeypatch)
    r = decide.decide_game("nba", G, _cands(20), {}, [], [], NOW)      # 80 opportunities: two requests
    assert state["n"] == 1                                              # the second was never started
    assert r["status"] == "unavailable: budget"
    assert 0 < r["coverage"]["evaluated"] < 80                          # the first request's part only (kept privately), but...
    # ...a non-ok game produces no public lines (game_rows is only called for ok games in decide.run)


def test_the_same_game_with_time_to_spare_is_unchanged(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    state = _remaining_after(99, monkeypatch)
    r = decide.decide_game("nba", G, _cands(20), {}, [], [], NOW)
    assert state["n"] == 2 and r["status"] == "ok" and r["coverage"]["evaluated"] == 80


def _run_setup(tmp_path, monkeypatch, cands):
    from modelroom.archive.store import LocalStore
    monkeypatch.setenv("MODELROOM_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    store = LocalStore(tmp_path / "r2")
    for c in cands:
        c.update(league="nba", home="AAA", away="BBB", game="BBB @ AAA", team="AAA")
    g = {**G, "home_name": "A", "away_name": "B"}
    monkeypatch.setattr(decide, "build", lambda lg, now, reader: {"games": [g], "candidates": cands, "players": {},
                                                                  "research": {"items": [], "errors": [], "counts": {}}, "model_versions": {}}
                        if lg == "nba" else {"games": [], "candidates": [], "players": {}, "research": None, "model_versions": {}})
    return store


def test_a_budget_cut_game_is_not_published_and_is_decided_at_the_next_refresh(tmp_path, monkeypatch):
    from modelroom.common import ledger
    from modelroom.common.paths import ledger_path
    monkeypatch.setenv("MODELROOM_AI_SHADOWS", "off")
    store = _run_setup(tmp_path, monkeypatch, _cands(20))
    state = _remaining_after(1, monkeypatch)
    out = decide.run(("nba",), now=NOW, store=store, reader=store)
    assert out["nba"]["budget_cut_games"] == 1 and out["nba"]["coverage_this_run"]["failed_games"] == 1
    assert ledger.read_series(ledger_path("gemini_decisions")) == []    # nothing public for the half-asked game
    slate = json.loads(store.get("v1/gemini/nba/slate.json"))
    assert "g1" not in slate["games"]                                   # no earlier decision to keep, none invented
    # next refresh, time to spare: the same game is asked again and published whole, once
    monkeypatch.setattr(client, "remaining", lambda: 900)
    n = state["n"]
    decide.run(("nba",), now=NOW + timedelta(minutes=30), store=store, reader=store)
    assert state["n"] == n + 2
    rows = ledger.read_series(ledger_path("gemini_decisions"))
    assert [r["kind"] for r in rows].count("game_run") == 1 and rows[0]["evaluated"] == 80
    # and again: unchanged inputs, fully covered -> no request, no duplicate lines
    decide.run(("nba",), now=NOW + timedelta(minutes=60), store=store, reader=store)
    assert state["n"] == n + 2 and len(ledger.read_series(ledger_path("gemini_decisions"))) == len(rows)


def test_shadow_tests_are_skipped_when_time_is_short(tmp_path, monkeypatch):
    monkeypatch.setenv("MODELROOM_AI_SHADOWS", "on")
    store = _run_setup(tmp_path, monkeypatch, _cands(2))
    _remaining_after(99, monkeypatch)
    monkeypatch.setattr(client, "remaining", lambda: decide.SHADOW_MIN_S - 1)
    called = []
    monkeypatch.setattr(decide, "run_shadows", lambda *a, **k: called.append(1) or ({}, False))
    out = decide.run(("nba",), now=NOW, store=store, reader=store)
    assert called == [] and out["nba"]["shadows"]["status"].startswith("skipped: time budget")
    monkeypatch.setattr(client, "remaining", lambda: None)              # no deadline (local runs): as before
    decide.run(("nba",), now=NOW + timedelta(hours=7), store=store, reader=store)
    assert called == [1]


# ======================================================================== Fix 3 in the workflow
def test_the_gemini_step_has_a_deadline_inside_the_job_limit_and_cannot_block_projections():
    job = _deploy()
    steps = job["steps"]
    names = [s.get("name") for s in steps]
    assert names[0] == "Note when this job started" and steps[0]["run"] == 'echo "DEPLOY_STARTED_AT=$(date +%s)" >> "$GITHUB_ENV"'
    gem = next(s for s in steps if s.get("id") == "gemini")
    assert gem["continue-on-error"] is True and gem["timeout-minutes"] == 30
    assert job["timeout-minutes"] == 45                                 # not raised
    assert gem["run"].strip().splitlines() == ["pip install -q -e . boto3", "bash ../scripts/gemini-step.sh"]
    sh = (ROOT / "scripts" / "gemini-step.sh").read_text()
    assert "JOB_LIMIT_MIN=${JOB_LIMIT_MIN:-45}" in sh and "RESERVE_MIN=${RESERVE_MIN:-8}" in sh   # the job's 45, kept in step
    assert "MIN_DECIDE_S=${MIN_DECIDE_S:-180}" in sh and "SOFT_MARGIN_S=${SOFT_MARGIN_S:-60}" in sh
    # projections are published (and recorded) before the Gemini step starts
    assert names.index("Publish projections to the preview branch") < names.index("Gemini decisions and grading (TEST, free tier)")
    # decisions are published only from a Gemini step that finished normally (never from one cut off midway)
    scan2 = next(s for s in steps if s.get("id") == "scan2")
    pubd = next(s for s in steps if s.get("name") == "Publish Gemini decisions to the preview branch")
    assert "steps.gemini.outcome == 'success'" in scan2["if"] and "steps.gemini.outcome == 'success'" in pubd["if"]
    assert "steps.scan2.outcome == 'success'" in pubd["if"]
    # the scheduler is told when to wake whatever Gemini does
    assert next(s for s in steps if s.get("name") == "Tell the scheduler when to wake next")["if"] == "always()"


# ======================================================================== review fix A: strict request deadlines
import http.server  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import signal  # noqa: E402
import threading  # noqa: E402


class _Stall:
    """The review's case: the first byte arrives just before the limit, then a read blocks as long as it is allowed."""
    status = 200

    def __init__(self, limit):
        self.limit, self.n = limit, 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        self.n += 1
        time.sleep(self.limit * 0.95 if self.n == 1 else self.limit)
        return b"{" if self.n == 1 else b"}"


def test_a_stalled_response_cannot_exceed_its_limit(monkeypatch):
    # Before: a 2-second limit took 3.9 s (the check only ran between reads). Now the request returns at its limit.
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(client.urllib.request, "urlopen", lambda req, timeout: _Stall(timeout))
    t0 = time.time()
    with pytest.raises(TimeoutError):
        client._post("m1", {}, limit=2)
    assert time.time() - t0 < 2.6


@pytest.fixture
def local_gemini(monkeypatch):
    """A real HTTP server on 127.0.0.1 playing Gemini; `mode` picks its behaviour per test."""
    state = {"mode": "ok"}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.dumps({"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}).encode()
            if state["mode"] == "before_headers":
                time.sleep(6)
            if state["mode"] in ("chunked", "chunked_stall"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                for i, part in enumerate((body[:7], body[7:])):
                    if i and state["mode"] == "chunked_stall":
                        time.sleep(6)
                    self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if state["mode"] == "stall_body":
                self.wfile.write(body[:5])
                self.wfile.flush()
                time.sleep(6)
            elif state["mode"] == "trickle":
                for b in body:
                    self.wfile.write(bytes([b]))
                    self.wfile.flush()
                    time.sleep(0.3)
                return
            self.wfile.write(body if state["mode"] == "ok" else body[5:])

    H.protocol_version = "HTTP/1.1"
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for k in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(client, "BASE", f"http://127.0.0.1:{srv.server_address[1]}/v1beta")
    yield state
    srv.shutdown()


@pytest.mark.parametrize("mode", ["stall_body", "trickle", "before_headers", "chunked_stall"])
def test_real_socket_stalls_end_at_the_limit(local_gemini, mode):
    local_gemini["mode"] = mode
    t0 = time.time()
    with pytest.raises((TimeoutError, OSError)):
        client._post("m1", {"x": 1}, limit=2)
    assert time.time() - t0 < 2.6, mode
    # the abandoned request's own thread also ends within about its limit (every read waits only for the time left)
    for _ in range(40):
        if not [t for t in threading.enumerate() if t.name == "gemini-m1"]:
            break
        time.sleep(0.1)
    assert not [t for t in threading.enumerate() if t.name == "gemini-m1"]


@pytest.mark.parametrize("mode", ["ok", "chunked"])
def test_real_socket_normal_answer_is_unchanged(local_gemini, mode):
    local_gemini["mode"] = mode
    st, d = client._post("m1", {"x": 1}, limit=5)
    assert st == 200 and d["candidates"][0]["content"]["parts"][0]["text"] == "{}"
    o = client.generate_json("s", "u", {"type": "object"})
    assert o.ok and o.json == {}


def test_each_read_waits_only_for_the_time_left():
    class Sock:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, t):
            self.timeouts.append(t)

    class Resp:
        def __init__(self):
            self.fp = type("fp", (), {})()
            self.fp.raw = type("raw", (), {})()
            self.fp.raw._sock = Sock()
            self.n = 0

        def read1(self, n):
            self.n += 1
            time.sleep(0.2)
            return b"x" if self.n < 4 else b""
    r = Resp()
    assert client._read_by(r, time.time() + 2) == b"xxx"
    t = r.fp.raw._sock.timeouts
    assert len(t) == 4 and all(0 < x <= 2 for x in t) and t == sorted(t, reverse=True)   # shrinking with the time left


# ======================================================================== review fix B: grading and decisions bounded
STEP = ROOT / "scripts" / "gemini-step.sh"
STUB = r'''#!/usr/bin/env bash
# stand-in for `python -m modelroom.gemini <cmd> --league <lg>`: behaviour from GRADE / DECIDE
cmd=$3; mode=$( [ "$cmd" = grade ] && echo "${GRADE:-ok}" || echo "${DECIDE:-ok}" )
echo "$cmd deadline=${MODELROOM_GEMINI_DEADLINE:-}" >> "$CALLS"
L="$MODELROOM_LEDGER_DIR"
case "$mode" in
  ok)       echo "{\"$cmd\":\"complete line\"}" >> "$L/tracked.jsonl"; echo "{\"new\":1}" > "$L/new_$cmd.jsonl" ;;
  fail)     echo "{\"$cmd\":\"complete line\"}" >> "$L/tracked.jsonl"; exit 1 ;;
  hang)     printf '{"%s":"half a li' "$cmd" >> "$L/tracked.jsonl"; echo partial > "$L/new_$cmd.jsonl"; sleep 60 ;;
  stubborn) trap '' TERM; printf '{"%s":"half' "$cmd" >> "$L/tracked.jsonl"; sleep 60 ;;
  malformed) echo '{"broken": ' >> "$L/tracked.jsonl" ;;
  nonewline) printf '{"whole":"but no newline"}' > "$L/new_$cmd.jsonl" ;;
  fail_partial) echo "{\"$cmd\":\"complete line\"}" >> "$L/tracked.jsonl"; printf '{"half' >> "$L/tracked.jsonl"; exit 1 ;;
esac
'''


@pytest.fixture
def step_repo(tmp_path):
    if shutil.which("timeout") is None:
        pytest.skip("needs coreutils timeout")
    repo = tmp_path / "repo"
    (repo / "modeling" / "preview-ledger").mkdir(parents=True)
    led = repo / "modeling" / "preview-ledger"
    (led / "tracked.jsonl").write_text('{"published":"before this step"}\n')
    g = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)  # noqa: E731
    g("init", "-q")
    g("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "published")
    stub = tmp_path / "python-stub"
    stub.write_text(STUB)
    stub.chmod(0o755)
    return {"repo": repo, "led": led, "stub": stub, "calls": tmp_path / "calls", "tmp": tmp_path}


def run_step(r, hard_in, **env):
    """Run scripts/gemini-step.sh from modeling/ with the hard stop `hard_in` seconds away."""
    e = {k: v for k, v in os.environ.items() if not k.startswith(("MODELROOM_GEMINI", "GITHUB_"))}
    e.update({"PYTHON": str(r["stub"]), "CALLS": str(r["calls"]), "MODELROOM_LEDGER_DIR": str(r["led"]),
              "NBA_OK": "1", "NFL_OK": "1", "DEPLOY_STARTED_AT": str(int(time.time()) + hard_in - (45 - 8) * 60),
              "SOFT_MARGIN_S": "1", "MIN_DECIDE_S": "1", "KILL_AFTER_S": "1"})
    e.update({k: str(v) for k, v in env.items()})
    t0 = time.time()
    p = subprocess.run(["bash", str(STEP)], cwd=r["repo"] / "modeling", env=e, text=True, capture_output=True, timeout=90)
    return p, time.time() - t0


def calls(r):
    return r["calls"].read_text().splitlines() if r["calls"].exists() else []


def ledger_state(r):
    return {p.name: p.read_text() for p in sorted(r["led"].iterdir())}


PUBLISHED = {"tracked.jsonl": '{"published":"before this step"}\n'}


def test_step_normal_completion_keeps_whole_results(step_repo):
    p, _ = run_step(step_repo, 60)
    assert p.returncode == 0, p.stdout + p.stderr
    assert [c.split()[0] for c in calls(step_repo)] == ["grade", "decide"]
    hard = int(re.search(r"\((\d+)s from now\)", p.stdout).group(1))
    assert 55 <= hard <= 60
    soft = int(calls(step_repo)[1].split("deadline=")[1])
    assert abs(soft - (time.time() + hard - 1)) < 5                     # requests stop SOFT_MARGIN_S before the hard stop
    st = ledger_state(step_repo)
    assert st["tracked.jsonl"].endswith('{"grade":"complete line"}\n{"decide":"complete line"}\n')
    assert "new_grade.jsonl" in st and "new_decide.jsonl" in st         # kept for the scan and the decisions publish


def test_step_grading_stopped_at_the_limit_fails_and_leaves_nothing_half_written(step_repo):
    p, took = run_step(step_repo, 3, GRADE="hang")
    assert p.returncode == 1 and "::error::Gemini grading was stopped at the time limit" in p.stdout
    assert took < 8 and [c.split()[0] for c in calls(step_repo)] == ["grade"]      # decisions never started
    assert ledger_state(step_repo) == PUBLISHED                         # half line reverted, new file removed


def test_step_decisions_stopped_at_the_limit_fail_and_are_discarded(step_repo):
    p, took = run_step(step_repo, 4, DECIDE="hang")
    assert p.returncode == 1 and "::error::Gemini decisions were stopped" not in p.stdout
    assert "::error::Gemini decisions was stopped at the time limit" in p.stdout
    assert took < 9 and ledger_state(step_repo) == PUBLISHED           # grading's complete line goes too: all or nothing


def test_step_a_command_ignoring_term_is_killed_and_still_fails(step_repo):
    p, took = run_step(step_repo, 3, GRADE="stubborn")
    assert p.returncode == 1 and "grading was stopped" in p.stdout and took < 9
    assert ledger_state(step_repo) == PUBLISHED


def test_step_python_errors_stay_warnings_with_whole_lines(step_repo):
    p, _ = run_step(step_repo, 60, GRADE="fail")
    assert p.returncode == 0 and "::warning::Gemini grading did not finish (exit 1)" in p.stdout
    assert [c.split()[0] for c in calls(step_repo)] == ["grade", "decide"]
    assert '{"grade":"complete line"}' in ledger_state(step_repo)["tracked.jsonl"]


def test_step_skips_decisions_without_enough_time_and_starts_nothing_past_the_limit(step_repo):
    p, _ = run_step(step_repo, 60, MIN_DECIDE_S=600)
    assert p.returncode == 0 and "decisions skipped this refresh" in p.stdout
    assert [c.split()[0] for c in calls(step_repo)] == ["grade"]
    step_repo["calls"].unlink()
    p, _ = run_step(step_repo, -5)
    assert p.returncode == 0 and "not started: the time limit has passed" in p.stdout and calls(step_repo) == []
    p, _ = run_step(step_repo, 60, NBA_OK=0, NFL_OK=0)
    assert p.returncode == 0 and "no league data ready" in p.stdout and calls(step_repo) == []


def test_step_cancelled_by_the_runner_publishes_nothing(step_repo):
    # A cancelled run: the runner signals the step; the step does not succeed, and every later step that could
    # publish Gemini output is gated on its success (only the heartbeat stop and the scheduler report always run).
    e = {k: v for k, v in os.environ.items() if not k.startswith("MODELROOM_GEMINI")}
    e.update({"PYTHON": str(step_repo["stub"]), "CALLS": str(step_repo["calls"]), "MODELROOM_LEDGER_DIR": str(step_repo["led"]),
              "NBA_OK": "1", "DEPLOY_STARTED_AT": str(int(time.time()) + 60 - 37 * 60), "GRADE": "hang"})
    p = subprocess.Popen(["bash", str(STEP)], cwd=step_repo["repo"] / "modeling", env=e, start_new_session=True,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for _ in range(50):
        if calls(step_repo):
            break
        time.sleep(0.1)
    os.killpg(p.pid, signal.SIGTERM)
    assert p.wait(timeout=20) != 0
    steps = _deploy()["steps"]
    after = steps[[s.get("id") for s in steps].index("gemini") + 1:]
    always = [s["name"] for s in after if "always()" in str(s.get("if", ""))]
    assert always == ["Stop the scheduler lease heartbeat", "Tell the scheduler when to wake next"]
    for name in ("Privacy scan of the decision lines about to be published", "Publish Gemini decisions to the preview branch"):
        st = next(s for s in steps if s.get("name") == name)
        assert "steps.gemini.outcome == 'success'" in st["if"] and "always()" not in st["if"]


# ======================================================================== review fix C: truncated responses
def _truncating_server(monkeypatch, plan):
    """A real HTTP/1.1 server on 127.0.0.1. plan: list of 'ok' | 'short' (Content-Length, body cut off) |
    'chunked_short' (chunked, body cut off) | 'garbage' (complete, not JSON), one per request (the last repeats)."""
    served = []

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            mode = plan[min(len(served), len(plan) - 1)]
            served.append(mode)
            ans = json.dumps({"evaluations": [{"o": "o1", "decision": "pass", "side": "over", "quality": "low", "reason": "x"}]})
            body = json.dumps({"candidates": [{"content": {"parts": [{"text": ans}]}}], "usageMetadata": {"candidatesTokenCount": 2}}).encode()
            if mode == "garbage":
                body = b"<html>proxy error</html>"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            if mode == "chunked_short":
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(f"{len(body):x}\r\n".encode() + body[:20])
            else:
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[:20] if mode == "short" else body)
            self.wfile.flush()
            self.close_connection = True

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for k in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("MODELROOM_GEMINI_DEADLINE", raising=False)
    monkeypatch.setattr(client, "BASE", f"http://127.0.0.1:{srv.server_address[1]}/v1beta")
    return srv, served


@pytest.mark.parametrize("mode, exc", [("short", "JSONDecodeError"), ("chunked_short", "IncompleteRead"), ("garbage", "JSONDecodeError")])
def test_a_truncated_or_garbled_response_is_an_ordinary_failed_request(monkeypatch, capsys, mode, exc):
    srv, served = _truncating_server(monkeypatch, [mode])
    try:
        o = client.generate_json("s", "u", {"type": "object"})            # used to raise and stop the whole run
    finally:
        srv.shutdown()
    assert not o.ok and o.reason == "error"
    assert len(served) == len(client.models())                          # every model in the fallback was tried
    err = capsys.readouterr().err
    assert f"incomplete or unreadable response ({exc})" in err and "proxy error" not in err


@pytest.mark.parametrize("first", ["short", "chunked_short"])
def test_the_next_model_recovers_from_a_truncated_response(monkeypatch, first):
    srv, served = _truncating_server(monkeypatch, [first, "ok"])
    try:
        o = client.generate_json("s", "u", {"type": "object"})
    finally:
        srv.shutdown()
    assert o.ok and served == [first, "ok"] and o.json["evaluations"][0]["decision"] == "pass"


def _raise_then(exc_seq):
    """A fake `post` raising the given exceptions (or returning) in turn, then answering normally."""
    calls = []

    def post(model, body):
        calls.append(model)
        e = exc_seq[min(len(calls), len(exc_seq)) - 1] if len(calls) <= len(exc_seq) else None
        if e is not None:
            raise e
        return _ok(json.loads(body["contents"][0]["parts"][0]["text"])["OPPORTUNITIES"])
    return post, calls


def test_decide_game_survives_a_truncated_answer_and_the_single_retry_covers_it(monkeypatch):
    import http.client as hc
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("MODELROOM_GEMINI_DEADLINE", raising=False)
    n = len(client.models())
    # every model's first answer is cut off -> generate_json fails "error" -> decide_game's one retry succeeds
    post, calls = _raise_then([hc.IncompleteRead(b"{"), json.JSONDecodeError("x", "{", 1), hc.IncompleteRead(b"")][:n])
    orig = client.generate_json
    monkeypatch.setattr(client, "generate_json", lambda *a, **k: orig(*a, **{**k, "post": post}))
    r = decide.decide_game("nba", G, _cands(2), {}, [], [], NOW)
    assert r["status"] == "ok" and r["coverage"]["evaluated"] == 8 and len(calls) == n + 1   # n failed + 1 retry


def test_one_bad_game_cannot_stop_the_league_s_run(tmp_path, monkeypatch):
    import http.client as hc
    from modelroom.archive.store import LocalStore
    from modelroom.common import ledger
    from modelroom.common.paths import ledger_path
    monkeypatch.setenv("MODELROOM_AI_SHADOWS", "off")
    monkeypatch.setenv("MODELROOM_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("MODELROOM_GEMINI_DEADLINE", raising=False)
    store = LocalStore(tmp_path / "r2")
    good, bad = _cands(1, "g1"), _cands(1, "g2")
    for c in good + bad:
        c.update(league="nba", home="AAA", away="BBB", game="BBB @ AAA", team="AAA")
    games = [{**G, "game_id": "g1"}, {**G, "game_id": "g2", "start_time": "2026-12-19T03:00:00+00:00"}]
    for c in bad:
        c["start_time"] = games[1]["start_time"]
    monkeypatch.setattr(decide, "build", lambda lg, now, reader: {"games": games, "candidates": good + bad, "players": {},
                                                                  "research": {"items": [], "errors": [], "counts": {}}, "model_versions": {}}
                        if lg == "nba" else {"games": [], "candidates": [], "players": {}, "research": None, "model_versions": {}})

    def post(model, body):
        pack = json.loads(body["contents"][0]["parts"][0]["text"])
        if "7:00 PM" in pack["GAME"]["start_pt"]:                       # game 2 (03:00 UTC): its answers are always cut off
            raise hc.IncompleteRead(b'{"cand')
        opps = pack.get("OPPORTUNITIES")
        return _ok(opps or [])
    orig = client.generate_json
    monkeypatch.setattr(client, "generate_json", lambda *a, **k: orig(*a, **{**k, "post": post}))
    out = decide.run(("nba", "nfl"), now=NOW, store=store, reader=store)  # no exception
    cov = out["nba"]["coverage_this_run"]
    assert cov["failed_games"] == 1 and cov["failures"] == {"unavailable: error": 1}
    rows = ledger.read_series(ledger_path("gemini_decisions"))
    assert {r["event_game_id"] if "event_game_id" in r else r["game_id"] for r in rows} == {"g1"}   # g1 published, g2 not
    assert out["nfl"]["status"] == "no games in the window"             # the run went on to the next league


# ======================================================================== point 4: what a Python error may publish
def test_step_publishes_complete_lines_from_a_python_error_but_never_a_partial_one(step_repo):
    p, _ = run_step(step_repo, 60, DECIDE="fail")
    assert p.returncode == 0 and "decisions not made this refresh (exit 1)" in p.stdout
    assert ledger_state(step_repo)["tracked.jsonl"].endswith('{"decide":"complete line"}\n')        # whole lines kept
    p, _ = run_step(step_repo, 60, DECIDE="fail_partial")
    assert p.returncode == 1 and "partial or malformed ledger line" in p.stdout
    assert ledger_state(step_repo) == PUBLISHED                         # one half line: everything from the step goes


@pytest.mark.parametrize("mode", ["malformed", "nonewline"])
def test_step_never_lets_a_malformed_line_through(step_repo, mode):
    p, _ = run_step(step_repo, 60, DECIDE=mode)
    assert p.returncode == 1 and "partial or malformed ledger line" in p.stdout
    assert ledger_state(step_repo) == PUBLISHED


def test_the_publishing_policy_is_written_down():
    sh = STEP.read_text()
    for s in ("an ordinary Python error in grade or", "COMPLETE decisions/grades written before the",
              "stopped at the hard stop, or killed", "every unpublished ledger change this step made is discarded",
              "a partial or malformed\n#     not whole JSON lines", "cancelled by the runner"):
        assert s.replace("\n#     ", " ").split()[0] in sh
    assert "partial or malformed" in sh and "COMPLETE decisions/grades" in sh
