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


def test_run_decides_every_opportunity_per_game_and_records(tmp_path, monkeypatch):
    monkeypatch.setenv("MODELROOM_AI_SHADOWS", "off")
    monkeypatch.setenv("MODELROOM_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    store = LocalStore(tmp_path / "r2")
    g = {"game_id": "g1", "start_time": "2026-12-01T00:00:00+00:00", "home": "AAA", "away": "BBB", "home_name": "A", "away_name": "B"}
    priced = {**_cand(), "league": "nba", "home": "AAA", "away": "BBB", "game": "BBB @ AAA", "player": "P One", "team": "AAA", "line_kind": "book",
              "price_source": {"books": 5}}
    model_only = {**_cand("g1|p1|rebounds"), "league": "nba", "home": "AAA", "away": "BBB", "game": "BBB @ AAA", "player": "P One", "team": "AAA",
                  "market": "rebounds", "line": 8.0, "line_kind": "model_threshold", "price_source": {"books": 0},
                  "sides": {"over": {"model_prob": 0.55, "price": None, "market_prob_novig": None, "edge": None},
                            "under": {"model_prob": 0.45, "price": None, "market_prob_novig": None, "edge": None}}}
    third = {**model_only, "id": "g1|p1|assists", "market": "assists"}
    cands = [priced, model_only, third]
    C.model_rank(cands)
    monkeypatch.setattr(decide, "build", lambda lg, now, reader: {"games": [g], "candidates": cands, "players": {"p1": {"name": "P One", "injury_status": None}},
                                                                  "research": {"items": [dict(x, team="AAA") for x in RESEARCH], "errors": [], "counts": {}}, "model_versions": {}}
                        if lg == "nba" else {"games": [], "candidates": [], "players": {}, "research": None, "model_versions": {}})
    answer = {"evaluations": [
        {"o": "rebounds", "decision": "recommend", "side": "under", "quality": "medium", "reason": "Minutes down.", "summary": "Coach expects 34 minutes.",
         "evidence_for": [{"text": "Coach expects 34 minutes.", "cites": ["r2"]}], "evidence_against": [], "risks": ["role"]},
        {"o": "points", "decision": "pass", "side": "over", "quality": "low", "reason": "Fair price."}]}          # assists left out on purpose
    seen_packs = []

    def fake_post(model, body):
        seen_packs.append(body["contents"][0]["parts"][0]["text"])
        assert "test-key-not-real" not in json.dumps(body)
        txt = json.dumps({"order": ["k1"]})
        if "OPPORTUNITIES" in seen_packs[-1]:
            oid = {o["market"]: o["o"] for o in json.loads(seen_packs[-1])["OPPORTUNITIES"]}       # answer by market, whatever the o-ids
            txt = json.dumps({"evaluations": [dict(e, o=oid[e["o"]]) for e in answer["evaluations"]]})
        return 200, {"candidates": [{"content": {"parts": [{"text": txt}]}}], "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}}
    orig = client.generate_json
    monkeypatch.setattr(client, "generate_json", lambda *a, **k: orig(*a, **{**k, "post": fake_post}))
    out = decide.run(("nba", "nfl"), now=NOW, store=store, reader=store)
    cov = out["nba"]["coverage_this_run"]
    assert cov["opportunities"] == 3 and cov["evaluated"] == 2 and cov["recommended"] == 1
    pack = json.loads(seen_packs[0])
    assert {o["line_kind"] for o in pack["OPPORTUNITIES"]} == {"book", "model_threshold"}      # unpriced markets are sent too
    assert all("p_over" in o and "p_under" in o for o in pack["OPPORTUNITIES"])               # both sides, every time
    by_m = {o["market"]: o for o in pack["OPPORTUNITIES"]}
    assert "price_over" not in by_m["rebounds"] and by_m["points"]["price_over"] == -115          # no price invented for model-only
    slate = json.loads(store.get("v1/gemini/nba/slate.json"))
    ev = {e["candidate_id"]: e for e in slate["games"]["g1"]["evaluations"]}
    assert ev["g1|p1|rebounds"]["decision"] == "recommend" and ev["g1|p1|rebounds"]["disagrees_with_model"] is True
    assert ev["g1|p1|assists"].get("not_evaluated") is True and ev["g1|p1|assists"]["decision"] == "pass"
    assert json.loads(store.get("v1/gemini/ranking.json"))["order"] == ["g1|p1|rebounds"]
    from modelroom.common import ledger
    from modelroom.common.paths import ledger_path
    rows = ledger.read_series(ledger_path("gemini_decisions"))
    assert [r["kind"] for r in rows] == ["game_run", "prop"] and rows[0]["evaluated"] == 2
    pub = json.dumps(rows)
    assert "24.5" not in pub and "-115" not in pub and "Coach" not in pub
    # the last answer left a third unevaluated: same inputs are asked again, and this time it answers everything
    answer["evaluations"].append({"o": "assists", "decision": "pass", "side": "over", "quality": "low", "reason": "Thin."})
    n = len(seen_packs)
    decide.run(("nba",), now=datetime(2026, 11, 30, 16, 30, tzinfo=timezone.utc), store=store, reader=store)
    assert len([p for p in seen_packs[n:] if "OPPORTUNITIES" in p]) == 1
    # unchanged inputs and full coverage: no new game request
    n = len(seen_packs)
    decide.run(("nba",), now=datetime(2026, 11, 30, 17, tzinfo=timezone.utc), store=store, reader=store)
    assert len([p for p in seen_packs[n:] if "OPPORTUNITIES" in p]) == 0
    # inputs change near tip and the AI drops the pick: a 'withdrawn' line becomes the official decision
    answer["evaluations"] = [{"o": "rebounds", "decision": "pass", "side": "under", "quality": "low", "reason": "Unclear."}]
    RESEARCH.append({"id": "r4", "kind": "news", "status": "reported", "text": "New update.", "team": "AAA"})
    try:
        decide.run(("nba",), now=datetime(2026, 11, 30, 20, tzinfo=timezone.utc), store=store, reader=store)
    finally:
        RESEARCH.pop()
    off = decide.official(ledger.read_series(ledger_path("gemini_decisions")))
    assert off["g1|p1|rebounds"]["decision"] == "withdrawn"


def test_every_board_market_becomes_an_opportunity():
    grid = {"k0": 0, "step": 1, "p": [1.0, 0.95, 0.85, 0.7, 0.55, 0.4, 0.25, 0.1]}
    board = {"model": {"version": "0.2.0"}, "games": [{"game_id": "g1", "start_time": "2026-12-01T00:00:00+00:00", "game_date": "2026-11-30",
             "home": {"abbr": "AAA"}, "away": {"abbr": "BBB"}, "players": [{"player_id": "p1", "name": "P", "team": "AAA", "opp": "BBB", "position": "G",
             "markets": {m: {"label": m, "mean": 4.2, "grid": grid, "thresholds": [{"op": ">=", "threshold": 3.0}, {"op": ">=", "threshold": 5.0}]}
                         for m in ("points", "rebounds", "assists", "threes", "steals", "blocks", "pra")}}]}]}
    view = {"2026-11-30": {"games": {"g1": {"players": {"p1": {"consensus_line": 4.5, "books": [{"line": 4.5, "over": -110, "under": -110}]}}}}}}
    cands, players = C.prop_candidates("nba", board, view, {}, NOW)
    by = {c["market"]: c for c in cands}
    assert set(by) == {"points", "rebounds", "assists", "threes", "steals", "blocks", "pra"}
    assert by["points"]["line_kind"] == "book" and by["points"]["line"] == 4.5 and by["points"]["sides"]["over"]["price"] == -110
    r = by["rebounds"]
    assert r["line_kind"] == "model_threshold" and r["line"] == 5.0 and r["sides"]["over"]["price"] is None
    assert r["sides"]["over"]["model_prob"] == 0.4 and r["sides"]["under"]["model_prob"] == 0.6     # P(>=5) and P(<5)
    assert "p1" in players
    # a model threshold settles as "at least": exactly the threshold is a win for Over, never a push
    games, stats = {"g1": {"home": 1, "away": 0}}, {("g1", "p1"): {"played": True, "rebounds": 5.0}}
    assert grade.settle(r, "over", games, stats)[0] == "win" and grade.settle(r, "under", games, stats)[0] == "loss"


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


def test_large_games_are_split_without_splitting_a_player(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    g = {"game_id": "g1", "start_time": "2026-12-01T00:00:00+00:00", "home": "AAA", "away": "BBB"}
    cands = [{**_cand(f"g1|p{i}|{m}", player_id=f"p{i}"), "market": m, "player": f"P{i}", "line_kind": "model_threshold"}
             for i in range(20) for m in ("points", "rebounds", "assists", "threes")]          # 80 opportunities, 4 per player
    sizes = []

    def post(model, body):
        opps = json.loads(body["contents"][0]["parts"][0]["text"])["OPPORTUNITIES"]
        sizes.append([o["player"] for o in opps])
        return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps({"evaluations": [
            {"o": o["o"], "decision": "pass", "side": "over", "quality": "low", "reason": "x"} for o in opps]})}]}}]}
    orig = client.generate_json
    monkeypatch.setattr(client, "generate_json", lambda *a, **k: orig(*a, **{**k, "post": post}))
    r = decide.decide_game("nba", g, cands, {}, [], [], NOW)
    assert len(sizes) == 2 and r["coverage"]["evaluated"] == 80 and r["diagnostics"]["requests"] == 2
    assert not set(sizes[0]) & set(sizes[1])                                                 # each player in one request only


def test_a_recommendation_without_evidence_gets_one_follow_up(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    g = {"game_id": "g1", "start_time": "2026-12-01T00:00:00+00:00", "home": "AAA", "away": "BBB"}
    cands = [{**_cand(), "player": "P", "line_kind": "book"}]
    calls = []

    def post(model, body):
        follow = "FOLLOW-UP" in body["systemInstruction"]["parts"][0]["text"]
        calls.append(follow)
        o = json.loads(body["contents"][0]["parts"][0]["text"])["OPPORTUNITIES"][0]["o"]
        e = {"o": o, "decision": "recommend", "side": "over", "quality": "medium", "reason": "Form."}
        if follow:
            e.update(summary="Steady role.", evidence_for=[{"text": "Averages 26.1 over his last 10.", "cites": ["stats"]}], evidence_against=[], risks=["blowout"])
        return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps({"evaluations": [e]})}]}}]}
    orig = client.generate_json
    monkeypatch.setattr(client, "generate_json", lambda *a, **k: orig(*a, **{**k, "post": post}))
    r = decide.decide_game("nba", g, cands, {}, [], [], NOW)
    assert calls == [False, True]
    e = r["evaluations"][0]
    assert e["decision"] == "recommend" and e["evidence_for"][0]["text"].startswith("Averages")


def test_research_view_reads_both_run_formats():
    ev = {"evidence_for": [{"text": "x", "cites": ["r1"]}], "evidence_against": [], "research_findings": []}
    item = {"id": "r1", "kind": "news", "source": "ESPN news", "url": None, "published": None, "retrieved": "t", "status": "reported", "text": "t"}
    assert grade._research_view({"research": [item]}, ev)[0]["source"] == "ESPN news"               # per-game runs
    assert grade._research_view({"research": {"items": [item]}}, ev)[0]["source"] == "ESPN news"    # league runs


def test_shadows_run_on_the_same_games_and_never_touch_live(tmp_path, monkeypatch):
    from modelroom.gemini import shadow as S
    monkeypatch.setenv("MODELROOM_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    store = LocalStore(tmp_path / "r2")
    g = {"game_id": "g1", "start_time": "2026-11-30T20:00:00+00:00", "home": "AAA", "away": "BBB", "home_name": "A", "away_name": "B"}
    base = {**_cand(), "league": "nba", "home": "AAA", "away": "BBB", "game": "BBB @ AAA", "player": "P One", "team": "AAA", "line_kind": "model_threshold",
            "start_time": g["start_time"], "line": 20.0, "price_source": {"books": 0},
            "sides": {"over": {"model_prob": 0.66, "price": None, "market_prob_novig": None, "edge": None},
                      "under": {"model_prob": 0.34, "price": None, "market_prob_novig": None, "edge": None}}}
    med = {**base, "line": 27.0, "sides": {"over": {"model_prob": 0.5, "price": None, "market_prob_novig": None, "edge": None},
                                           "under": {"model_prob": 0.5, "price": None, "market_prob_novig": None, "edge": None}}}
    C.model_rank([base])
    C.model_rank([med])
    monkeypatch.setattr(decide, "build", lambda lg, now, reader: {"games": [g], "candidates": [base], "candidates_median": [med], "players": {"p1": {}},
                                                                  "research": {"items": [dict(RESEARCH[1], team="AAA")], "errors": [], "counts": {}}, "model_versions": {}}
                        if lg == "nba" else {"games": [], "candidates": [], "candidates_median": [], "players": {}, "research": None, "model_versions": {}})
    seen = {}

    def post(model, body):
        sysmsg = body["systemInstruction"]["parts"][0]["text"]
        pack = json.loads(body["contents"][0]["parts"][0]["text"]) if body["contents"][0]["parts"][0]["text"].startswith("{\"league") else None
        if not pack:
            return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps({"order": ["k1"]})}]}}]}
        o = pack["OPPORTUNITIES"][0]
        tag = "B" if "Evidence categories" in sysmsg else "A" if "deliberately NOT given" in sysmsg else ("C" if o["line"] == 27.0 else "live")
        seen[tag] = o
        e = {"o": o["o"], "decision": "recommend", "side": "over", "quality": "high", "reason": "Minutes up.", "summary": "Coach expects 34 minutes.",
             "evidence_for": [{"text": "Coach expects 34 minutes.", "cites": ["r1"], "category": "minutes_role"},
                              {"text": "Model is confident.", "cites": ["model"], "category": "model"},
                              {"text": "Form is strong.", "cites": ["stats"], "category": "model"}],
             "evidence_against": [], "risks": ["x"]}
        if tag == "B":
            e["strongest_counter"] = {"text": "No credible argument against.", "cites": [], "credible": False}
        return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps({"evaluations": [e]})}]}}]}
    orig = client.generate_json
    monkeypatch.setattr(client, "generate_json", lambda *a, **k: orig(*a, **{**k, "post": post}))
    out = decide.run(("nba",), now=datetime(2026, 11, 30, 16, tzinfo=timezone.utc), store=store, reader=store)
    assert set(seen) == {"live", "A", "B", "C"}
    assert "model_pick" in seen["live"] and "model_pick" not in seen["A"]                          # A: the model's side hidden
    assert seen["A"]["p_over"] == 0.66 and seen["A"]["p_under"] == 0.34                           # ... its numbers are not
    assert seen["C"]["line"] == 27.0 and seen["live"]["line"] == 20.0                             # C: median threshold only in C
    assert out["nba"]["shadows"]["A"]["recommended"] == 1 and out["nba"]["shadows"]["C"]["recommended"] == 1
    assert out["nba"]["shadows"]["B"]["recommended"] == 0                                         # B: model + minutes = 2 categories
    from modelroom.common import ledger
    from modelroom.common.paths import ledger_path
    live_rows = ledger.read_series(ledger_path("gemini_decisions"))
    sh_rows = ledger.read_series(ledger_path("gemini_shadow_decisions"))
    assert all(r["model_version"].startswith("ai-decision") for r in live_rows)
    assert {r["model_version"].split("/")[0] for r in sh_rows} == {"shadow-A-1", "shadow-B-1", "shadow-C-1"}
    assert json.loads(store.get("v1/gemini/nba/slate.json"))["games"]["g1"]["variant"] == "live"  # the site still reads live only
    assert S.SHADOW_WINDOW_H == 8


def test_shadow_comparison_uses_only_games_decided_at_the_same_moment(tmp_path, monkeypatch):
    from modelroom.gemini import shadow_compare as SC
    monkeypatch.setenv("MODELROOM_LEDGER_DIR", str(tmp_path / "ledger"))
    store = LocalStore(tmp_path / "r2")
    from modelroom.common import ledger
    from modelroom.common.paths import ledger_path
    cand = {**_cand(), "line_kind": "model_threshold", "model_pick": "over", "game": "BBB @ AAA"}
    t = "2026-11-30T20:00:00+00:00"
    rows_live, rows_sh = [], []
    for v, ver in SC.VERSIONS.items():
        key = f"k/{v}.json"
        sel = "under" if v == "A" else "over"
        store.put(key, json.dumps({"candidates": [cand], "evaluations": [{"candidate_id": cand["id"], "decision": "recommend", "selection": sel,
                                   "evidence_quality": "medium", "evidence_for": [{"text": "Model is confident.", "cites": ["model"]}], "evidence_against": []}]}).encode())
        run = {"run_at": t, "version": ver, "ai_model": "m", "candidates": [cand], "coverage": {"evaluated": 1},
               "evaluations": [{"candidate_id": cand["id"], "decision": "recommend", "selection": sel, "evidence_quality": "medium"}]}
        rows = decide.game_rows("nba", {"game_id": "g1", "start_time": cand["start_time"], "home": "AAA", "away": "BBB"}, run, key, "s" * 64, set())
        (rows_live if v == "live" else rows_sh).extend(rows)
    ledger.append_daily(ledger_path("gemini_decisions"), datetime(2026, 11, 30, 20, tzinfo=timezone.utc), rows_live)
    ledger.append_daily(ledger_path("gemini_shadow_decisions"), datetime(2026, 11, 30, 20, tzinfo=timezone.utc), rows_sh)
    monkeypatch.setattr(grade, "finals", lambda lg: ({"g1": {"home": 100, "away": 90}}, {("g1", "p1"): {"played": True, "points": 30.0}}))
    out = SC.compare("nba", store)
    assert out["matched_games"] == 1
    v = out["versions"]
    assert v["live"]["record"]["win"] == 1 and v["A"]["record"]["loss"] == 1        # 30 >= 24.5: over wins, under loses
    assert v["A"]["disagrees_with_model"] == 1 and v["A"]["disagreements_record"]["loss"] == 1
    assert v["live"]["by_price"]["model-only"]["graded"] == 1
