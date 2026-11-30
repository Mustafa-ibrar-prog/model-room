"""Daily ledger series (Moose 2026-11-30): the NFL props weekly file passed GitHub's 100 MB limit."""
from datetime import datetime, timezone

from modelroom.archive.ledgers import is_closed
from modelroom.common import ledger as L


def _rec(gid, gen, start="2026-12-06T18:00:00+00:00"):
    return {"game_id": gid, "model_version": "v", "inputs_hash": gid, "params_hash": "p", "generated_at": gen, "game_start": start}


def test_daily_files_join_the_series_and_dedupe(tmp_path):
    base = tmp_path / "nfl_props.jsonl"
    L.append_weekly(base, datetime(2026, 11, 30, 1, tzinfo=timezone.utc), [_rec("a", "2026-11-30T01:00:00+00:00")])
    r = L.append_daily(base, datetime(2026, 11, 30, 15, tzinfo=timezone.utc), [_rec("a", "2026-11-30T01:00:00+00:00"), _rec("b", "2026-11-30T15:00:00+00:00")])
    assert (r.appended, r.skipped_duplicate) == (1, 1)                      # 'a' already in the weekly file
    L.append_daily(base, datetime(2026, 12, 1, 15, tzinfo=timezone.utc), [_rec("c", "2026-12-01T15:00:00+00:00")])
    names = [f.name for f in L.series_files(base)]
    assert names == ["nfl_props_week_2026-W49.jsonl", "nfl_props_day_2026-11-30.jsonl", "nfl_props_day_2026-12-01.jsonl"]
    assert [x["game_id"] for x in L.read_series(base)] == ["a", "b", "c"]
    assert set(L.verify_series(base).values()) == {1}


def test_daily_file_closes_after_its_utc_day():
    now = datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc)
    assert is_closed("nfl_props_day_2026-11-30.jsonl", now)
    assert not is_closed("nfl_props_day_2026-12-01.jsonl", now)
