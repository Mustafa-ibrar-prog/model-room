"""Opportunities Gemini may evaluate (TEST, Moose 2026-11-30). Deterministic, built only from data we already have.

A candidate is one bet that has BOTH a Model Room probability and a real sportsbook line:
  game lines   moneyline, spread at the consensus line, total at the consensus line, for every game not yet started,
               from the published game board (active version) and the private per-book prices (R2, game-lines view)
  player props NBA player points and NFL receiving yards: the only props with stored sportsbook lines (The Odds API,
               private R2). The model's chance at the line comes from its own ladder (P(stat >= k)).
Props without a sportsbook line are never candidates: there is nothing to bet Over or Under on, and a model threshold is
never presented as a line. Polymarket is never read here (its prices may not be sent to Gemini or stored).

Each candidate carries the ORIGINAL model numbers unchanged (projection, probability of each side, the model's own rank
by edge) so Gemini's view and the model's stay separate in every record.
"""
from __future__ import annotations

import math
import statistics
from datetime import datetime

PROP_MARKETS = {"nba": {"points": ("pts", "player-points")}, "nfl": {"receiving_yards": ("rec_yds", "player-reception-yds")}}


def american_to_prob(a: float | None) -> float | None:
    if a is None:
        return None
    return 100 / (a + 100) if a > 0 else -a / (-a + 100)


def novig(a: float | None, b: float | None) -> tuple[float | None, float | None]:
    pa, pb = american_to_prob(a), american_to_prob(b)
    if pa is None or pb is None or pa + pb <= 0:
        return None, None
    return pa / (pa + pb), pb / (pa + pb)


def _median_price(vals: list) -> int | None:
    v = [x for x in vals if isinstance(x, (int, float))]
    if not v:
        return None
    m = statistics.median(v)
    return int(round(m))


def grid_ge(grid: dict | None, k: float) -> float | None:
    """P(stat >= k) from the model's own ladder; k below the ladder -> 1, above -> 0."""
    if not grid or not grid.get("p"):
        return None
    i = (k - grid["k0"]) / grid["step"]
    if abs(i - round(i)) > 1e-9:
        return None
    i = int(round(i))
    if i < 0:
        return 1.0
    if i >= len(grid["p"]):
        return 0.0
    return float(grid["p"][i])


def prop_probs(grid: dict, line: float) -> dict | None:
    """Over / under / push at a sportsbook line, from the model's ladder. Half-point line: over = P(>= floor + 1)."""
    if line != math.floor(line):
        over = grid_ge(grid, math.floor(line) + 1)
        return None if over is None else {"over": round(over, 4), "under": round(1 - over, 4), "push": 0.0}
    ge, gt = grid_ge(grid, line), grid_ge(grid, line + 1)
    if ge is None or gt is None:
        return None
    return {"over": round(gt, 4), "under": round(1 - ge, 4), "push": round(ge - gt, 4)}


def _side(model_p, price, other_price, push=0.0):
    nv, _ = novig(price, other_price)
    return {"model_prob": model_p, "push_prob": push, "price": price, "market_prob_novig": None if nv is None else round(nv, 4),
            "edge": None if nv is None or model_p is None else round(model_p - nv, 4)}


def game_candidates(league: str, board: dict, lines_view: dict | None, now: datetime) -> list[dict]:
    out = []
    books_by_game = (lines_view or {}).get("games", {})
    for g in board.get("upcoming", []):
        start = g.get("start_time")
        if not start or datetime.fromisoformat(start) <= now or g.get("status") not in (None, "scheduled", "pre"):
            continue
        mk, ed, pj = g.get("market") or {}, g.get("edges") or {}, g.get("projection") or {}
        if not mk:
            continue
        home, away = g["home"]["abbr"], g["away"]["abbr"]
        books = (books_by_game.get(str(g["game_id"])) or {}).get("books", {})
        captured = mk.get("captured_at")
        base = {"league": league, "game_id": str(g["game_id"]), "start_time": start, "home": home, "away": away,
                "game": f"{away} @ {home}", "kind": "game"}
        model = {"home_score": pj.get("home_score"), "away_score": pj.get("away_score"), "margin": pj.get("margin"), "total": pj.get("total"),
                 "home_win_prob": pj.get("home_win_prob")}
        ml = ed.get("moneyline") or {}
        if mk.get("home_ml") is not None and mk.get("away_ml") is not None and ml:
            out.append({**base, "id": f"{g['game_id']}|moneyline", "market": "moneyline", "line": None, "model": model,
                        "sides": {"home": _side(ml.get("home", {}).get("model_prob"), mk["home_ml"], mk["away_ml"]),
                                  "away": _side(ml.get("away", {}).get("model_prob"), mk["away_ml"], mk["home_ml"])},
                        "price_source": {"name": "The Odds API", "kind": "consensus moneyline", "books": mk.get("books"), "captured_at": captured}})
        sp = ed.get("at_spread") or {}
        if mk.get("spread") is not None and sp:
            L = mk["spread"]
            ph = _median_price([b["spread"]["home"] for b in books.values() if (b.get("spread") or {}).get("line") == L])
            pa = _median_price([b["spread"]["away"] for b in books.values() if (b.get("spread") or {}).get("line") == L])
            n = sum(1 for b in books.values() if (b.get("spread") or {}).get("line") == L)
            out.append({**base, "id": f"{g['game_id']}|spread", "market": "spread", "line": L, "model": model,
                        "sides": {"home": _side(sp.get("home", {}).get("model_prob"), ph, pa, sp.get("home", {}).get("push_prob", 0.0)),
                                  "away": _side(sp.get("away", {}).get("model_prob"), pa, ph, sp.get("away", {}).get("push_prob", 0.0))},
                        "price_source": {"name": "The Odds API", "kind": "consensus spread; price = median of the books at that line", "books": n or mk.get("books"), "captured_at": captured}})
        tt = ed.get("at_total") or {}
        if mk.get("total") is not None and tt:
            L = mk["total"]
            po = _median_price([b["total"]["over"] for b in books.values() if (b.get("total") or {}).get("line") == L])
            pu = _median_price([b["total"]["under"] for b in books.values() if (b.get("total") or {}).get("line") == L])
            n = sum(1 for b in books.values() if (b.get("total") or {}).get("line") == L)
            out.append({**base, "id": f"{g['game_id']}|total", "market": "total", "line": L, "model": model,
                        "sides": {"over": _side(tt.get("over", {}).get("model_prob"), po, pu, tt.get("over", {}).get("push_prob", 0.0)),
                                  "under": _side(tt.get("under", {}).get("model_prob"), pu, po, tt.get("under", {}).get("push_prob", 0.0))},
                        "price_source": {"name": "The Odds API", "kind": "consensus total; price = median of the books at that line", "books": n or mk.get("books"), "captured_at": captured}})
    return out


def _player_context(ev_player: dict | None, stat_key: str, line: float) -> dict:
    if not ev_player:
        return {}
    vals = [v for v in (ev_player.get("values") or {}).get(stat_key, []) if v is not None]
    season = (ev_player.get("season") or {}).get(stat_key) or {}
    ctx = {"season_avg": season.get("avg"), "season_games": ev_player.get("season_games"),
           "last5_avg": round(sum(vals[:5]) / len(vals[:5]), 1) if vals[:5] else None,
           "last10_avg": round(sum(vals[:10]) / len(vals[:10]), 1) if vals[:10] else None,
           "last10_over_line": f"{sum(1 for v in vals[:10] if v > line)} of {len(vals[:10])}" if vals[:10] else None,
           "last10_values": vals[:10]}
    us = ev_player.get("usage") or {}
    if "minutes" in us:
        ctx["minutes_last5"], ctx["minutes_season"] = us["minutes"].get("last5"), us["minutes"].get("season")
    if "targets" in us:
        ctx["targets_last5"], ctx["targets_season"] = us["targets"].get("last5"), us["targets"].get("season")
    return ctx


def prop_candidates(league: str, props_board: dict, day_views: dict[str, dict], evidence: dict, now: datetime) -> list[dict]:
    """day_views: Pacific date -> the private prop-line view for that date (players keyed by our player id)."""
    out = []
    evp = (evidence or {}).get("players", {})
    dfn = (evidence or {}).get("defense", {})
    for g in props_board.get("games", []):
        start = g.get("start_time")
        if not start or datetime.fromisoformat(start) <= now:
            continue
        view = day_views.get(g.get("game_date") or "") or {}
        gl = (view.get("games") or {}).get(str(g["game_id"])) or {}
        players = gl.get("players") or {}
        for pl in g.get("players", []):
            for mkey, (stat_key, _) in PROP_MARKETS[league].items():
                m = (pl.get("markets") or {}).get(mkey)
                bl = players.get(str(pl["player_id"]))
                if not m or not bl or bl.get("consensus_line") is None:
                    continue
                L = float(bl["consensus_line"])
                pr = prop_probs(m.get("grid"), L)
                if not pr:
                    continue
                at = [b for b in bl.get("books", []) if b.get("line") == L]
                po, pu = _median_price([b.get("over") for b in at]), _median_price([b.get("under") for b in at])
                grp = (pl.get("position") or "?")[0] if league == "nba" else pl.get("position")
                d = ((dfn.get(pl.get("opp")) or {}).get(grp) or {}).get(mkey)
                inp = pl.get("inputs") or {}
                out.append({"league": league, "kind": "prop", "id": f"{g['game_id']}|{pl['player_id']}|{mkey}", "game_id": str(g["game_id"]),
                            "start_time": start, "home": g["home"]["abbr"] if isinstance(g["home"], dict) else g["home"],
                            "away": g["away"]["abbr"] if isinstance(g["away"], dict) else g["away"],
                            "game": f"{g['away']['abbr'] if isinstance(g['away'], dict) else g['away']} @ {g['home']['abbr'] if isinstance(g['home'], dict) else g['home']}",
                            "market": mkey, "market_label": m.get("label"), "player": pl["name"], "player_id": str(pl["player_id"]), "team": pl["team"],
                            "opp": pl.get("opp"), "position": pl.get("position"), "injury_status": pl.get("injury_status"), "line": L,
                            "model": {"mean": m.get("mean"), "median": m.get("median"), "sd": m.get("sd"), "range_80": m.get("range_80"), "support": m.get("support"),
                                      "projected_minutes": inp.get("projected_minutes"), "teammates_out": inp.get("teammates_out"),
                                      "model_version": (props_board.get("model") or {}).get("version")},
                            "sides": {"over": _side(pr["over"], po, pu, pr["push"]), "under": _side(pr["under"], pu, po, pr["push"])},
                            "context": {**_player_context(evp.get(str(pl["player_id"])), mkey, L),
                                        "opp_defense": None if not d else f"{pl.get('opp')} allow {d['allowed']} per game to {grp}s (rank {d['rank']} of {d['of']}, 1 = most allowed)"},
                            "price_source": {"name": "The Odds API", "kind": "consensus line; price = median of the books at that line", "books": len(at),
                                             "captured_at": gl.get("captured_at")}})
    return out


def model_rank(cands: list[dict]) -> None:
    """The original model's own ordering: each candidate's better side by edge (then probability). Written into each
    candidate as model_pick / model_rank so Gemini's choice is always recorded next to the model's."""
    scored = []
    for c in cands:
        best = None
        for s, v in c["sides"].items():
            if v.get("model_prob") is None:
                continue
            key = (v["edge"] if v.get("edge") is not None else -1, v["model_prob"])
            if best is None or key > best[0]:
                best = (key, s)
        c["model_pick"] = best[1] if best else None
        scored.append((best[0] if best else (-9, 0), c))
    for i, (_, c) in enumerate(sorted(scored, key=lambda t: t[0], reverse=True), 1):
        c["model_rank"] = i
