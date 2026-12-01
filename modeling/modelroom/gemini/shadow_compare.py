"""Live vs shadow A / B / C on identical games (TEST, Moose 2026-11-30). Read-only; no AI calls.

A game counts only when the LAST pre-game run of live and of every shadow come from the same refresh (same moment, same
inputs). On those games, each version's official recommendations (the last decision before the start) are graded with
the same settle rules as live, and compared on: number of recommendations, Over/Under (and home/away) split, agreement
with the original model, independent disagreements and how they did, evidence quality (labels and measured features),
hit rate with a 95% interval, model-expected vs actual, NBA vs NFL, props vs game lines, priced vs model-only. Every
pick is pre-game and graded afterwards, so the comparison is chronological and out-of-sample by construction.

Second view (approved by Moose 2026-12-01; analysis only): SAME-REFRESH comparisons. Every refresh in which live, A, B
and C all decided the same game at the same moment is a controlled comparison, even when it was not the last refresh
before the start. Each version's recommendations from those refreshes are graded with the same rules; a bet a version
recommended in several such refreshes counts once (its last same-refresh decision). Reported separately from the
official final-pick numbers above, which stay exactly as they are.

Output: private R2 v1/gemini/shadow/comparison.json (read by the audit workflow, which prints aggregates only).
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone

from modelroom.common import ledger
from modelroom.common.paths import ledger_path

from . import grade as G
from .audit import factors
from .decide import official

VERSIONS = {"live": "ai-decision-4", "A": "shadow-A-1", "B": "shadow-B-1", "C": "shadow-C-1"}


def _ver(r: dict) -> str | None:
    v = str(r.get("model_version", "")).split("/")[0]
    return next((k for k, x in VERSIONS.items() if x == v), None)


def compare(league: str, reader, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    rows = [r for r in ledger.read_series(ledger_path("gemini_decisions")) + ledger.read_series(ledger_path("gemini_shadow_decisions"))
            if r.get("league") == league and _ver(r)]
    pre = [r for r in rows if r["generated_at"] < r["game_start"]]
    last_run: dict[tuple, dict] = {}
    for r in sorted(pre, key=lambda r: r["generated_at"]):
        if r.get("kind") == "game_run":
            last_run[(_ver(r), r["event_game_id"])] = r
    games = {g for (_, g) in last_run}
    matched = {g for g in games if all((v, g) in last_run for v in VERSIONS) and len({last_run[(v, g)]["generated_at"] for v in VERSIONS}) == 1}
    finals, stats = G.finals(league)
    cache: dict = {}
    out = {"league": league, "generated_at": now.isoformat(timespec="seconds"), "games_with_any_version": len(games), "matched_games": len(matched), "versions": {}}
    for v in VERSIONS:
        off = official([r for r in pre if _ver(r) == v and r.get("event_game_id") in matched])
        picks = []
        for cid, r in off.items():
            if r["decision"] != "recommend":
                continue
            run = G._load_run(reader, r["private_key"], cache)
            c = next((x for x in (run or {}).get("candidates", []) if x["id"] == cid), None)
            e = next((x for x in (run or {}).get("evaluations", []) if x["candidate_id"] == cid), None)
            if not c or not e:
                continue
            sel = r["selection"]
            s = c["sides"][sel]
            res = G.settle(c, sel, finals, stats)[0]
            priced = c.get("line_kind") == "book"
            picks.append({"result": res, "model_prob": s.get("model_prob"), "units": G.units(res, s.get("price")) if priced else None,
                          "league": league, "kind": c["kind"], "priced": priced, "side": sel, "agrees": sel == c.get("model_pick"),
                          "quality": e.get("evidence_quality"), "market": c["market"],
                          "claims_for": len(e.get("evidence_for", [])), "claims_against": len(e.get("evidence_against", [])),
                          "counter": bool(e.get("strongest_counter")) or bool(e.get("evidence_against")),
                          "cites_research": any(i.startswith("r") for x in e.get("evidence_for", []) + e.get("evidence_against", []) for i in x.get("cites", [])),
                          "factor_types": len(factors([x["text"] for x in e.get("evidence_for", [])] + [e.get("summary") or ""]) - {"model projection"}) + 1})
        # what each version was offered on the matched games (C differs: median thresholds)
        offered = Counter()
        for g in matched:
            run = G._load_run(reader, last_run[(v, g)]["private_key"], cache)
            for c in (run or {}).get("candidates", []):
                if c["kind"] == "prop" and c.get("model_pick"):
                    offered[c["model_pick"]] += 1
            for e in (run or {}).get("evaluations", []):
                offered["evaluated"] += not e.get("not_evaluated")
                offered["opportunities"] += 1
        split = lambda xs: {k: G.record([p for p in picks if xs(p) == k]) for k in sorted({xs(p) for p in picks}, key=str)}  # noqa: E731
        out["versions"][v] = {
            "recommendations": len(picks),
            "sides": dict(Counter(p["side"] for p in picks)),
            "agrees_with_model": sum(p["agrees"] for p in picks), "disagrees_with_model": sum(not p["agrees"] for p in picks),
            "disagreements_record": G.record([p for p in picks if not p["agrees"]]),
            "evidence_quality": dict(Counter(p["quality"] for p in picks)),
            "evidence_features": {"mean_claims_for": round(sum(p["claims_for"] for p in picks) / len(picks), 2) if picks else None,
                                  "share_with_counter_argument": round(sum(p["counter"] for p in picks) / len(picks), 3) if picks else None,
                                  "share_citing_research": round(sum(p["cites_research"] for p in picks) / len(picks), 3) if picks else None,
                                  "mean_distinct_factor_types": round(sum(p["factor_types"] for p in picks) / len(picks), 2) if picks else None},
            "record": G.record(picks),
            "by_kind": split(lambda p: "player props" if p["kind"] == "prop" else "game lines"),
            "by_price": split(lambda p: "priced" if p["priced"] else "model-only"),
            "by_quality": split(lambda p: p["quality"]),
            "by_agreement": split(lambda p: "agrees" if p["agrees"] else "disagrees"),
            "offered_on_matched_games": {"model_side_over": offered["over"], "model_side_under": offered["under"],
                                         "opportunities": offered["opportunities"], "evaluated": offered["evaluated"]},
        }
    return out


def _features(e: dict) -> dict:
    return {"claims_for": len(e.get("evidence_for", [])),
            "counter": bool(e.get("strongest_counter")) or bool(e.get("evidence_against")),
            "cites_research": any(i.startswith("r") for x in e.get("evidence_for", []) + e.get("evidence_against", []) for i in x.get("cites", [])),
            "factor_types": len(factors([x["text"] for x in e.get("evidence_for", [])] + [e.get("summary") or ""]) - {"model projection"}) + 1}


def _block(picks: list[dict]) -> dict:
    split = lambda f: {k: G.record([p for p in picks if f(p) == k]) for k in sorted({f(p) for p in picks}, key=str)}  # noqa: E731
    n = len(picks)
    return {"recommendations": n, "record": G.record(picks),
            "agrees_with_model": sum(p["agrees"] for p in picks), "disagrees_with_model": sum(not p["agrees"] for p in picks),
            "disagreements_record": G.record([p for p in picks if not p["agrees"]]),
            "by_side": split(lambda p: p["side"]), "by_kind": split(lambda p: "player props" if p["kind"] == "prop" else "game lines"),
            "by_price": split(lambda p: "priced" if p["priced"] else "model-only"), "by_quality": split(lambda p: p["quality"]),
            "by_market": split(lambda p: p["market"]),
            "evidence_features": {"mean_claims_for": round(sum(p["claims_for"] for p in picks) / n, 2) if n else None,
                                  "share_with_counter_argument": round(sum(p["counter"] for p in picks) / n, 3) if n else None,
                                  "share_citing_research": round(sum(p["cites_research"] for p in picks) / n, 3) if n else None,
                                  "mean_distinct_factor_types": round(sum(p["factor_types"] for p in picks) / n, 2) if n else None}}


def same_refresh(league: str, reader, cache: dict | None = None) -> dict:
    """Controlled comparisons: every pre-game refresh where all four versions decided the same game at the same moment."""
    cache = cache if cache is not None else {}
    rows = [r for r in ledger.read_series(ledger_path("gemini_decisions")) + ledger.read_series(ledger_path("gemini_shadow_decisions"))
            if r.get("league") == league and _ver(r) and r.get("kind") == "game_run" and r["generated_at"] < r["game_start"]]
    by_moment: dict[tuple, dict] = defaultdict(dict)
    for r in rows:
        by_moment[(r["event_game_id"], r["generated_at"])][_ver(r)] = r
    moments = {k: v for k, v in by_moment.items() if all(x in v for x in VERSIONS)}
    finals, stats = G.finals(league)
    out = {"refreshes": len(moments), "games": len({g for g, _ in moments}), "versions": {}}
    for v in VERSIONS:
        last: dict[str, dict] = {}                     # candidate -> its last same-refresh recommendation
        offered = Counter()
        for (g, t), runs in sorted(moments.items(), key=lambda kv: kv[0][1]):
            run = G._load_run(reader, runs[v]["private_key"], cache)
            if not run:
                continue
            cm = {c["id"]: c for c in run.get("candidates", [])}
            for e in run.get("evaluations", []):
                offered["opportunities"] += 1
                offered["evaluated"] += not e.get("not_evaluated")
                c = cm.get(e["candidate_id"])
                if c and c["kind"] == "prop" and c.get("model_pick"):
                    offered[f"model_side_{c['model_pick']}"] += 1
                if e["decision"] != "recommend" or not c:
                    continue
                sel = e["selection"]
                s = c["sides"][sel]
                res = G.settle(c, sel, finals, stats)[0]
                priced = c.get("line_kind") == "book"
                last[c["id"]] = {"result": res, "model_prob": s.get("model_prob"), "units": G.units(res, s.get("price")) if priced else None,
                                 "kind": c["kind"], "priced": priced, "side": sel, "agrees": sel == c.get("model_pick"), "quality": e.get("evidence_quality"),
                                 "market": c["market"], **_features(e)}
        out["versions"][v] = {**_block(list(last.values())), "offered": dict(offered)}
    return out


def run(reader=None, store=None, leagues=("nba", "nfl")) -> dict:
    from modelroom.archive.store import from_env, reader_from_env
    reader = reader or reader_from_env()
    store = store or from_env()
    res = {lg: {**compare(lg, reader), "same_refresh": same_refresh(lg, reader)} for lg in leagues}
    store.put("v1/gemini/shadow/comparison.json", json.dumps(res, sort_keys=True, default=str).encode())
    return {lg: {"matched_games": r["matched_games"], **{v: {"recs": x["recommendations"], "graded": x["record"]["graded"], "pending": x["record"]["pending"]}
                                                        for v, x in r["versions"].items()},
                 "same_refresh": {"refreshes": r["same_refresh"]["refreshes"], "games": r["same_refresh"]["games"],
                                  **{v: {"recs": x["recommendations"], "graded": x["record"]["graded"]} for v, x in r["same_refresh"]["versions"].items()}}}
            for lg, r in res.items()}
