"""Grading, tracking and the post-game review for Gemini's decisions (TEST, Moose 2026-11-30).

    python -m modelroom.gemini grade [--league nba,nfl] [--no-review]

Official decision = the last public ledger line for a bet written before its game started (decide.official). Only
official Recommends are graded; the record is never edited. Results: win | loss | push | void (player did not play)
| cancelled | pending (no verified final yet). Graded on the side and line recorded, with the price recorded at the time.

Compared on the same days, from the same pre-game runs:
  ai             the AI's official recommendations (stored under the key "gemini": internal name only)
  model_same     the original model's own side on exactly those bets (differs only where Gemini disagreed)
  model_rule     the original model's own selection rule on every candidate it saw: its better side when the edge
                 over the no-vig market is >= 4 points and its chance >= 56.5% (the existing Pick of the Day rule)
Also tracked: hit rate with a 95% interval, the model's average expected chance (calibration), units won or lost at
the recorded price (1 unit a pick), closing-line value where the line did not move, results by market, by evidence
quality, by probability range, and by whether Gemini agreed with the model.

Outputs:
  private R2  v1/gemini/<league>/history.json        what the site's Performance page reads (lines and prices inside)
  public Git  preview-ledger/gemini_grades_day_*.jsonl  one line per settled official decision: result only
Review: once a date is fully settled, ONE Gemini call per league reads the graded picks with their evidence and the
outcomes and writes what helped, what was missed, wrong assumptions and overconfidence. It is stored with the history
and shown back to Gemini as LESSONS in later runs. It never changes a probability.
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from modelroom.common import ledger
from modelroom.common.paths import ledger_path, processed_dir

from . import client
from .candidates import american_to_prob
from .decide import PREFIX, _h, official

PT = ZoneInfo("America/Los_Angeles")
RULE_EDGE, RULE_PROB = 0.04, 0.565
FAR = "9999-12-31T00:00:00+00:00"


def _stat_columns(league: str) -> dict[str, str]:
    if league == "nba":
        from modelroom.nba.props.config import MARKETS
    else:
        from modelroom.nfl.props.config import MARKETS
    return {k: v["stat"] for k, v in MARKETS.items()}


def finals(league: str) -> tuple[dict, dict]:
    """game_id -> {home, away, status}; (game_id, player_id) -> {every supported stat, played}."""
    pdir = processed_dir(league)
    g = pd.read_parquet(pdir / "games.parquet")
    games = {}
    for r in g.itertuples(index=False):
        hs, as_ = getattr(r, "home_score", None), getattr(r, "away_score", None)
        st = str(getattr(r, "status", "") or "").lower()
        final = hs is not None and as_ is not None and not pd.isna(hs) and not pd.isna(as_) and (st.startswith("final") or st in ("post", "complete"))
        games[str(r.game_id)] = {"home": None if not final else int(hs), "away": None if not final else int(as_), "status": st,
                                 "cancelled": st in ("postponed", "cancelled", "canceled")}
    cols = _stat_columns(league)
    stats = {}
    if league == "nba":
        p = pd.read_parquet(pdir / "prop_player_games.parquet")
        if "pra" not in p.columns:
            p["pra"] = p["pts"] + p["reb"] + p["ast"]
        for r in p.to_dict("records"):
            stats[(str(r["game_id"]), str(r["player_id"]))] = {"played": bool(r.get("played")),
                                                               **{m: (None if c not in r or pd.isna(r[c]) else float(r[c])) for m, c in cols.items()}}
    else:
        p = pd.read_parquet(pdir / "player_games.parquet")
        p["rush_rec_yds"] = p["rush_yds"].fillna(0) + p["rec_yds"].fillna(0)
        p["td_any"] = p["rush_td"].fillna(0) + p["rec_td"].fillna(0)
        for r in p.to_dict("records"):
            snaps = r.get("offense_snaps") or 0
            played = (not pd.isna(snaps) and snaps > 0) or any((r.get(c) or 0) > 0 for c in ("targets", "carries", "pass_att"))
            # a player who played and has no row value for a counting stat recorded zero of it
            stats[(str(r["game_id"]), str(r["player_id"]))] = {"played": bool(played),
                                                               **{m: (0.0 if c not in r or r[c] is None or pd.isna(r[c]) else float(r[c])) for m, c in cols.items()}}
    return games, stats


def settle(c: dict, sel: str, games: dict, stats: dict) -> tuple[str, float | None, dict | None]:
    g = games.get(c["game_id"])
    if g and g.get("cancelled"):
        return "cancelled", None, None
    if not g or g["home"] is None:
        return "pending", None, None
    score = {"home": g["home"], "away": g["away"]}
    if c["kind"] == "prop":
        s = stats.get((c["game_id"], c["player_id"]))
        if not s:
            return "pending", None, score
        if not s["played"]:
            return "void", None, score
        a = s.get(c["market"])
        if a is None:
            return "pending", None, score
        L = c["line"]
        if c.get("line_kind") == "model_threshold":           # Over = at least the threshold, Under = below it: no push
            return ("win" if (a >= L) == (sel == "over") else "loss"), a, score
        res = "push" if a == L else ("win" if (a > L) == (sel == "over") else "loss")
        return res, a, score
    m = g["home"] - g["away"]
    if c["market"] == "moneyline":
        if m == 0:
            return "push", None, score
        return ("win" if (m > 0) == (sel == "home") else "loss"), None, score
    if c["market"] == "spread":
        v = m + c["line"] if sel == "home" else -m - c["line"]
        return ("push" if v == 0 else "win" if v > 0 else "loss"), None, score
    t = g["home"] + g["away"]
    return ("push" if t == c["line"] else "win" if (t > c["line"]) == (sel == "over") else "loss"), None, score


def units(res: str, price: float | None) -> float | None:
    if price is None or res not in ("win", "loss", "push", "void"):
        return None
    if res == "win":
        return round(price / 100 if price > 0 else 100 / -price, 3)
    return -1.0 if res == "loss" else 0.0


def record(rows: list[dict]) -> dict:
    n = defaultdict(int)
    for r in rows:
        n[r["result"]] += 1
    graded = n["win"] + n["loss"]
    rate = n["win"] / graded if graded else None
    lo = hi = None
    if graded:
        z = 1.96
        d = 1 + z * z / graded
        c = (rate + z * z / (2 * graded)) / d
        h = z * math.sqrt(rate * (1 - rate) / graded + z * z / (4 * graded * graded)) / d
        lo, hi = round(c - h, 3), round(c + h, 3)
    probs = [r["model_prob"] for r in rows if r["result"] in ("win", "loss") and r.get("model_prob") is not None]
    u = [r["units"] for r in rows if r.get("units") is not None]
    priced = [r for r in rows if r["result"] in ("win", "loss", "push") and r.get("units") is not None]
    return {"win": n["win"], "loss": n["loss"], "push": n["push"], "void": n["void"], "pending": n["pending"], "cancelled": n["cancelled"],
            "graded": graded, "hit_rate": None if rate is None else round(rate, 4), "ci95": [lo, hi] if graded else None,
            "expected": round(sum(probs) / len(probs), 4) if probs else None, "units": round(sum(u), 2) if u else None,
            "priced": len(priced), "roi": round(sum(r["units"] for r in priced) / len(priced), 4) if priced else None}


def _load_run(reader, key: str, cache: dict) -> dict | None:
    if key not in cache:
        try:
            cache[key] = json.loads(reader.get(key))
        except Exception:  # noqa: BLE001
            cache[key] = None
    return cache[key]


def _research_view(run: dict, ev: dict) -> list[dict]:
    res = run.get("research") or []
    items = {it["id"]: it for it in (res.get("items", []) if isinstance(res, dict) else res)}     # per-game runs store a list
    ids = {i for k in ("evidence_for", "evidence_against", "research_findings") for x in ev.get(k, []) for i in x["cites"] if i in items}
    return [{k: items[i].get(k) for k in ("id", "kind", "source", "url", "published", "retrieved", "status", "text")} for i in sorted(ids, key=lambda s: int(s[1:]))]


def build(league: str, reader, now: datetime) -> tuple[dict, list[dict]]:
    pub = [r for r in ledger.read_series(ledger_path("gemini_decisions")) if r.get("league") == league]
    off = official(pub)
    games, stats = finals(league)
    cache: dict = {}
    picks, rule_rows, same_rows = [], [], []
    # each game's last pre-game run (any kind of line: game runs commit the whole game)
    last_by_game: dict[str, str] = {}
    for r in sorted(pub, key=lambda r: r["generated_at"]):
        if r["generated_at"] < r["game_start"]:
            last_by_game[r["event_game_id"]] = r["private_key"]
    # --- the AI's official recommendations
    by_cand = defaultdict(list)
    for r in sorted(pub, key=lambda r: r["generated_at"]):
        if r["generated_at"] < r["game_start"]:
            by_cand[r["game_id"]].append(r)
    for cid, r in off.items():
        if r["decision"] != "recommend":
            continue
        run = _load_run(reader, r["private_key"], cache)
        if not run:
            continue
        c = next((x for x in run["candidates"] if x["id"] == cid), None)
        ev = next((x for x in run["evaluations"] if x["candidate_id"] == cid), None)
        if not c or not ev:
            continue
        sel = r["selection"]
        side = c["sides"][sel]
        res, actual, score = settle(c, sel, games, stats)
        hist = by_cand[cid]
        first_rec = next((x for x in hist if x["decision"] == "recommend" and x["selection"] == sel), r)
        close_key = last_by_game.get(r["event_game_id"], r["private_key"])
        last_run = _load_run(reader, close_key, cache)
        clv = None
        if first_rec["private_key"] != close_key:
            fr = _load_run(reader, first_rec["private_key"], cache)
            c0 = next((x for x in (fr or {}).get("candidates", []) if x["id"] == cid), None)
            c1 = next((x for x in (last_run or {}).get("candidates", []) if x["id"] == cid), None)
            if c0 and c1 and c0.get("line") == c1.get("line"):
                p0, p1 = c0["sides"][sel].get("market_prob_novig"), c1["sides"][sel].get("market_prob_novig")
                if p0 is not None and p1 is not None:
                    clv = round(p1 - p0, 4)
        date = datetime.fromisoformat(c["start_time"]).astimezone(PT).date().isoformat()
        picks.append({"id": cid, "date": date, "league": league, "game_id": c["game_id"], "game": c["game"], "start_time": c["start_time"],
                      "home": c["home"], "away": c["away"], "kind": c["kind"], "market": c["market"], "market_label": c.get("market_label"), "line_kind": c.get("line_kind"),
                      "player": c.get("player"), "player_id": c.get("player_id"), "team": c.get("team"), "selection": sel, "line": c.get("line"),
                      "price": side.get("price"), "price_captured_at": c["price_source"].get("captured_at"), "price_books": c["price_source"].get("books"),
                      "decided_at": r["generated_at"], "first_recommended_at": first_rec["generated_at"], "decision_versions": len(hist),
                      "ai_model": run.get("ai_model"), "model_versions": run.get("model_versions"),
                      "model_prob": side.get("model_prob"), "market_prob": side.get("market_prob_novig"), "edge": side.get("edge"),
                      "model_pick": c.get("model_pick"), "model_rank": c.get("model_rank"), "agrees_with_model": sel == c.get("model_pick"),
                      "model": c.get("model"), "context": c.get("context"), "player_context": (run.get("players") or {}).get(c.get("player_id")), "rank": ev.get("rank"), "evidence_quality": ev["evidence_quality"], "summary": ev.get("summary") or ev.get("reason"),
                      "evidence_for": ev["evidence_for"], "evidence_against": ev["evidence_against"], "research_findings": ev.get("research_findings", []),
                      "risks": ev.get("risks", []), "model_missing": ev.get("model_missing"), "proposed_adjustment": ev.get("proposed_adjustment"),
                      "sources": _research_view(run, ev), "result": res, "actual": actual, "final": score, "units": units(res, side.get("price")), "clv": clv})
        mp = c.get("model_pick")
        if mp:
            ms = c["sides"][mp]
            mres = settle(c, mp, games, stats)[0]
            same_rows.append({"date": date, "result": mres, "model_prob": ms.get("model_prob"), "units": units(mres, ms.get("price"))})
    # --- the model's own rule on every candidate, from each game's last pre-game run
    seen = set()
    for gid, key in last_by_game.items():
        run = _load_run(reader, key, cache)
        for c in (run or {}).get("candidates", []):
            if c["game_id"] != gid or c["id"] in seen:
                continue
            seen.add(c["id"])
            mp = c.get("model_pick")
            if not mp:
                continue
            s = c["sides"][mp]
            if s.get("edge") is None or s["edge"] < RULE_EDGE or (s.get("model_prob") or 0) < RULE_PROB:
                continue
            res = settle(c, mp, games, stats)[0]
            rule_rows.append({"date": datetime.fromisoformat(c["start_time"]).astimezone(PT).date().isoformat(), "result": res, "model_prob": s.get("model_prob"),
                              "units": units(res, s.get("price")), "market": c["market"]})
    return _summarize(league, picks, same_rows, rule_rows, now), picks


def _band(p):
    if p is None:
        return "unknown"
    return "under 50%" if p < 0.5 else "50-55%" if p < 0.55 else "55-60%" if p < 0.6 else "60-65%" if p < 0.65 else "65-70%" if p < 0.7 else "70%+"


def _summarize(league, picks, same_rows, rule_rows, now) -> dict:
    by = lambda key: {k: record([p for p in picks if key(p) == k]) for k in sorted({key(p) for p in picks})}  # noqa: E731
    dates = sorted({p["date"] for p in picks} | {r["date"] for r in rule_rows})
    clvs = [p["clv"] for p in picks if p.get("clv") is not None]
    return {"league": league, "generated_at": now.isoformat(timespec="seconds"),
            "note": "Official Gemini decisions only: the last decision recorded before each game started. Nothing is backfilled.",
            "summary": {"gemini": record(picks), "model_same": record(same_rows), "model_rule": record(rule_rows),
                        "by_market": by(lambda p: p["market"]), "by_confidence": by(lambda p: p["evidence_quality"]),
                        "by_probability": by(lambda p: _band(p["model_prob"])), "by_agreement": by(lambda p: "agrees with model" if p["agrees_with_model"] else "disagrees with model"),
                        "clv": {"n": len(clvs), "mean": round(sum(clvs) / len(clvs), 4) if clvs else None},
                        "target": {"strong": 0.70, "acceptable": 0.60, "note": "Goals, not guarantees. Judge over meaningful samples, not single days."}},
            "by_date": [{"date": d, "gemini": record([p for p in picks if p["date"] == d]), "model_same": record([r for r in same_rows if r["date"] == d]),
                         "model_rule": record([r for r in rule_rows if r["date"] == d])} for d in dates],
            "picks": sorted(picks, key=lambda p: (p["date"], p["start_time"], p.get("rank") or 99))}


REVIEW_SYSTEM = """You review Model Room's graded Gemini decisions for one date, to learn from them. For each pick you get the
recommendation, its evidence for and against, the sources, and what happened. Be honest and specific:
- assessment: good_call (right for the right reasons), bad_call (the evidence or reasoning was wrong), unlucky (sound
  reasoning, unlikely outcome), lucky (won despite weak reasoning).
- what_helped: research that proved useful. what_was_missed: information that mattered and was not used or available.
- wrong_assumption: an assumption that turned out wrong (empty if none). too_confident: true if the confidence was too high.
- patterns: up to 3 short lessons that generalise to future decisions (no numbers that would change a probability).
Use only what is given; do not invent facts about the games."""
REVIEW_SCHEMA = {"type": "object", "properties": {
    "patterns": {"type": "array", "items": {"type": "string"}},
    "items": {"type": "array", "items": {"type": "object", "properties": {
        "candidate_id": {"type": "string"}, "assessment": {"type": "string", "enum": ["good_call", "bad_call", "unlucky", "lucky"]},
        "what_helped": {"type": "string"}, "what_was_missed": {"type": "string"}, "wrong_assumption": {"type": "string"},
        "too_confident": {"type": "boolean"}}, "required": ["candidate_id", "assessment"]}}}, "required": ["patterns", "items"]}


def review(date: str, picks: list[dict]) -> dict | None:
    day = [p for p in picks if p["date"] == date and p["result"] in ("win", "loss", "push")]
    if not day or any(p["result"] == "pending" for p in picks if p["date"] == date):
        return None
    pack = [{k: p.get(k) for k in ("id", "game", "market", "player", "selection", "line", "model_prob", "model_pick", "evidence_quality", "summary",
                                   "evidence_for", "evidence_against", "risks", "sources", "result", "actual", "final")} for p in day]
    o = client.generate_json(REVIEW_SYSTEM, json.dumps({"date": date, "graded_picks": pack}, default=str), REVIEW_SCHEMA, max_tokens=4000)
    if not o.ok:
        return {"date": date, "status": f"unavailable: {o.reason}", "patterns": [], "items": []}
    ids = {p["id"] for p in day}
    items = [{k: (str(v)[:400] if isinstance(v, str) else v) for k, v in it.items()} for it in (o.json or {}).get("items", []) if it.get("candidate_id") in ids]
    return {"date": date, "status": "ok", "model": o.model, "patterns": [str(x)[:300] for x in (o.json or {}).get("patterns", [])][:3], "items": items}


def run(leagues=("nba", "nfl"), now: datetime | None = None, do_review: bool = True) -> dict:
    from modelroom.archive import market_snapshots as MS
    from modelroom.archive.store import from_env, reader_from_env
    now = now or datetime.now(timezone.utc)
    reader, store = reader_from_env(), from_env()
    out = {}
    gl = ledger_path("gemini_grades")
    done = {(r["game_id"], r["result"]) for r in ledger.read_series(gl)}
    for lg in leagues:
        hist, picks = build(lg, reader, now)
        try:
            prev = json.loads(reader.get(f"{PREFIX}/{lg}/history.json"))
        except Exception:  # noqa: BLE001
            prev = {}
        reviews = {r["date"]: r for r in prev.get("reviews", [])}
        made = 0
        if do_review:
            for d in sorted({p["date"] for p in picks}):
                if d in reviews and reviews[d].get("status") == "ok":
                    continue
                if made >= 2:
                    break
                rv = review(d, picks)
                if rv:
                    reviews[d] = rv
                    made += 1
        hist["reviews"] = [reviews[d] for d in sorted(reviews)][-60:]
        body = json.dumps(hist, sort_keys=True, separators=(",", ":"), default=str).encode()
        key = f"{PREFIX}/{lg}/history/history-{MS.stamp(now)}.json"
        MS.put_verified(store, reader, key, body)
        store.put(f"{PREFIX}/{lg}/history.json", body)
        rows = [{"game_id": p["id"], "model_version": "gemini-grade-1", "inputs_hash": _h([p["id"], p["result"]])[:16], "params_hash": "result",
                 "generated_at": now.isoformat(timespec="seconds"), "game_start": FAR, "league": lg, "decided_at": p["decided_at"],
                 "selection": p["selection"], "result": p["result"], "graded_after": p["start_time"]}
                for p in picks if p["result"] in ("win", "loss", "push", "void") and (p["id"], p["result"]) not in done]
        res = ledger.append_daily(gl, now, rows)
        s = hist["summary"]
        out[lg] = {"official_recommendations": len(picks), "gemini": {k: s["gemini"][k] for k in ("win", "loss", "push", "void", "pending")},
                   "model_rule": {k: s["model_rule"][k] for k in ("win", "loss", "pending")}, "new_grade_lines": res.appended, "reviews_made": made}
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="modelroom.gemini grade")
    ap.add_argument("--league", default="nba,nfl")
    ap.add_argument("--no-review", action="store_true")
    a = ap.parse_args(argv)
    lg = tuple(a.league.split(","))
    print(json.dumps(run(lg, do_review=not a.no_review), default=str))
    try:                                   # shadow comparison (Moose 2026-11-30): read-only, counts only in the log
        from . import shadow_compare
        print(json.dumps({"shadow_comparison": shadow_compare.run(leagues=lg)}, default=str))
    except Exception as e:  # noqa: BLE001
        print(f"shadow comparison not available: {type(e).__name__}")
    return 0
