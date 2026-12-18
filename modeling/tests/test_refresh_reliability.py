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
    assert "export MODELROOM_GEMINI_DEADLINE=$(( ${DEPLOY_STARTED_AT:-$(date +%s)} + (45 - 8) * 60 ))" in gem["run"]
    assert "less than 3 minutes left before the deadline" in gem["run"]
    # projections are published (and recorded) before the Gemini step starts
    assert names.index("Publish projections to the preview branch") < names.index("Gemini decisions and grading (TEST, free tier)")
    # decisions are published only from a Gemini step that finished normally (never from one cut off midway)
    scan2 = next(s for s in steps if s.get("id") == "scan2")
    pubd = next(s for s in steps if s.get("name") == "Publish Gemini decisions to the preview branch")
    assert "steps.gemini.outcome == 'success'" in scan2["if"] and "steps.gemini.outcome == 'success'" in pubd["if"]
    assert "steps.scan2.outcome == 'success'" in pubd["if"]
    # the scheduler is told when to wake whatever Gemini does
    assert next(s for s in steps if s.get("name") == "Tell the scheduler when to wake next")["if"] == "always()"
