"""Live validation grader (TEST research): pre-game records only, finished games only, paired rows."""
from datetime import datetime, timezone

import pandas as pd

from modelroom.nba.props import live_compare as LC


def _rec(v, gen, start, p10, mean=12.0, pid="7", gid="g1"):
    return {"kind": "player_props", "model_version": v, "game_id": f"{gid}|{pid}", "nba_game_id": gid, "player_id": pid, "generated_at": gen,
            "game_start": start, "projected_minutes": 30.0, "probabilities": {"points": {"10": p10, "mean": mean, "sd": 5}}}


def test_only_last_pregame_record_and_finished_games_count():
    a = [_rec("0.2.0", "2026-11-20T10:00:00+00:00", "2026-11-21T00:00:00+00:00", 0.5),
         _rec("0.2.0", "2026-11-21T01:00:00+00:00", "2026-11-21T00:00:00+00:00", 0.99)]          # after tip: ignored
    b = [_rec("0.2.3b", "2026-11-20T10:00:00+00:00", "2026-11-21T00:00:00+00:00", 0.7)]
    box = pd.DataFrame({"game_id": ["g1"], "player_id": ["7"], "played": [True], "pts": [14.0], "minutes": [31.0]})
    out = LC.versions_part(a, b, box, datetime(2026, 11, 22, tzinfo=timezone.utc))
    assert out["player_games"] == 1 and out["ladder_points"] == 1
    assert out["overall"]["0.2.0"]["mean_p"] == 0.5 and out["overall"]["0.2.3b"]["mean_p"] == 0.7
    assert out["overall"]["paired_ll_gain_0.2.0_to_0.2.3b"]["gain"] > 0           # y = 1, 0.7 beats 0.5
    early = LC.versions_part(a, b, box, datetime(2026, 11, 20, 12, tzinfo=timezone.utc))
    assert early["player_games"] == 0                                               # not finished yet


def test_hybrid_graded_on_its_own_threshold():
    recs = [{"model_version": "hybrid-shadow-1", "game_id": "g1|7|points", "nba_game_id": "g1", "player_id": "7", "market": "points", "K": 15.0,
             "generated_at": "2026-11-20T10:00:00+00:00", "game_start": "2026-11-21T00:00:00+00:00", "p_original": 0.4, "p_hybrid": 0.3}]
    box = pd.DataFrame({"game_id": ["g1"], "player_id": ["7"], "played": [True], "pts": [14.0]})
    out = LC.hybrid_part(recs, box, datetime(2026, 11, 22, tzinfo=timezone.utc))
    assert out["rows"] == 1 and out["overall"]["hybrid"]["hit_rate"] == 0.0
    assert out["overall"]["paired_ll_gain_original_to_hybrid"]["gain"] > 0
