"""Gemini decision system (TEST, Moose 2026-11-30): candidates, validation, recording, grading. No network."""
import json
from datetime import datetime, timezone

import pytest

from modelroom.archive.store import LocalStore
from modelroom.gemini import candidates as C
from modelroom.gemini import client, decide, grade
from modelroom.gemini.validate import validate

NOW = datetime(2026, 11, 30, 16, tzinfo=timezone.utc)


def test_prop_probs_half_and_whole_lines():
    grid = {"k0": 1, "step": 1, "p": [0.99, 0.9, 0.8, 0.6, 0.5, 0.3]}       # P(>=1) .. P(>=6)
    assert C.prop_probs(grid, 3.5) == {"over": 0.6, "under": 0.4, "push": 0.0}    # over 3.5 = P(>=4)
    w = C.prop_probs(grid, 4.0)                                                    # over = P(>=5), push = P(=4)
    assert w["over"] == 0.5 and w["push"] == pytest.approx(0.1) and w["under"] == pytest.approx(0.4)
    assert C.grid_ge(grid, 0) == 1.0 and C.grid_ge(grid, 99) == 0.0


def test_novig_and_model_rank():
    a, b = C.novig(-110, -110)
    assert a == pytest.approx(0.5)
    cands = [{"id": "x", "sides": {"over": {"model_prob": 0.6, "edge": 0.08}, "under": {"model_prob": 0.4, "edge": -0.08}}},
             {"id": "y", "sides": {"home": {"model_prob": 0.55, "edge": 0.01}, "away": {"model_prob": 0.45, "edge": -0.01}}}]
    C.model_rank(cands)
    assert [(c["id"], c["model_pick"], c["model_rank"]) for c in cands] == [("x", "over", 1), ("y", "home", 2)]


def _cand(cid="g1|p1|points", kind="prop", player_id="p1"):
    return {"id": cid, "kind": kind, "game_id": "g1", "player_id": player_id, "line": 24.5, "market": "points", "start_time": "2026-12-01T00:00:00+00:00",
            "model": {"mean": 27.3}, "sides": {"over": {"model_prob": 0.61, "price": -115, "market_prob_novig": 0.52, "edge": 0.09},
                                                "under": {"model_prob": 0.39, "price": -105, "market_prob_novig": 0.48, "edge": -0.09}},
            "context": {"last10_avg": 26.1}, "price_source": {}}


RESEARCH = [{"id": "r1", "kind": "injury", "status": "confirmed", "injury_status": "out", "player_id": "p9", "text": "Teammate X (TEAM): Out, ankle."},
            {"id": "r2", "kind": "news", "status": "reported", "text": "Coach says he will play 34 minutes."},
            {"id": "r3", "kind": "injury", "status": "conflicting", "injury_status": "questionable", "player_id": "p2", "text": "Y questionable."}]


def test_validate_refuses_invented_numbers_ids_and_sides():
    raw = {"evaluations": [
        {"candidate_id": "g1|p1|points", "decision": "recommend", "selection": "over", "evidence_quality": "high", "summary": "Model 27.3 vs line 24.5.",
         "evidence_for": [{"text": "Averages 26.1 over his last 10.", "cites": ["stats"]},
                          {"text": "Coach expects 34 minutes.", "cites": ["r2"]},
                          {"text": "He scored 41 last night.", "cites": ["stats"]},          # 41 is in no source -> dropped
                          {"text": "Teammate out.", "cites": ["r99"]}],                      # unknown citation dropped, claim kept
         "evidence_against": [{"text": "Y is questionable.", "cites": ["r3"]}], "risks": ["blowout"]},
        {"candidate_id": "nope", "decision": "recommend", "selection": "over", "evidence_quality": "low", "summary": "", "evidence_for": [], "evidence_against": [], "risks": []},
        {"candidate_id": "g2|moneyline", "decision": "recommend", "selection": "over", "evidence_quality": "low", "summary": "", "evidence_for": [], "evidence_against": [], "risks": []}]}
    cands = {"g1|p1|points": _cand(), "g2|moneyline": {**_cand("g2|moneyline", "game"), "sides": {"home": {}, "away": {}}}}
    ev, notes = validate(raw, cands, RESEARCH)
    a = ev[0]
    assert a["decision"] == "recommend" and a["rank"] == 1
    assert [x["text"] for x in a["evidence_for"]] == ["Averages 26.1 over his last 10.", "Coach expects 34 minutes.", "Teammate out."]
    assert a["evidence_for"][2]["cites"] == []
    assert a["evidence_quality"] == "medium"                      # cites a conflicting item
    assert ev[1]["decision"] == "pass" and ev[1]["selection"] is None   # invalid side for a moneyline
    assert len(ev) == 2 and any("unknown candidate" in n for n in notes)


def test_validate_never_recommends_a_confirmed_out_player():
    raw = {"evaluations": [{"candidate_id": "g1|p9|points", "decision": "recommend", "selection": "under", "evidence_quality": "high", "summary": "",
                            "evidence_for": [{"text": "Listed out.", "cites": ["r1"]}], "evidence_against": [], "risks": []}]}
    ev, notes = validate(raw, {"g1|p9|points": _cand("g1|p9|points", player_id="p9")}, RESEARCH)
    assert ev[0]["decision"] == "pass" and any("confirmed Out" in n for n in notes)


def test_settle_props_and_game_lines():
    games = {"g1": {"home": 110, "away": 104}}
    stats = {("g1", "p1"): {"points": 25.0, "played": True}, ("g1", "p2"): {"points": 0.0, "played": False}}
    c = _cand()
    assert grade.settle(c, "over", games, stats)[0] == "win"
    assert grade.settle({**c, "player_id": "p2"}, "over", games, stats)[0] == "void"
    assert grade.settle({**c, "line": 25.0}, "over", games, stats)[0] == "push"
    g = {"kind": "game", "game_id": "g1", "market": "spread", "line": -6.0}
    assert grade.settle(g, "home", games, stats)[0] == "push"                      # won by exactly 6
    assert grade.settle({**g, "line": -5.5}, "away", games, stats)[0] == "loss"
    assert grade.settle({**g, "market": "total", "line": 213.5}, "over", games, stats)[0] == "win"
    assert grade.settle({**g, "market": "moneyline"}, "away", games, stats)[0] == "loss"
    assert grade.settle(g, "home", {"g1": {"home": None, "away": None}}, stats)[0] == "pending"
    assert grade.units("win", -125) == 0.8 and grade.units("win", 150) == 1.5 and grade.units("loss", -110) == -1.0


def test_record_has_interval_expected_and_roi():
    r = grade.record([{"result": "win", "model_prob": 0.6, "units": 0.91}, {"result": "loss", "model_prob": 0.6, "units": -1.0},
                      {"result": "win", "model_prob": 0.7, "units": 0.8}, {"result": "pending", "model_prob": 0.6, "units": None}])
    assert (r["win"], r["loss"], r["pending"], r["graded"]) == (2, 1, 1, 3)
    assert r["hit_rate"] == pytest.approx(0.6667, abs=1e-4) and r["ci95"][0] < 0.67 < r["ci95"][1]
    assert r["expected"] == pytest.approx(0.6333, abs=1e-4) and r["units"] == pytest.approx(0.71)


def test_run_records_private_run_and_public_commitment(tmp_path, monkeypatch):
    monkeypatch.setenv("MODELROOM_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    store = LocalStore(tmp_path / "r2")
    cand = {**_cand(), "league": "nba", "home": "AAA", "away": "BBB", "game": "BBB @ AAA", "player": "P One", "team": "AAA", "model_pick": "over", "model_rank": 1}
    monkeypatch.setattr(decide, "build", lambda lg, now, reader: {"games": [{"game_id": "g1"}], "candidates": [cand] if lg == "nba" else [],
                                                                  "research": {"items": RESEARCH, "errors": [], "counts": {}}, "model_versions": {}})
    answer = {"slate_notes": "", "evaluations": [{"candidate_id": cand["id"], "decision": "recommend", "selection": "over", "rank": 1, "evidence_quality": "medium",
                                                  "summary": "Minutes up.", "evidence_for": [{"text": "Coach expects 34 minutes.", "cites": ["r2"]}], "evidence_against": [], "risks": []}]}
    calls = []

    def fake_post(model, body):
        calls.append(model)
        assert "test-key-not-real" not in json.dumps(body)
        return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}], "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}}
    monkeypatch.setattr(client, "_post", fake_post)
    orig = client.generate_json
    monkeypatch.setattr(client, "generate_json", lambda *a, **k: orig(*a, **{**k, "post": fake_post}))
    out = decide.run(("nba", "nfl"), now=NOW, store=store, reader=store)
    assert out["nba"]["recommended"] == 1 and out["nba"]["public_lines"] == 1 and out["nfl"]["status"] == "no candidates"
    from modelroom.common import ledger
    from modelroom.common.paths import ledger_path
    rows = ledger.read_series(ledger_path("gemini_decisions"))
    pub = json.dumps(rows)
    assert "24.5" not in pub and "-115" not in pub and "Coach" not in pub        # no line, price or text in public
    run = json.loads(store.get(rows[0]["private_key"]))
    assert run["evaluations"][0]["decision"] == "recommend" and run["candidates"][0]["sides"]["over"]["price"] == -115
    # same inputs again: no second Gemini call
    out2 = decide.run(("nba",), now=NOW, store=store, reader=store)
    assert "no Gemini call" in out2["nba"]["status"] and len(calls) == 1
    # a later run that no longer recommends it writes a 'withdrawn' line, and that becomes the official decision
    answer["evaluations"] = []
    RESEARCH.append({"id": "r4", "kind": "news", "status": "reported", "text": "New update."})
    try:
        decide.run(("nba",), now=datetime(2026, 11, 30, 20, tzinfo=timezone.utc), store=store, reader=store)
    finally:
        RESEARCH.pop()
    off = decide.official(ledger.read_series(ledger_path("gemini_decisions")))
    assert off[cand["id"]]["decision"] == "withdrawn"


def test_search_grounding_is_off_by_default(monkeypatch):
    monkeypatch.delenv("MODELROOM_GEMINI_SEARCH", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    seen = {}

    def post(model, body):
        seen["tools"] = body.get("tools")
        return 200, {"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}
    o = client.generate_json("s", "u", {"type": "object"}, grounded=True, post=post)
    assert o.ok and seen["tools"] is None


def test_quota_falls_back_then_reports(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    tried = []

    def post(model, body):
        tried.append(model)
        return 429, {}
    o = client.generate_json("s", "u", {"type": "object"}, post=post)
    assert not o.ok and o.reason == "quota" and tried == [client.DEFAULT_MODEL, client.MIDDLE_MODEL, client.FALLBACK_MODEL]
