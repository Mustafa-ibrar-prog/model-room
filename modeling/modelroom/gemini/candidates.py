"""Opportunities Gemini may evaluate (TEST, Moose 2026-11-30). Deterministic, built only from data we already have.

Every opportunity the active models cover (Moose 2026-11-30, direction correction: all supported markets, priced or not):
  game lines   moneyline, spread and total at the consensus market line for every game not yet started (published game
               board, active version); prices from the private per-book view (R2) when captured
  player props EVERY player-stat on the published props board (NBA: points, rebounds, assists, threes, steals, blocks,
               PRA; NFL: every market the board carries). With a stored sportsbook line (NBA points, NFL receiving
               yards): that line and price. Otherwise the model's own threshold, line_kind "model_threshold", no price,
               labelled as such: a model threshold is never presented as a sportsbook line and no price is invented.
The model's chance at any line comes from its own ladder (P(stat >= k)). Polymarket is never read here (its prices may
not be sent to the AI or stored).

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
        home, away = g["home"]["abbr"], g["away"]["abbr"]
        books = (books_by_game.get(str(g["game_id"])) or {}).get("books", {})
        captured = mk.get("captured_at")
        base = {"league": league, "game_id": str(g["game_id"]), "start_time": start, "home": home, "away": away,
                "game": f"{away} @ {home}", "kind": "game"}
        model = {"home_score": pj.get("home_score"), "away_score": pj.get("away_score"), "margin": pj.get("margin"), "total": pj.get("total"),
                 "home_win_prob": pj.get("home_win_prob"), "margin_range_80": pj.get("margin_range_80"), "total_range_80": pj.get("total_range_80"),
                 "rest": g.get("rest"), "adjustments": g.get("adjustments"), "quarterbacks": g.get("quarterbacks"),
                 "home_rating": g["home"].get("net_rating") or g["home"].get("rating"), "away_rating": g["away"].get("net_rating") or g["away"].get("rating"),
                 "model_version": (board.get("model") or {}).get("version")}
        if not mk:
            # no market lines captured for this game: the winner can still be judged on the model's own chances
            if pj.get("home_win_prob") is not None:
                hp = pj["home_win_prob"]
                out.append({**base, "id": f"{g['game_id']}|moneyline", "market": "moneyline", "line": None, "line_kind": "model_only", "model": model,
                            "sides": {"home": _side(hp, None, None), "away": _side(round(1 - hp, 4), None, None)},
                            "price_source": {"name": None, "kind": "no sportsbook price", "books": 0, "captured_at": None}})
            continue
        ml = ed.get("moneyline") or {}
        if mk.get("home_ml") is not None and mk.get("away_ml") is not None and ml:
            out.append({**base, "id": f"{g['game_id']}|moneyline", "market": "moneyline", "line": None, "line_kind": "book", "model": model,
                        "sides": {"home": _side(ml.get("home", {}).get("model_prob"), mk["home_ml"], mk["away_ml"]),
                                  "away": _side(ml.get("away", {}).get("model_prob"), mk["away_ml"], mk["home_ml"])},
                        "price_source": {"name": "The Odds API", "kind": "consensus moneyline", "books": mk.get("books"), "captured_at": captured}})
        sp = ed.get("at_spread") or {}
        if mk.get("spread") is not None and sp:
            L = mk["spread"]
            ph = _median_price([b["spread"]["home"] for b in books.values() if (b.get("spread") or {}).get("line") == L])
            pa = _median_price([b["spread"]["away"] for b in books.values() if (b.get("spread") or {}).get("line") == L])
            n = sum(1 for b in books.values() if (b.get("spread") or {}).get("line") == L)
            out.append({**base, "id": f"{g['game_id']}|spread", "market": "spread", "line": L, "line_kind": "book", "model": model,
                        "sides": {"home": _side(sp.get("home", {}).get("model_prob"), ph, pa, sp.get("home", {}).get("push_prob", 0.0)),
                                  "away": _side(sp.get("away", {}).get("model_prob"), pa, ph, sp.get("away", {}).get("push_prob", 0.0))},
                        "price_source": {"name": "The Odds API", "kind": "consensus spread; price = median of the books at that line", "books": n or mk.get("books"), "captured_at": captured}})
        tt = ed.get("at_total") or {}
        if mk.get("total") is not None and tt:
            L = mk["total"]
            po = _median_price([b["total"]["over"] for b in books.values() if (b.get("total") or {}).get("line") == L])
            pu = _median_price([b["total"]["under"] for b in books.values() if (b.get("total") or {}).get("line") == L])
            n = sum(1 for b in books.values() if (b.get("total") or {}).get("line") == L)
            out.append({**base, "id": f"{g['game_id']}|total", "market": "total", "line": L, "line_kind": "book", "model": model,
                        "sides": {"over": _side(tt.get("over", {}).get("model_prob"), po, pu, tt.get("over", {}).get("push_prob", 0.0)),
                                  "under": _side(tt.get("under", {}).get("model_prob"), pu, po, tt.get("under", {}).get("push_prob", 0.0))},
                        "price_source": {"name": "The Odds API", "kind": "consensus total; price = median of the books at that line", "books": n or mk.get("books"), "captured_at": captured}})
    return out


def _player_context(ev_player: dict | None, stat_key: str, line: float, strict: bool = False) -> dict:
    """strict: the line is a model threshold, so 'over' means at least the line."""
    if not ev_player:
        return {}
    vals = [v for v in (ev_player.get("values") or {}).get(stat_key, []) if v is not None]
    season = (ev_player.get("season") or {}).get(stat_key) or {}
    ctx = {"season_avg": season.get("avg"), "season_games": ev_player.get("season_games"),
           "last5_avg": round(sum(vals[:5]) / len(vals[:5]), 1) if vals[:5] else None,
           "last10_avg": round(sum(vals[:10]) / len(vals[:10]), 1) if vals[:10] else None,
           "last10_over_line": f"{sum(1 for v in vals[:10] if (v >= line if strict else v > line))} of {len(vals[:10])}" if vals[:10] else None,
           "last10_values": vals[:10]}
    return ctx


def _median_threshold(m: dict) -> float | None:
    """Shadow C (Moose 2026-11-30): the whole-number threshold nearest the model's MEDIAN (at least 1), so a model-only
    bet sits near the middle of the model's own distribution instead of on the coarse published list."""
    med = m.get("median") if m.get("median") is not None else m.get("mean")
    if med is None:
        return None
    return float(max(1, int(math.floor(med + 0.5))))


def _threshold(m: dict) -> float | None:
    """The model's own threshold for a player-stat with no sportsbook line: the published threshold nearest the
    projection (ties: the lower one), the same rule the model's recorded player picks use (picks.prop_picks), so the AI
    and the model are judged on identical propositions."""
    ks = [t["threshold"] for t in m.get("thresholds") or [] if t.get("op") == ">=" and t.get("threshold") is not None]
    if not ks or m.get("mean") is None:
        return None
    return min(ks, key=lambda k: (abs(k - m["mean"]), k))


def player_block(league: str, pl: dict, ev_player: dict | None, dfn: dict) -> dict:
    """Everything the model knows about one player for this game, sent to the AI once per player."""
    inp = pl.get("inputs") or {}
    grp = (pl.get("position") or "?")[0] if league == "nba" else pl.get("position")
    keep = ("projected_minutes", "minutes_scale", "starter_rate", "appear_rate_last10", "usage_freed_by_absences", "teammates_out",
            "pace_factor", "opp_points_factor", "opp_rebounds_factor", "opp_assists_factor", "snap_share", "target_share", "carry_share",
            "routes_share", "role", "qb", "depth")
    out = {"name": pl["name"], "team": pl["team"], "opp": pl.get("opp"), "position": pl.get("position"), "injury_status": pl.get("injury_status"),
           "model_inputs": {k: v for k, v in inp.items() if k in keep and v not in (None, "", [])}}
    if ev_player:
        out["season_games"] = ev_player.get("season_games")
        out["usage"] = ev_player.get("usage")
        out["splits"] = ev_player.get("splits")
        out["recent_games"] = [{k: g.get(k) for k in ("date", "opp", "home", "minutes", "snaps", "snap_pct", "targets", "carries") if g.get(k) is not None}
                               for g in (ev_player.get("games") or [])[:10]]
    d = (dfn.get(pl.get("opp")) or {}).get(grp) or {}
    if d:
        out["opp_defense"] = {k: f"allows {v['allowed']} per game to {grp}s, rank {v['rank']} of {v['of']} (1 = most allowed)" for k, v in d.items()}
    return out


def prop_candidates(league: str, props_board: dict, day_views: dict[str, dict], evidence: dict, now: datetime,
                    threshold: str = "published") -> tuple[list[dict], dict]:
    """EVERY player-stat the active model publishes for games not yet started (Moose 2026-11-30: all supported markets).
    With a stored sportsbook line (NBA points, NFL receiving yards): that line, its consensus price and the model's
    chance at it. Without one: the model's own threshold (line_kind "model_threshold": Over = at least the threshold,
    Under = below it), no price, labelled as such everywhere. Returns (candidates, players by id)."""
    out, players_ctx = [], {}
    evp = (evidence or {}).get("players", {})
    dfn = (evidence or {}).get("defense", {})
    version = (props_board.get("model") or {}).get("version")
    for g in props_board.get("games", []):
        start = g.get("start_time")
        if not start or datetime.fromisoformat(start) <= now:
            continue
        home = g["home"]["abbr"] if isinstance(g["home"], dict) else g["home"]
        away = g["away"]["abbr"] if isinstance(g["away"], dict) else g["away"]
        view = day_views.get(g.get("game_date") or "") or {}
        gl = (view.get("games") or {}).get(str(g["game_id"])) or {}
        book_players = gl.get("players") or {}
        for pl in g.get("players", []):
            pid = str(pl["player_id"])
            ev = evp.get(pid)
            players_ctx[pid] = player_block(league, pl, ev, dfn)
            for mkey, m in (pl.get("markets") or {}).items():
                if m.get("mean") is None or not m.get("grid"):
                    continue
                bl = book_players.get(pid) if mkey in PROP_MARKETS[league] else None
                base = {"league": league, "kind": "prop", "id": f"{g['game_id']}|{pid}|{mkey}", "game_id": str(g["game_id"]), "start_time": start,
                        "home": home, "away": away, "game": f"{away} @ {home}", "market": mkey, "market_label": m.get("label"),
                        "player": pl["name"], "player_id": pid, "team": pl["team"], "opp": pl.get("opp"), "position": pl.get("position"),
                        "injury_status": pl.get("injury_status"),
                        "model": {"mean": m.get("mean"), "median": m.get("median"), "sd": m.get("sd"), "range_80": m.get("range_80"),
                                  "support": m.get("support"), "support_note": m.get("support_note"), "model_version": version}}
                if bl and bl.get("consensus_line") is not None and prop_probs(m["grid"], float(bl["consensus_line"])):
                    L = float(bl["consensus_line"])
                    pr = prop_probs(m["grid"], L)
                    at = [b for b in bl.get("books", []) if b.get("line") == L]
                    po, pu = _median_price([b.get("over") for b in at]), _median_price([b.get("under") for b in at])
                    out.append({**base, "line": L, "line_kind": "book",
                                "sides": {"over": _side(pr["over"], po, pu, pr["push"]), "under": _side(pr["under"], pu, po, pr["push"])},
                                "context": _player_context(ev, mkey, L, strict=False),
                                "price_source": {"name": "The Odds API", "kind": "consensus line; price = median of the books at that line", "books": len(at),
                                                 "captured_at": gl.get("captured_at")}})
                    continue
                K = _median_threshold(m) if threshold == "median" else _threshold(m)
                ge = grid_ge(m["grid"], K) if K is not None else None
                if ge is not None and threshold == "median" and not 0.03 <= ge <= 0.97:
                    continue                               # a median threshold that is a near-certainty is no bet
                if ge is None:
                    continue
                out.append({**base, "line": K, "line_kind": "model_threshold",
                            "sides": {"over": _side(round(ge, 4), None, None), "under": _side(round(1 - ge, 4), None, None)},
                            "context": _player_context(ev, mkey, K, strict=True),
                            "price_source": {"name": None, "kind": "no sportsbook price: model threshold", "books": 0, "captured_at": None}})
    return out, players_ctx


def model_rank(cands: list[dict]) -> None:
    """The original model's own ordering, written into each candidate as model_pick / model_rank so the AI's choice is
    always recorded next to the model's. Strength of a side = model chance minus the no-vig market chance when a price
    exists, else minus 50% (a model-only threshold); the model's pick is the stronger side."""
    scored = []
    for c in cands:
        best = None
        for s, v in c["sides"].items():
            if v.get("model_prob") is None:
                continue
            key = (round(v["model_prob"] - (v["market_prob_novig"] if v.get("market_prob_novig") is not None else 0.5), 4), v["model_prob"])
            if best is None or key > best[0]:
                best = (key, s)
        c["model_pick"] = best[1] if best else None
        scored.append((best[0] if best else (-9, 0), c))
    for i, (_, c) in enumerate(sorted(scored, key=lambda t: t[0], reverse=True), 1):
        c["model_rank"] = i
