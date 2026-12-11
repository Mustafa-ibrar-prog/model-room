import json
from datetime import datetime, timezone

import pytest

from modelroom import refresh_plan as R
from modelroom.common import oddsmath as O
from modelroom.history import market_picks


def test_prices_and_fair_odds():
    assert O.implied(-110) == pytest.approx(110 / 210)
    assert O.implied(150) == pytest.approx(0.4)
    assert O.devig(-110, -110) == pytest.approx((0.5, 0.5))
    assert O.fair_american(0.6) == -150 and O.fair_american(0.4) == 150
    assert O.ev(0.55, 0.0, -110) == pytest.approx(0.55 * 100 / 110 - 0.45)
    assert O.ev(0.5, 0.1, 100) == pytest.approx(0.5 - 0.4)  # push returns the stake


def test_whole_number_lines_push():
    p = O.over_probs(45, 13, 45)
    assert p["push"] > 0 and sum(p.values()) == pytest.approx(1)
    assert O.over_probs(45, 13, 45.5)["push"] == 0
    c = O.cover_probs(3.0, 13, -3.0)  # model margin exactly the line
    assert c["home"] == pytest.approx(c["away"]) and c["push"] > 0


def test_ladder_probs_need_the_thresholds():
    g = {"2": 0.7, "3": 0.5, "4": 0.3}
    assert O.ladder_probs(g, 2.5) == {"over": 0.5, "push": 0.0, "under": 0.5}
    assert O.ladder_probs(g, 3) == pytest.approx({"over": 0.3, "push": 0.2, "under": 0.5})
    assert O.ladder_probs(g, 7.5) is None  # never extrapolated


def test_market_picks_grade_against_the_line():
    pre = {"pred_margin": 6.0, "pred_total": 40.0}
    m = {"spread": -3.0, "total": 46.5, "sources": ["nflverse"], "captured_at": None}
    out = market_picks(pre, m, {"home": 20, "away": 17}, (13.0, 13.0))
    assert out["spread"]["pick"] == "home" and out["spread"]["result"] == "push"
    assert out["total"]["pick"] == "under" and out["total"]["result"] == "win"
    assert out["implied_scores"] == {"home": 24.8, "away": 21.8}
    assert market_picks(pre, m, None, (13.0, 13.0))["spread"]["result"] is None  # not final: ungraded


def test_refresh_slots_and_no_duplicates(tmp_path, monkeypatch):
    pub = tmp_path / "published"
    pub.mkdir()
    (pub / "nfl.json").write_text(json.dumps({"upcoming": [{"start_time": "2026-11-08T18:00:00+00:00", "status": "scheduled"}]}))
    monkeypatch.setattr(R, "PUBLISHED", pub)
    monkeypatch.setattr(R, "LOG", tmp_path / "log.jsonl")
    t = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)  # noqa: E731
    R.record(["lines:2026-11-08", "linesretry:2026-11-08"], "success")          # player-points slots: own test below
    assert [s["kind"] for s in R.due(t("2026-11-08T16:35:00"))] == ["morning", "inactives"]  # 1:00 PM ET kickoff − 85 min
    assert [s["kind"] for s in R.due(t("2026-11-08T17:35:00"))] == ["morning", "pregame"]
    assert [s["kind"] for s in R.due(t("2026-11-08T15:10:00"))] == ["morning"]     # 7:10 AM PT
    R.record(["morning:2026-11-08"], "failed")
    assert R.due(t("2026-11-08T15:20:00"))                                          # failed → retried
    R.record(["morning:2026-11-08"], "success")
    assert not R.due(t("2026-11-08T15:30:00"))                                      # done → never twice
    assert not R.due(t("2026-11-08T18:30:00"))                                      # game started: window closed
    assert [s["kind"] for s in R.due(t("2026-11-09T00:05:00"))] == ["afternoon"]   # 4:05 PM PT, its own slot


def test_failed_runs_are_retried_reported_and_missed(tmp_path, monkeypatch):
    pub = tmp_path / "published"
    pub.mkdir()
    monkeypatch.setattr(R, "PUBLISHED", pub)
    monkeypatch.setattr(R, "LOG", tmp_path / "log.jsonl")
    t = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)  # noqa: E731
    R.record(["gamelines:2026-11-08"], "success", "schedule run 0", t("2026-11-08T20:02:00"))
    R.record(["midday:2026-11-08"], "failed", "schedule run 1", t("2026-11-08T20:35:00"))
    assert [s["id"] for s in R.due(t("2026-11-08T20:45:00"))] == ["midday:2026-11-08"]   # retried while the window is open
    assert R.pending(["midday:2026-11-08", "morning:2026-11-08"]) == ["midday:2026-11-08", "morning:2026-11-08"]
    R.record(["midday:2026-11-08"], "success", "schedule run 2", t("2026-11-08T20:50:00"))
    assert R.pending(["midday:2026-11-08"]) == []                # a queued duplicate run sees it's done
    st = R.status(t("2026-11-09T01:00:00"))                      # 5 PM PT: morning window long closed, never ran
    assert "morning:2026-11-08" in st["missed"] and "midday:2026-11-08" not in st["missed"]
    assert st["recent_failures"][-1]["note"] == "schedule run 1" and st["last_success_by_kind"]["midday"]["note"] == "schedule run 2"


def test_new_slots_start_on_nov_26():
    t = datetime(2026, 11, 25, 22, 50, tzinfo=timezone.utc)                      # 2:50 PM PT on the change day
    assert not [s for s in R.all_slots(t) if s["kind"] in R.NEW_KINDS and s["id"].endswith("2026-11-25")]
    assert "gamelines:2026-11-26" in {s["id"] for s in R.all_slots(t)}


def test_new_daily_slots_and_daylight_saving(tmp_path, monkeypatch):
    """2026-11-25: 5:30 AM player points, 9:30 AM retry, game lines alone at exactly 12:00, full refresh at 12:30."""
    pub = tmp_path / "published"
    pub.mkdir()
    monkeypatch.setattr(R, "PUBLISHED", pub)
    monkeypatch.setattr(R, "LOG", tmp_path / "log.jsonl")
    t = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)  # noqa: E731
    assert [s["kind"] for s in R.due(t("2026-11-26T13:31:00"))] == ["lines"]            # 5:31 AM PST
    assert not R.due(t("2026-11-26T13:29:00"))                                           # 5:29 AM: nothing yet
    R.record(["lines:2026-11-26"], "success")
    R.record(["morning:2026-11-26"], "success")
    assert [s["kind"] for s in R.due(t("2026-11-26T17:31:00"))] == ["linesretry"]       # 9:31 AM
    R.record(["linesretry:2026-11-26"], "success")
    assert [s["kind"] for s in R.due(t("2026-11-26T20:01:00"))] == ["gamelines"]        # 12:01 PM: game lines only
    R.record(["gamelines:2026-11-26"], "success")
    assert not R.due(t("2026-11-26T20:29:00"))
    assert [s["kind"] for s in R.due(t("2026-11-26T20:31:00"))] == ["midday"]           # 12:31 PM full refresh
    R.record(["midday:2026-11-26"], "success")
    assert [s["kind"] for s in R.due(t("2026-11-27T00:01:00"))] == ["afternoon"]        # 4:01 PM


def test_three_full_refreshes_from_nov_28_with_daylight_saving(tmp_path, monkeypatch):
    """Moose 2026-11-27: from Nov 28 no 5:30 / 9:30 light slots; full refreshes at 7:00, 12:30 and 4:00 PT (game lines
    alone at 12:00), at the right UTC time in both standard and daylight time."""
    pub = tmp_path / "published"
    pub.mkdir()
    monkeypatch.setattr(R, "PUBLISHED", pub)
    monkeypatch.setattr(R, "LOG", tmp_path / "log.jsonl")
    t = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)  # noqa: E731
    kinds = {s["id"] for s in R.all_slots(t("2026-11-28T20:00:00"))}
    assert "lines:2026-11-28" not in kinds and "linesretry:2026-11-28" not in kinds
    assert {"morning:2026-11-28", "midday:2026-11-28", "afternoon:2026-11-28", "gamelines:2026-11-28"} <= kinds
    assert not R.due(t("2026-11-28T13:31:00"))                                            # 5:31 AM PST: nothing now
    assert [s["kind"] for s in R.due(t("2026-11-28T15:01:00"))] == ["morning"]            # 7:01 AM PST
    assert [s["kind"] for s in R.due(t("2027-06-02T14:01:00"))] == ["morning"]            # 7:01 AM PDT
    assert [s["kind"] for s in R.due(t("2027-06-02T19:31:00"))] == ["gamelines", "midday"]  # 12:31 PM PDT (noon lines not yet logged)
    assert [s["kind"] for s in R.due(t("2027-06-02T23:01:00"))] == ["afternoon"]          # 4:01 PM PDT


def test_pregame_slots_that_never_started_are_missed(tmp_path, monkeypatch):
    pub = tmp_path / "published"
    pub.mkdir()
    (pub / "nba.json").write_text(json.dumps({"upcoming": [], "recent": [{"start_time": "2026-11-05T00:00:00+00:00"}, {"start_time": "2026-11-05T02:00:00+00:00"}]}))
    (pub / "nfl.json").write_text(json.dumps({"upcoming": [], "recent": [{"start_time": "2026-11-06T01:15:00+00:00"}]}))
    monkeypatch.setattr(R, "PUBLISHED", pub)
    monkeypatch.setattr(R, "LOG", tmp_path / "log.jsonl")
    t = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)  # noqa: E731
    R.record(["pregame:nba:2026-11-05T02:00:00+00:00"], "success", None, t("2026-11-05T01:44:00"))
    m = R.status(t("2026-11-06T03:00:00"))["missed"]
    assert "pregame:nba:2026-11-05T00:00:00+00:00" in m                 # never attempted: still missed
    assert "pregame:nba:2026-11-05T02:00:00+00:00" not in m             # ran
    assert {"inactives:nfl:2026-11-06T01:15:00+00:00", "pregame:nfl:2026-11-06T01:15:00+00:00"} <= set(m)



def test_retired_slots_are_never_missed_and_never_listed(tmp_path, monkeypatch):
    """2026-12-11: status() used the slot table without the retirement rule, so 5:30 / 9:30 AM slots retired on
    Nov 28 were reported as missed every day, and the published schedule text still listed them."""
    pub = tmp_path / "published"
    pub.mkdir()
    monkeypatch.setattr(R, "PUBLISHED", pub)
    monkeypatch.setattr(R, "LOG", tmp_path / "log.jsonl")
    t = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)  # noqa: E731
    for k in ("morning", "gamelines", "midday", "afternoon"):
        for d in ("2026-12-10", "2026-12-11"):
            R.record([f"{k}:{d}"], "success", None, t("2026-12-10T00:00:00"))
    st = R.status(t("2026-12-12T03:30:00"))                                # 7:30 PM PT Dec 11
    assert st["missed"] == []
    assert "5:30" not in st["schedule"] and "9:30" not in st["schedule"] and "player-points retry" not in st["schedule"]
    assert "every game − 60 min" in st["schedule"] and "12:30 PM full refresh" in st["schedule"]


def test_pregame_slot_opens_60_minutes_before_the_start(tmp_path, monkeypatch):
    pub = tmp_path / "published"
    pub.mkdir()
    (pub / "nba.json").write_text(json.dumps({"upcoming": [{"start_time": "2026-12-12T03:00:00+00:00", "status": "scheduled"}]}))
    monkeypatch.setattr(R, "PUBLISHED", pub)
    monkeypatch.setattr(R, "LOG", tmp_path / "log.jsonl")
    t = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)  # noqa: E731
    R.record(["afternoon:2026-12-11"], "success", None, t("2026-12-12T00:20:00"))
    assert not [s for s in R.due(t("2026-12-12T01:59:00")) if s["kind"] == "pregame"]          # 61 min before: not yet
    assert [s["id"] for s in R.due(t("2026-12-12T02:00:00")) if s["kind"] == "pregame"] == ["pregame:nba:2026-12-12T03:00:00+00:00"]
    assert not [s for s in R.due(t("2026-12-12T03:00:00")) if s["kind"] == "pregame"]          # started: window closed
    # Same slot id as under − 30: a slot that already succeeded is never run again after the change.
    R.record(["pregame:nba:2026-12-12T03:00:00+00:00"], "success", None, t("2026-12-12T02:20:00"))
    assert not R.due(t("2026-12-12T02:30:00"))


def test_expected_success_since_follows_the_full_refreshes():
    t = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)  # noqa: E731
    assert R.expected_success_since(t("2026-12-11T10:00:00")) == t("2026-12-11T00:00:00")   # 2 AM PST → yesterday 4 PM
    assert R.expected_success_since(t("2026-12-11T18:01:00")) == t("2026-12-11T15:00:00")   # 10:01 AM → today 7 AM
    assert R.expected_success_since(t("2026-12-11T23:31:00")) == t("2026-12-11T20:30:00")   # 3:31 PM → 12:30 PM (not 12:00 lines)
    assert R.expected_success_since(t("2027-06-02T17:01:00")) == t("2027-06-02T14:00:00")   # PDT
