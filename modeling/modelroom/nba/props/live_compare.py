"""Live validation (TEST research, Moose 2026-11-28): active 0.2.0 vs shadow 0.2.3b vs the shadow hybrid, graded only
after games finish. Read-only: the ledgers are read, never changed; nothing here is published to users.

  0.2.0 vs 0.2.3b   last pre-game record of each version per player-game (from the same refreshes), players who played,
                    IDENTICAL player-game-market-thresholds: ladder log loss, Brier, calibration (ECE), mean projection
                    error, minutes error, by stat; paired log-loss gain with a 95% interval from resampling whole days
  hybrid            the hybrid shadow ledger: p_original (0.2.0's calibrated grid at K = ceil(median of last 10)) and
                    p_hybrid on the same rows, same metrics and paired interval

Output: preview-ledger/reports/nba_live_compare.json (aggregates only; checked by the privacy guard).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from modelroom.common import ledger
from modelroom.common.paths import ledger_path

from .config import MARKETS

EPS = 1e-6
ACTIVE, SHADOW = "0.2.0", "0.2.3b"


def _ll(p, y):
    p = np.clip(np.asarray(p, float), EPS, 1 - EPS)
    y = np.asarray(y, float)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def ece(p, y, b=10) -> float:
    p, y = np.asarray(p, float), np.asarray(y, float)
    if not len(p):
        return float("nan")
    i = np.clip((p * b).astype(int), 0, b - 1)
    return float(sum((i == k).mean() * abs(p[i == k].mean() - y[i == k].mean()) for k in range(b) if (i == k).any()))


def metrics(p, y) -> dict:
    p, y = np.asarray(p, float), np.asarray(y, float)
    if not len(p):
        return {"n": 0}
    return {"n": int(len(p)), "log_loss": round(float(_ll(p, y).mean()), 5), "brier": round(float(np.mean((p - y) ** 2)), 5),
            "ece": round(ece(p, y), 4), "mean_p": round(float(p.mean()), 4), "hit_rate": round(float(y.mean()), 4)}


def paired(la: np.ndarray, lb: np.ndarray, days: np.ndarray, seed: int = 7) -> dict:
    """mean(la - lb) per row (positive = b better), 95% interval resampling whole days."""
    if not len(la):
        return {"n": 0}
    d = pd.DataFrame({"d": la - lb, "day": days}).groupby("day")["d"].agg(["sum", "count"]).to_numpy()
    rng = np.random.default_rng(seed)
    bs = [(lambda t: t[0] / t[1])(d[rng.integers(0, len(d), len(d))].sum(axis=0)) for _ in range(2000)]
    lo, hi = np.percentile(bs, [2.5, 97.5])
    return {"n": int(len(la)), "days": int(len(d)), "gain": round(float(d[:, 0].sum() / d[:, 1].sum()), 5), "ci95": [round(float(lo), 5), round(float(hi), 5)]}


def _last_pregame(recs: list[dict], version: str) -> pd.DataFrame:
    rows = [{"key": r["game_id"], "game_id": str(r["nba_game_id"]), "player_id": str(r["player_id"]), "generated_at": r["generated_at"],
             "game_start": r["game_start"], "probabilities": r["probabilities"], "proj_min": r.get("projected_minutes")}
            for r in recs if r.get("kind") == "player_props" and r.get("model_version") == version]
    d = pd.DataFrame(rows)
    if d.empty:
        return d
    d = d[pd.to_datetime(d["generated_at"], utc=True) < pd.to_datetime(d["game_start"], utc=True)]
    return d.sort_values("generated_at").groupby("key").tail(1)


def versions_part(recs_a: list[dict], recs_b: list[dict], box: pd.DataFrame, now: datetime) -> dict:
    A, B = _last_pregame(recs_a, ACTIVE), _last_pregame(recs_b, SHADOW)
    if A.empty or B.empty:
        return {"player_games": 0}
    j = A.merge(B, on=["key", "game_id", "player_id"], suffixes=("_a", "_b"))
    j = j[pd.to_datetime(j["game_start_a"], utc=True) < pd.Timestamp(now)]
    bx = box[box["played"].astype(bool)].assign(game_id=lambda x: x["game_id"].astype(str), player_id=lambda x: x["player_id"].astype(str))
    j = j.merge(bx, on=["game_id", "player_id"], how="inner")
    if j.empty:
        return {"player_games": 0}
    j["day"] = pd.to_datetime(j["game_start_a"], utc=True).dt.tz_convert("America/New_York").dt.date.astype(str)
    L, M = [], []
    for r in j.itertuples():
        for mk, m in MARKETS.items():
            pa, pb = r.probabilities_a.get(mk), r.probabilities_b.get(mk)
            if not pa or not pb:
                continue
            y = float(getattr(r, m["stat"]))
            M.append({"market": mk, "day": r.day, "mean_a": pa["mean"], "mean_b": pb["mean"], "actual": y})
            for k, va in pa.items():
                if k in ("mean", "sd") or k not in pb:
                    continue
                vb = pb[k]
                if not (0.02 <= va <= 0.98 or 0.02 <= vb <= 0.98):
                    continue
                L.append({"market": mk, "day": r.day, "pa": float(va), "pb": float(vb), "y": float(y >= float(k))})
    L, M = pd.DataFrame(L), pd.DataFrame(M)
    mins = j.dropna(subset=["proj_min_a", "proj_min_b"])

    def block(l: pd.DataFrame, m: pd.DataFrame) -> dict:
        return {ACTIVE: {**metrics(l["pa"], l["y"]), "mae": round(float((m["mean_a"] - m["actual"]).abs().mean()), 3)},
                SHADOW: {**metrics(l["pb"], l["y"]), "mae": round(float((m["mean_b"] - m["actual"]).abs().mean()), 3)},
                "paired_ll_gain_0.2.0_to_0.2.3b": paired(_ll(l["pa"], l["y"]), _ll(l["pb"], l["y"]), l["day"].to_numpy())}

    out = {"player_games": int(len(j)), "game_days": int(j["day"].nunique()), "first_day": str(j["day"].min()), "last_day": str(j["day"].max()),
           "ladder_points": int(len(L)), "overall": block(L, M),
           "minutes": {"n": int(len(mins)), ACTIVE: {"mae": round(float((mins["proj_min_a"] - mins["minutes"]).abs().mean()), 3), "bias": round(float((mins["proj_min_a"] - mins["minutes"]).mean()), 3)},
                       SHADOW: {"mae": round(float((mins["proj_min_b"] - mins["minutes"]).abs().mean()), 3), "bias": round(float((mins["proj_min_b"] - mins["minutes"]).mean()), 3)}},
           "by_market": {mk: block(L[L["market"] == mk], M[M["market"] == mk]) for mk in MARKETS if (L["market"] == mk).any()}}
    return out


def hybrid_part(recs: list[dict], box: pd.DataFrame, now: datetime) -> dict:
    d = pd.DataFrame([r for r in recs if r.get("model_version") == "hybrid-shadow-1"])
    if d.empty:
        return {"rows": 0}
    d = d[pd.to_datetime(d["generated_at"], utc=True) < pd.to_datetime(d["game_start"], utc=True)]
    d = d.sort_values("generated_at").groupby("game_id").tail(1)              # game_id = "gid|pid|market"
    d = d[pd.to_datetime(d["game_start"], utc=True) < pd.Timestamp(now)]
    bx = box[box["played"].astype(bool)].assign(nba_game_id=lambda x: x["game_id"].astype(str), player_id=lambda x: x["player_id"].astype(str))
    d = d.merge(bx.drop(columns=["game_id"]), on=["nba_game_id", "player_id"], how="inner")
    d = d.dropna(subset=["p_hybrid"])
    if d.empty:
        return {"rows": 0, "note": "no finished games with a hybrid probability yet"}
    d["y"] = [float(getattr(r, MARKETS[r.market]["stat"]) >= r.K) for r in d.itertuples()]
    d["day"] = pd.to_datetime(d["game_start"], utc=True).dt.tz_convert("America/New_York").dt.date.astype(str)

    def block(x):
        return {"original": metrics(x["p_original"], x["y"]), "hybrid": metrics(x["p_hybrid"], x["y"]),
                "paired_ll_gain_original_to_hybrid": paired(_ll(x["p_original"], x["y"]), _ll(x["p_hybrid"], x["y"]), x["day"].to_numpy())}

    return {"rows": int(len(d)), "player_games": int(d[["nba_game_id", "player_id"]].drop_duplicates().shape[0]), "game_days": int(d["day"].nunique()),
            "first_day": str(d["day"].min()), "last_day": str(d["day"].max()), "overall": block(d),
            "by_market": {mk: block(x) for mk, x in d.groupby("market")}}


def run(now: datetime | None = None) -> dict:
    from . import data
    now = now or datetime.now(timezone.utc)
    main = ledger_path("nba_props")
    recs_a = ledger.read(main)
    recs_b = [r for f in sorted(main.parent.glob(f"nba_props_shadow_{SHADOW}_*.jsonl")) for r in ledger.read(f)]
    recs_h = [r for f in sorted(main.parent.glob("nba_props_hybrid_shadow_week_*.jsonl")) for r in ledger.read(f)]
    box = data.load()
    rep = {"generated_at": now.isoformat(timespec="seconds"), "kind": "nba_live_compare",
           "note": "Graded only after games finish; last pre-game record per version; players who played. Shadow only: nothing here is published.",
           "versions": versions_part(recs_a, recs_b, box, now), "hybrid": hybrid_part(recs_h, box, now)}
    f = main.parent / "reports" / "nba_live_compare.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    from modelroom.privacy import assert_public
    assert_public(json.loads(json.dumps(rep, default=str)), f.name)
    f.write_text(json.dumps(rep, indent=2, default=str))
    v, h = rep["versions"], rep["hybrid"]
    return {"file": str(f), "player_games": v.get("player_games"), "hybrid_rows": h.get("rows"),
            "gain_0.2.0_to_0.2.3b": v.get("overall", {}).get("paired_ll_gain_0.2.0_to_0.2.3b"),
            "gain_hybrid": h.get("overall", {}).get("paired_ll_gain_original_to_hybrid")}


if __name__ == "__main__":
    print(json.dumps(run(), default=str))
