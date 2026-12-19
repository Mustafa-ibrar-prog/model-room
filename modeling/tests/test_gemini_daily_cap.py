"""Daily cap on official Model Picks (TEST, Moose 2026-12-19): at most 10 per league per Pacific day, chosen in the
existing ranking order, applied to the official public record so grading and Performance follow it. No network."""
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from modelroom.archive.store import ArchiveError, LocalStore
from modelroom.gemini import daily_cap as DC
from modelroom.gemini import decide
from modelroom.gemini.shadow_compare import _ver

AT = datetime(2026, 12, 20, 18, tzinfo=timezone.utc)          # 10:00 PT on Sunday 2026-12-20
DAY = "2026-12-20"
FROM = "2026-12-20"


def cand(cid, league="nba", start="2026-12-21T03:00:00+00:00", gid=None):     # 19:00 PT on 12-20
    return {"id": cid, "league": league, "kind": "prop", "game_id": gid or cid.split("|")[0], "start_time": start, "market": "points",
            "line_kind": "model_threshold", "player": f"P {cid}", "team": "AAA", "game": "BBB @ AAA", "line": 20.0, "model_pick": "over",
            "sides": {"over": {"model_prob": 0.6, "price": None}, "under": {"model_prob": 0.4, "price": None}}}


def ev(cid, sel="over", rank=1):
    return {"candidate_id": cid, "decision": "recommend", "selection": sel, "evidence_quality": "medium", "rank": rank}


def recs_for(ids, **kw):
    return [(cand(i, **kw), ev(i)) for i in ids]


def ai_lines(recs, at=AT - timedelta(hours=1)):
    """The AI's own public 'recommend' line for each (as decide.game_rows writes it)."""
    return [decide._row(c["league"], at.isoformat(timespec="seconds"), "m", c, "recommend", e["selection"], "medium", "k", "s", e) for c, e in recs]


def apply(rows, recs, order, at=AT, cap_from=FROM, n=10):
    sel = DC.select(rows, recs, order, at, cap_from, n)
    new = [DC.line(c, e, d, k, at, {"private_key": "k", "private_sha256": "s"}, "rank-model", n) for c, e, d, k in sel["lines"]]
    return sel, rows + new


def official_by_day(rows):
    off = decide.official(rows)
    return Counter((r["league"], DC.pt_date(r["game_start"])) for r in off.values() if r["decision"] == "recommend")


def test_nba_only_day_keeps_the_top_10_in_ranking_order():
    ids = [f"n{i}|p|points" for i in range(14)]
    recs = recs_for(ids)
    order = list(reversed(ids))                                   # the ranking, not the slate order, decides
    sel, rows = apply(ai_lines(recs), recs, order)
    assert sel["selected"] == order[:10] and sel["capped"] == order[10:]
    assert [d for _, _, d, _ in sel["lines"]] == ["capped"] * 4
    assert official_by_day(rows) == {("nba", DAY): 10}
    assert sel["days"] == {f"nba|{DAY}": {"locked": 0, "selected": 10, "capped": 4}}


def test_nfl_only_day():
    ids = [f"f{i}|p|points" for i in range(12)]
    recs = recs_for(ids, league="nfl")
    sel, rows = apply(ai_lines(recs), recs, ids)
    assert sel["selected"] == ids[:10] and official_by_day(rows) == {("nfl", DAY): 10}


def test_both_leagues_are_capped_separately_and_never_fill_each_other():
    nba = [f"n{i}|p|points" for i in range(13)]
    nfl = [f"f{i}|p|points" for i in range(3)]
    recs = recs_for(nba) + recs_for(nfl, league="nfl")
    order = [x for pair in zip(nba, nfl + [None] * 10) for x in pair if x]       # interleaved across leagues
    sel, rows = apply(ai_lines(recs), recs, order)
    assert official_by_day(rows) == {("nba", DAY): 10, ("nfl", DAY): 3}           # NFL's 7 spare slots stay empty
    assert set(sel["capped"]) == set(nba[10:])


def test_fewer_than_10_publishes_them_all_and_writes_nothing():
    recs = recs_for([f"n{i}|p|points" for i in range(6)])
    sel, rows = apply(ai_lines(recs), recs, [])
    assert len(sel["selected"]) == 6 and sel["capped"] == [] and sel["lines"] == []
    assert official_by_day(rows) == {("nba", DAY): 6}


def test_no_league_day_ever_exceeds_10_over_many_refreshes():
    ids = [f"n{i}|p|points" for i in range(30)]
    recs = recs_for(ids)
    rows = ai_lines(recs)
    for k in range(6):                                             # the ranking reshuffles every refresh
        order = ids[k:] + ids[:k]
        _, rows = apply(rows, recs, order, at=AT + timedelta(minutes=15 * k))
        assert official_by_day(rows)[("nba", DAY)] == 10


def test_picks_from_games_already_started_are_locked_and_take_slots_first():
    early = recs_for([f"e{i}|p|points" for i in range(4)], start="2026-12-20T17:00:00+00:00")      # 09:00 PT, started
    late = recs_for([f"l{i}|p|points" for i in range(9)])
    rows = ai_lines(early, at=AT - timedelta(hours=3)) + ai_lines(late)
    sel, rows = apply(rows, late, [c["id"] for c, _ in late])
    assert sel["days"][f"nba|{DAY}"] == {"locked": 4, "selected": 6, "capped": 3}
    assert official_by_day(rows) == {("nba", DAY): 10}
    assert all(c["game_id"].startswith("l") for c, _, _, _ in sel["lines"])       # nothing written for a started game


def test_a_day_already_full_caps_every_new_pick():
    early = recs_for([f"e{i}|p|points" for i in range(10)], start="2026-12-20T17:00:00+00:00")
    late = recs_for(["l0|p|points"])
    sel, rows = apply(ai_lines(early, at=AT - timedelta(hours=3)) + ai_lines(late), late, ["l0|p|points"])
    assert sel["capped"] == ["l0|p|points"] and official_by_day(rows) == {("nba", DAY): 10}


def test_unranked_picks_go_after_ranked_ones_by_start_time():
    ranked = recs_for([f"r{i}|p|points" for i in range(8)])
    later = recs_for(["u_late|p|points"], start="2026-12-21T05:00:00+00:00")
    sooner = recs_for(["u_soon|p|points"], start="2026-12-21T02:00:00+00:00")
    third = recs_for(["u_last|p|points"], start="2026-12-21T06:00:00+00:00")
    recs = later + ranked + third + sooner
    sel, _ = apply(ai_lines(recs), recs, [c["id"] for c, _ in ranked])
    assert sel["selected"] == [c["id"] for c, _ in ranked] + ["u_soon|p|points", "u_late|p|points"]
    assert sel["capped"] == ["u_last|p|points"]


def test_a_capped_pick_that_moves_back_into_the_top_10_is_recommended_again_and_lines_are_only_written_on_change():
    ids = [f"n{i}|p|points" for i in range(11)]
    recs = recs_for(ids)
    sel, rows = apply(ai_lines(recs), recs, ids)
    assert sel["capped"] == ["n10|p|points"]
    sel2, rows2 = apply(rows, recs, ids, at=AT + timedelta(minutes=15))           # same ranking: nothing new
    assert sel2["lines"] == [] and rows2 == rows
    order = ["n10|p|points"] + ids[:10]                                             # n10 moves up, n9 drops out
    sel3, rows3 = apply(rows2, recs, order, at=AT + timedelta(minutes=30))
    assert sorted((c["id"], d) for c, _, d, _ in sel3["lines"]) == [("n10|p|points", "recommend"), ("n9|p|points", "capped")]
    off = decide.official(rows3)
    assert off["n10|p|points"]["decision"] == "recommend" and off["n9|p|points"]["decision"] == "capped"
    assert official_by_day(rows3) == {("nba", DAY): 10}


def test_days_before_the_start_date_and_games_already_started_are_never_touched():
    today = recs_for([f"t{i}|p|points" for i in range(15)])
    sel, rows = apply(ai_lines(today), today, [], cap_from="2026-12-21")
    assert sel["lines"] == [] and len(sel["selected"]) == 15                         # rollout day: unchanged
    tomorrow = recs_for([f"m{i}|p|points" for i in range(12)], start="2026-12-22T03:00:00+00:00")
    sel, rows = apply(rows + ai_lines(tomorrow), today + tomorrow, [], cap_from="2026-12-21")
    assert official_by_day(rows) == {("nba", DAY): 15, ("nba", "2026-12-21"): 10}


def test_each_day_in_the_window_is_capped_on_its_own():
    d1 = recs_for([f"a{i}|p|points" for i in range(12)])
    d2 = recs_for([f"b{i}|p|points" for i in range(12)], start="2026-12-22T03:00:00+00:00")
    sel, rows = apply(ai_lines(d1 + d2), d1 + d2, [])
    assert official_by_day(rows) == {("nba", DAY): 10, ("nba", "2026-12-21"): 10}


def test_public_cap_lines_hold_no_line_price_or_text_and_are_not_an_ai_version():
    recs = recs_for([f"n{i}|p|points" for i in range(11)])
    _, rows = apply(ai_lines(recs), recs, [])
    cap = [r for r in rows if r["decision"] == "capped"]
    assert len(cap) == 1 and cap[0]["model_version"] == "daily-cap-1/rank-model" and cap[0]["day_rank"] == 11
    assert "line" not in cap[0] and "price" not in json.dumps(cap[0]) and _ver(cap[0]) is None        # shadow comparison ignores it


def test_start_date_is_tomorrow_pacific_written_once(tmp_path, monkeypatch):
    monkeypatch.delenv("MODELROOM_AI_DAILY_PICKS_FROM", raising=False)
    store = LocalStore(tmp_path / "r2")
    assert DC.start_date(store, store, datetime(2026, 12, 20, 7, tzinfo=timezone.utc), write=True) == "2026-12-20"   # 23:00 PT 12-19
    assert DC.start_date(store, store, datetime(2026, 12, 25, tzinfo=timezone.utc), write=True) == "2026-12-20"      # never moves
    with pytest.raises(ArchiveError):
        store.put_once(DC.START_KEY, b"{}")
    monkeypatch.setenv("MODELROOM_AI_DAILY_PICKS_FROM", "2027-01-01")
    assert DC.start_date(store, store, AT, write=True) == "2027-01-01"


def test_start_date_read_errors_stop_rather_than_restart_the_clock(monkeypatch):
    monkeypatch.delenv("MODELROOM_AI_DAILY_PICKS_FROM", raising=False)

    class Broken:
        def get(self, key):
            raise ArchiveError("connection reset")
    with pytest.raises(ArchiveError):
        DC.start_date(Broken(), None, AT, write=True)


def test_end_to_end_ledger_ranking_and_grading_set(tmp_path, monkeypatch):
    monkeypatch.setenv("MODELROOM_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("MODELROOM_AI_DAILY_PICKS_FROM", FROM)
    monkeypatch.setattr(decide.client, "log", lambda *a, **k: None)
    from modelroom.common import ledger
    from modelroom.common.paths import ledger_path
    store = LocalStore(tmp_path / "r2")
    ids = [f"g{i}|p|points" for i in range(12)]
    recs = recs_for(ids)
    ledger.append_daily(ledger_path("gemini_decisions"), AT, ai_lines(recs))
    slate = {"games": {c["game_id"]: {"candidates": [c], "evaluations": [e], "private_key": f"run/{c['game_id']}", "private_sha256": "x"} for c, e in recs}}
    store.put("v1/gemini/ranking.json", json.dumps({"updated_at": "t", "order": ids, "status": "ok", "ai_model": "rank-model"}).encode())
    out = {"_nba_slate": slate, "_nfl_slate": {"games": {}}}
    res = decide.apply_daily_cap(out, AT, store, store, True, at=AT)
    assert (res["selected"], res["capped"], res["public_lines"]) == (10, 2, 2)
    rk = json.loads(store.get("v1/gemini/ranking.json"))
    assert rk["order"] == ids and rk["selected"] == ids[:10] and rk["capped"] == ids[10:]
    assert rk["daily_cap"]["from"] == FROM and rk["daily_cap"]["per_league_day"] == 10
    rows = ledger.read_series(ledger_path("gemini_decisions"))
    assert official_by_day(rows) == {("nba", DAY): 10}
    capped = [r for r in rows if r["decision"] == "capped"]
    assert {r["private_key"] for r in capped} == {"run/g10", "run/g11"}            # traceable to the AI run
    again = decide.apply_daily_cap(out, AT, store, store, True, at=AT + timedelta(minutes=15))
    assert again["public_lines"] == 0                                               # idempotent between refreshes
    # grading reads official(): exactly the capped set is graded
    off = decide.official(ledger.read_series(ledger_path("gemini_decisions")))
    assert sorted(cid for cid, r in off.items() if r["decision"] == "recommend") == sorted(ids[:10])
