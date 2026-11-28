"""NBA props validation studies on saved replay rows (TEST research, Moose 2026-11-28). Read-only; nothing activated.

Input: the research replay rows (injury_eval --rows): per player-game, stat and version (0.2.0, 0.2.3b, 0.2.3b-nofeed),
the calibrated ladder P(stat >= t) and outcomes, P(stat >= K) at K = ceil(median of last 10) with its outcome, minutes,
injury context, and the pre-game evidence numbers (computed from games before the day only).

  hybrid       pooled vs per-stat adjustments; recent-hit-rate weighting (raw, shrunk, capped); stricter validation
               (season holdout with frozen coefficients, 30-day embargo, rolling window); hybrid on top of 0.2.3b
  calibration  0.2.3b vs 0.2.0: reliability and over-bias by stat, role, teammates out, own status, replacement
               players; chronological recalibration (per-stat Platt, per-stat x situation Platt) and whether the
               log-loss gain over 0.2.0 survives

Every fitted thing is fitted on EARLIER months only and scored on later months.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import hybrid_eval as H

EPS = 1e-6
FEATURES = H.FEATURES


def lg(p):
    return H.logit(p)


def llv(p, y):
    p = np.clip(np.asarray(p, float), EPS, 1 - EPS)
    y = np.asarray(y, float)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def ece(p, y, b=10):
    p, y = np.asarray(p, float), np.asarray(y, float)
    if not len(p):
        return float("nan")
    i = np.clip((p * b).astype(int), 0, b - 1)
    return float(sum((i == k).mean() * abs(p[i == k].mean() - y[i == k].mean()) for k in range(b) if (i == k).any()))


def met(p, y) -> dict:
    p, y = np.asarray(p, float), np.asarray(y, float)
    return {"n": int(len(p)), "log_loss": round(float(llv(p, y).mean()), 5), "brier": round(float(np.mean((p - y) ** 2)), 5),
            "ece": round(ece(p, y), 4), "mean_p": round(float(p.mean()), 4), "hit_rate": round(float(y.mean()), 4),
            "over_bias_pts": round(float((p.mean() - y.mean()) * 100), 2)}


def gain(pa, pb, y, days, seed=7, B=1000) -> dict:
    """mean log loss a - b (positive = b better), 95% interval resampling whole days."""
    d = pd.DataFrame({"d": llv(pa, y) - llv(pb, y), "day": np.asarray(days)}).groupby("day")["d"].agg(["sum", "count"]).to_numpy()
    if not len(d):
        return {"n": 0}
    rng = np.random.default_rng(seed)
    bs = [(lambda t: t[0] / t[1])(d[rng.integers(0, len(d), len(d))].sum(axis=0)) for _ in range(B)]
    lo, hi = np.percentile(bs, [2.5, 97.5])
    return {"n": int(np.asarray(y).size), "days": int(len(d)), "gain": round(float(d[:, 0].sum() / d[:, 1].sum()), 5),
            "ci95": [round(float(lo), 5), round(float(hi), 5)]}


# ------------------------------------------------------------------------------------------------ hybrid
def line_rows(R: pd.DataFrame, version: str) -> pd.DataFrame:
    X = R[(R["version"] == version)].dropna(subset=["p_over", "y_over", "r10"]).copy()
    X = X[(X["p_over"] >= 0.03) & (X["p_over"] <= 0.97)]
    X["p"] = X["p_over"].astype(float)
    X["y"] = X["y_over"].astype(float)
    X["form10"] = X["r10"] - X["p"]
    X["month"] = X["date"].str[:7]
    return X.sort_values("date").reset_index(drop=True)


def form_variants(X: pd.DataFrame) -> dict[str, pd.Series]:
    """Ways to use the recent hit rate: raw, shrunk toward the model (as if a 10-game sample were worth a+10 games),
    and capped."""
    r10 = X["r10"]
    out = {"raw": r10 - X["p"]}
    for a in (10, 30):
        out[f"shrunk{a}"] = (r10 * 10 + X["p"] * a) / (10 + a) - X["p"]
    out["capped"] = (r10 - X["p"]).clip(-0.25, 0.25)
    return out


def walk(X: pd.DataFrame, feats: list[str], by_market: bool = False, warm_days: int = 75, embargo_days: int = 0,
         window_days: int | None = None) -> pd.Series:
    """Monthly refit on rows dated before (month start - embargo), optionally only the last window_days; predicts the month."""
    first = pd.Timestamp(X["date"].min()) + pd.Timedelta(days=warm_days)
    ph = pd.Series(np.nan, index=X.index)
    groups = [(mk, X["market"] == mk) for mk in X["market"].unique()] if by_market else [(None, pd.Series(True, index=X.index))]
    for mo in sorted(X["month"].unique()):
        start = pd.Timestamp(mo + "-01")
        if start < first:
            continue
        cut = (start - pd.Timedelta(days=embargo_days)).strftime("%Y-%m-%d")
        lo = (start - pd.Timedelta(days=embargo_days + window_days)).strftime("%Y-%m-%d") if window_days else "0000"
        te_m = X["month"] == mo
        for _, gm in groups:
            tr = X[gm & (X["date"] < cut) & (X["date"] >= lo)]
            te = gm & te_m
            if len(tr) < (800 if by_market else 2000) or not te.any():
                continue
            b = H.fit(tr[feats].to_numpy(), lg(tr["p"]), tr["y"].to_numpy())
            ph[te] = H.adjust(X.loc[te, "p"].to_numpy(), X.loc[te, feats].to_numpy(), b)
    return ph


def score(X: pd.DataFrame, ph: pd.Series) -> dict:
    T = X.assign(ph=ph).dropna(subset=["ph"])
    if T.empty:
        return {"n": 0}
    return {"original": met(T["p"], T["y"]), "hybrid": met(T["ph"], T["y"]), "ll_gain": gain(T["p"], T["ph"], T["y"], T["date"]),
            "by_market": {mk: {"original": met(g["p"], g["y"]), "hybrid": met(g["ph"], g["y"]), "ll_gain": gain(g["p"], g["ph"], g["y"], g["date"])}
                          for mk, g in T.groupby("market")}}


def frozen(X: pd.DataFrame, feats: list[str], train_seasons: list[int], test_seasons: list[int], by_market: bool) -> dict:
    tr, te = X[X["season"].isin(train_seasons)], X[X["season"].isin(test_seasons)]
    ph = pd.Series(np.nan, index=X.index)
    coefs = {}
    for mk in (te["market"].unique() if by_market else [None]):
        a = tr if mk is None else tr[tr["market"] == mk]
        t = te.index if mk is None else te.index[te["market"] == mk]
        b = H.fit(a[feats].to_numpy(), lg(a["p"]), a["y"].to_numpy())
        coefs[mk or "all"] = dict(zip(feats, [round(float(v), 4) for v in b]))
        ph[t] = H.adjust(X.loc[t, "p"].to_numpy(), X.loc[t, feats].to_numpy(), b)
    return {"train": train_seasons, "test": test_seasons, "coefficients": coefs, **score(X.loc[te.index], ph.loc[te.index])}


def form_calibration(X: pd.DataFrame, ph: pd.Series) -> list[dict]:
    """Over- or under-reaction to the recent hit rate: by bins of (last-10 hit rate - model chance), the actual hit rate
    against the original and the hybrid probability. If the hybrid overshoots, its error flips sign at the extremes."""
    T = X.assign(ph=ph).dropna(subset=["ph"])
    bins = [-1, -0.4, -0.25, -0.1, 0.1, 0.25, 0.4, 1]
    out = []
    for iv, g in T.groupby(pd.cut(T["form10"], bins), observed=True):
        out.append({"form_gap": str(iv), "n": int(len(g)), "hit_rate": round(float(g["y"].mean()), 4), "original": round(float(g["p"].mean()), 4),
                    "hybrid": round(float(g["ph"].mean()), 4)})
    return out


def hybrid_study(R: pd.DataFrame) -> dict:
    out = {}
    for base in ("0.2.0", "0.2.3b"):
        X = line_rows(R, base)
        if X.empty:
            continue
        s = {"rows": int(len(X)), "seasons": sorted(int(v) for v in X["season"].unique())}
        ph_pool = walk(X, FEATURES)
        s["pooled"] = score(X, ph_pool)
        s["per_stat"] = score(X, walk(X, FEATURES, by_market=True))
        s["per_stat_no_form"] = score(X, walk(X, [f for f in FEATURES if f not in ("form10", "form5")], by_market=True))
        s["form_only_per_stat"] = score(X, walk(X, ["form10"], by_market=True))
        # recent hit rate: how strongly to use it
        fv = form_variants(X)
        s["form_variants"] = {}
        for name, col in fv.items():
            Xv = X.assign(form10=col)
            s["form_variants"][name] = {"ll_gain": score(Xv, walk(Xv, ["form10"])).get("ll_gain")}
        s["form_calibration_pooled"] = form_calibration(X, ph_pool)
        # stricter validation
        strict = {}
        strict["embargo_30d"] = score(X, walk(X, FEATURES, by_market=True, embargo_days=30)).get("ll_gain")
        strict["rolling_180d"] = score(X, walk(X, FEATURES, by_market=True, window_days=180)).get("ll_gain")
        seasons = s["seasons"]
        if len(seasons) >= 2:
            strict["frozen_first_season"] = frozen(X, FEATURES, seasons[:1], seasons[1:], by_market=True)
        if len(seasons) >= 3:
            strict["frozen_two_seasons"] = frozen(X, FEATURES, seasons[:2], seasons[2:], by_market=True)
        s["strict"] = strict
        # coefficients by stat on all rows (for reading, not for use)
        s["coefficients_by_stat_all_rows"] = {mk: dict(zip(FEATURES, [round(float(v), 4) for v in H.fit(g[FEATURES].to_numpy(), lg(g["p"]), g["y"].to_numpy())]))
                                              for mk, g in X.groupby("market")}
        out[base] = s
    # steals / blocks diagnostics on the active base
    X = line_rows(R, "0.2.0")
    if not X.empty:
        d = {}
        for mk, g in X.groupby("market"):
            d[mk] = {"rows": int(len(g)), "share_K_is_1": round(float((g["line"] == 1).mean()), 3), "mean_p": round(float(g["p"].mean()), 3),
                     "hit_rate": round(float(g["y"].mean()), 3), "r10_mean": round(float(g["r10"].mean()), 3),
                     "share_r10_0_or_1": round(float(g["r10"].isin([0, 1]).mean()), 3),
                     "corr_form10_residual": round(float(np.corrcoef(g["form10"], g["y"] - g["p"])[0, 1]), 4)}
        out["stat_diagnostics_0.2.0"] = d
    return out


# ------------------------------------------------------------------------------------------------ calibration
def ladder(R: pd.DataFrame, version: str) -> pd.DataFrame:
    X = R[R["version"] == version]
    n = X["lad_p"].map(len).to_numpy()
    idx = np.repeat(np.arange(len(X)), n)
    L = pd.DataFrame({"p": np.concatenate(X["lad_p"].to_numpy()), "y": np.concatenate(X["lad_y"].to_numpy()).astype(float)})
    for c in ("pg", "date", "season", "market", "role", "n_out", "own_status", "minutes_band"):
        col = X[c].astype("category")                      # ~10M ladder points per version: keep strings as codes
        L[c] = pd.Categorical.from_codes(col.cat.codes.to_numpy()[idx], col.cat.categories)
    L["rung"] = np.concatenate([np.arange(k) for k in n])
    L["replacement"] = (L["n_out"] != "0") & (L["own_status"] == "not listed") & (L["role"] == "bench")
    L = L[(L["p"] >= 0.02) & (L["p"] <= 0.98)]
    L["month"] = L["date"].astype(str).str[:7]
    L["date"] = L["date"].astype(str)
    return L.reset_index(drop=True)


def platt_walk(L: pd.DataFrame, keys: list[str], warm_days: int = 75, min_n: int = 3000) -> pd.Series:
    """logit p' = a * logit p + b, per group of `keys`, refitted monthly on earlier rows only."""
    first = pd.Timestamp(L["date"].min()) + pd.Timedelta(days=warm_days)
    out = pd.Series(np.nan, index=L.index)
    z = lg(L["p"].to_numpy())
    grp = (L[keys[0]].astype(str) + ("|" + L[keys[1]].astype(str) if len(keys) > 1 else "")).to_numpy() if keys else np.full(len(L), "all")
    dates = L["date"].to_numpy()
    months = L["month"].to_numpy()
    for mo in sorted(L["month"].unique()):
        if pd.Timestamp(mo + "-01") < first:
            continue
        te_m = months == mo
        tr_m = dates < mo + "-01"
        for gk in np.unique(grp[te_m]):
            gmask = grp == gk
            tr = tr_m & gmask
            te = te_m & gmask
            if tr.sum() < min_n:
                out[te] = L["p"].to_numpy()[te]              # too little history: leave unchanged
                continue
            Xd = np.c_[z[tr], np.ones(tr.sum())]
            b = H.fit(Xd, np.zeros(tr.sum()), L["y"].to_numpy()[tr], lam=1.0)
            out[te] = H.sigm(np.c_[z[te], np.ones(te.sum())] @ b)
    return out


def calibration_study(R: pd.DataFrame) -> dict:
    A, B = ladder(R, "0.2.0"), ladder(R, "0.2.3b")
    out = {"ladder_points": {"0.2.0": int(len(A)), "0.2.3b": int(len(B))}}
    seg = {}
    for col in ("market", "role", "n_out", "own_status", "replacement", "minutes_band", "rung"):
        seg[col] = {str(k): {"0.2.0": met(A.loc[A[col] == k, "p"], A.loc[A[col] == k, "y"]), "0.2.3b": met(g["p"], g["y"])}
                    for k, g in B.groupby(col) if len(g) >= 2000}
    out["by_segment"] = seg
    out["overall"] = {"0.2.0": met(A["p"], A["y"]), "0.2.3b": met(B["p"], B["y"])}
    # reliability curve
    rel = []
    for nm, L in (("0.2.0", A), ("0.2.3b", B)):
        for iv, g in L.groupby(pd.cut(L["p"], np.linspace(0, 1, 11)), observed=True):
            rel.append({"version": nm, "bin": str(iv), "n": int(len(g)), "mean_p": round(float(g["p"].mean()), 4), "hit_rate": round(float(g["y"].mean()), 4)})
    out["reliability"] = rel
    # chronological recalibration of 0.2.3b (and, for fairness, of 0.2.0)
    fixes = {}
    for nm, keys in (("platt_per_stat", ["market"]), ("platt_per_stat_x_teammates_out", ["market", "n_out"]),
                     ("platt_per_stat_x_replacement", ["market", "replacement"])):
        pb = platt_walk(B, keys)
        T = B.assign(pf=pb).dropna(subset=["pf"])
        fixes[nm] = {"0.2.3b": met(T["p"], T["y"]), "0.2.3b_recalibrated": met(T["pf"], T["y"]),
                     "ll_gain_vs_0.2.3b": gain(T["p"], T["pf"], T["y"], T["date"]),
                     "by_market_ece": {mk: [round(ece(g["p"], g["y"]), 4), round(ece(g["pf"], g["y"]), 4)] for mk, g in T.groupby("market")},
                     "replacement_ece": [round(ece(T.loc[T["replacement"], "p"], T.loc[T["replacement"], "y"]), 4),
                                         round(ece(T.loc[T["replacement"], "pf"], T.loc[T["replacement"], "y"]), 4)]}
    out["recalibration"] = fixes
    # does 0.2.3b (recalibrated) still beat 0.2.0 on identical ladder points? join on (pg, market, rung)
    key = ["pg", "market", "rung"]
    pb = platt_walk(B, ["market"])
    J = B.assign(pf=pb).dropna(subset=["pf"]).merge(A[key + ["p"]].rename(columns={"p": "pa"}), on=key, how="inner")
    out["vs_0.2.0_identical_points"] = {"n": int(len(J)),
                                        "0.2.0": met(J["pa"], J["y"]), "0.2.3b": met(J["p"], J["y"]), "0.2.3b_recalibrated": met(J["pf"], J["y"]),
                                        "gain_0.2.0_to_0.2.3b": gain(J["pa"], J["p"], J["y"], J["date"]),
                                        "gain_0.2.0_to_0.2.3b_recalibrated": gain(J["pa"], J["pf"], J["y"], J["date"])}
    return out


def minutes_study(R: pd.DataFrame) -> dict:
    X = R[R["market"] == "points"].dropna(subset=["proj_min"])
    out = {}
    for v, g in X.groupby("version"):
        e = g["proj_min"] - g["minutes"]
        rep = (g["n_out"] != "0") & (g["own_status"] == "not listed") & (g["role"] == "bench")
        out[v] = {"n": int(len(g)), "mae": round(float(e.abs().mean()), 3), "bias": round(float(e.mean()), 3),
                  "replacement_mae": round(float(e[rep].abs().mean()), 3), "replacement_bias": round(float(e[rep].mean()), 3),
                  "by_teammates_out": {k: {"n": int(len(x)), "mae": round(float((x["proj_min"] - x["minutes"]).abs().mean()), 3),
                                           "bias": round(float((x["proj_min"] - x["minutes"]).mean()), 3)} for k, x in g.groupby("n_out")}}
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m modelroom.nba.props.research")
    ap.add_argument("--rows", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", default="hybrid,calibration,minutes")
    a = ap.parse_args(argv)
    R = pd.read_parquet(a.rows)
    R["date"] = R["date"].astype(str)
    res = {"rows": int(len(R)), "player_games": int(R["pg"].nunique()), "first_day": str(R["date"].min()), "last_day": str(R["date"].max())}
    if "minutes" in a.only:
        res["minutes"] = minutes_study(R)
    if "calibration" in a.only:
        res["calibration"] = calibration_study(R)
    if "hybrid" in a.only:
        res["hybrid"] = hybrid_study(R)
    Path(a.out).write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps({k: res[k] for k in ("rows", "player_games", "first_day", "last_day")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
