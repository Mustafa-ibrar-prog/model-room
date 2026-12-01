"""Read-only audit of the AI decision engine (TEST, Moose 2026-11-30): independence, Over/Under balance, evidence quality.

    python -m modelroom.gemini.audit [--since 2026-11-30]

Reads the private game runs (R2, read-only token) and the public decision ledger. Changes nothing, calls no AI.
The output goes to PUBLIC workflow logs, so it prints only counts, rates and text patterns with every number replaced
by '#' and every capitalised word after the first replaced by 'X': no lines, prices, player names or player-line pairs.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict

from modelroom.common import ledger
from modelroom.common.paths import ledger_path

FACTORS = {
    "minutes / role": r"minute|role|starter|start|rotation|snap|usage|bench",
    "recent form": r"last (?:5|10|15)|recent|averag|form|streak|games",
    "matchup / defense": r"defen|matchup|opponent|allow|rank",
    "injuries / absences": r"injur|out\b|questionable|absen|missing|ruled|return",
    "model projection": r"model|project|probabil|chance|edge|range",
    "rest / schedule": r"rest|back-to-back|b2b|travel|schedule",
    "pace / game script": r"pace|blowout|spread|total|script|tempo",
    "price / market": r"price|market|odds|implied|line",
    "weather": r"wind|weather|rain|snow",
}


COMMON = {"The", "He", "His", "Model", "Season", "Hit", "Averages", "Averaging", "Recent", "Opponent", "Over", "Under", "Projected",
          "Minutes", "Blowout", "Steals", "Blocks", "Shooting", "Limited", "Strong", "High", "Solid", "Has", "Is", "With", "In", "A", "No"}


def mask(t: str) -> str:
    """Numbers -> '#', every capitalised word -> 'X' unless it is a common sentence word (names never reach the logs)."""
    t = re.sub(r"\d+(?:\.\d+)?%?", "#", t)
    return " ".join("X" if x[:1].isupper() and x.strip(".,;:") not in COMMON else x for x in t.split())


def bucket(p):
    if p is None:
        return "none"
    for lo in (0.8, 0.7, 0.65, 0.6, 0.55, 0.5):
        if p >= lo:
            return f"{int(lo * 100)}%+"
    return "<50%"


def factors(texts: list[str]) -> set[str]:
    t = " ".join(texts).lower()
    return {k for k, rx in FACTORS.items() if re.search(rx, t)}


def run(since: str) -> dict:
    from modelroom.archive.store import reader_from_env
    rd = reader_from_env()
    runs = []
    for lg in ("nba", "nfl"):
        for k in rd.list(f"v1/gemini/{lg}/games/"):
            d = k.split("/")[4] if len(k.split("/")) > 4 else ""
            if d >= since and "/run-" in k:
                try:
                    r = json.loads(rd.get(k))
                except Exception:  # noqa: BLE001
                    continue
                if str(r.get("version", "")) >= "ai-decision-3":
                    r["_key"] = k
                    runs.append(r)
    # newest run per game for the opportunity-level view
    latest = {}
    for r in sorted(runs, key=lambda r: r["run_at"]):
        latest[(r["league"], r["game"]["game_id"])] = r
    O = []                                                   # one row per evaluated opportunity (latest run per game)
    for r in latest.values():
        cm = {c["id"]: c for c in r["candidates"]}
        for e in r["evaluations"]:
            c = cm.get(e["candidate_id"])
            if not c:
                continue
            mp = c.get("model_pick")
            lean = e.get("selection")
            O.append({"league": r["league"], "kind": c["kind"], "market": c["market"], "line_kind": c.get("line_kind"), "model_pick": mp,
                      "model_pick_prob": (c["sides"].get(mp) or {}).get("model_prob") if mp else None,
                      "over_prob": (c["sides"].get("over") or {}).get("model_prob"), "lean": lean, "decision": e["decision"],
                      "not_evaluated": bool(e.get("not_evaluated")), "quality": e.get("evidence_quality"),
                      "line_vs_mean": None if c["kind"] != "prop" or c["model"].get("mean") is None or c["line"] is None else
                      ("below" if c["line"] < c["model"]["mean"] else "above" if c["line"] > c["model"]["mean"] else "equal"),
                      "skew": None if c["kind"] != "prop" or c["model"].get("median") is None or c["model"].get("mean") is None else
                      ("mean>median" if c["model"]["mean"] > c["model"]["median"] else "mean<median" if c["model"]["mean"] < c["model"]["median"] else "equal")})
    ev = [o for o in O if not o["not_evaluated"]]
    out: dict = {"runs_read": len(runs), "games_latest": len(latest), "opportunities_latest": len(O), "evaluated_latest": len(ev)}

    # ---- 1. independence
    lean_vs = Counter("same as model" if o["lean"] == o["model_pick"] else "other side" if o["lean"] else "no side" for o in ev)
    rec_by_prob = {}
    for b in ("<50%", "50%+", "55%+", "60%+", "65%+", "70%+", "80%+"):
        xs = [o for o in ev if bucket(o["model_pick_prob"]) == b]
        rec_by_prob[b] = {"opportunities": len(xs), "recommended": sum(o["decision"] == "recommend" for o in xs),
                          "rate": round(sum(o["decision"] == "recommend" for o in xs) / len(xs), 3) if xs else None}
    hi = [o for o in ev if (o["model_pick_prob"] or 0) >= 0.65]
    out["independence"] = {
        "lean_vs_model_on_all_evaluated": dict(lean_vs),
        "recommend_rate_by_model_pick_probability": rec_by_prob,
        "passes_on_model_sides_at_65pct_plus": sum(o["decision"] == "pass" for o in hi), "of": len(hi),
        "recommendations_against_model": sum(o["decision"] == "recommend" and o["lean"] != o["model_pick"] for o in ev)}

    # ---- 2. Over/Under
    props = [o for o in ev if o["kind"] == "prop"]
    def ou(rows, key):
        return dict(Counter(o[key] for o in rows))
    strong = [o for o in props if (o["model_pick_prob"] or 0) >= 0.57]
    rate_side = {}
    for side in ("over", "under"):
        for b in ("55%+", "60%+", "65%+", "70%+", "80%+"):
            xs = [o for o in props if o["model_pick"] == side and bucket(o["model_pick_prob"]) == b]
            rate_side[f"{side} {b}"] = f"{sum(o['decision'] == 'recommend' for o in xs)}/{len(xs)}"
    out["over_under"] = {
        "model_pick_side_all_props": ou(props, "model_pick"),
        "model_pick_side_by_line_kind": {lk: ou([o for o in props if o["line_kind"] == lk], "model_pick") for lk in ("book", "model_threshold")},
        "model_pick_side_when_model_prob_57pct_plus": ou(strong, "model_pick"),
        "threshold_position_vs_model_mean (model thresholds)": ou([o for o in props if o["line_kind"] == "model_threshold"], "line_vs_mean"),
        "distribution_skew (props)": ou(props, "skew"),
        "ai_recommend_rate_by_side_and_model_prob (rec/opportunities)": rate_side,
        "ai_lean_side_all_props": ou(props, "lean"),
        "by_market_model_pick_over_share": {m: f"{sum(o['model_pick'] == 'over' for o in xs)}/{len(xs)}" for m, xs in
                                            sorted(((m, [o for o in props if o['market'] == m]) for m in {o['market'] for o in props}), key=lambda t: -len(t[1]))},
    }

    # ---- 3. quality of the recommendations recorded in the public ledger (versions 3 and 4)
    pub = [r for r in ledger.read_series(ledger_path("gemini_decisions")) if str(r.get("model_version", "")) >= "ai-decision-3" and r.get("decision") == "recommend"]
    by_key = {r["_key"]: r for r in runs}
    recs = []
    for p in pub:
        r = by_key.get(p["private_key"])
        if not r:
            continue
        e = next((x for x in r["evaluations"] if x["candidate_id"] == p["game_id"]), None)
        c = next((x for x in r["candidates"] if x["id"] == p["game_id"]), None)
        if e and c:
            recs.append((p, c, e))
    n = len(recs)
    claims_for = [x for _, _, e in recs for x in e.get("evidence_for", [])]
    claims_against = [x for _, _, e in recs for x in e.get("evidence_against", [])]
    cite_kind = Counter("research" if i.startswith("r") else i for x in claims_for for i in (x.get("cites") or ["none"]))
    fct = [factors([x["text"] for x in e.get("evidence_for", [])] + [e.get("summary") or ""]) for _, _, e in recs]
    templ = Counter(mask(x["text"]) for x in claims_for)
    templ_against = Counter(mask(x["text"]) for x in claims_against)
    risks = Counter(mask(r) for _, _, e in recs for r in e.get("risks", []))
    out["recommendations"] = {
        "recorded_lines": len(pub), "matched_to_private_runs": n,
        "distinct_bets": len({p["game_id"] for p, _, _ in recs}),
        "evidence_quality": dict(Counter(e["evidence_quality"] for _, _, e in recs)),
        "line_kind": dict(Counter(c.get("line_kind") for _, c, _ in recs)),
        "model_prob_of_side": dict(Counter(bucket(c["sides"][e["selection"]]["model_prob"]) for _, c, e in recs)),
        "evidence_for_claims_per_rec": dict(Counter(len(e.get("evidence_for", [])) for _, _, e in recs)),
        "evidence_against_claims_per_rec": dict(Counter(len(e.get("evidence_against", [])) for _, _, e in recs)),
        "risks_per_rec": dict(Counter(len(e.get("risks", [])) for _, _, e in recs)),
        "citations_in_evidence_for": dict(cite_kind),
        "recs_citing_any_research_item": sum(any(i.startswith("r") for x in e.get("evidence_for", []) + e.get("evidence_against", []) for i in x.get("cites", [])) for _, _, e in recs),
        "distinct_factor_types_per_rec": dict(Counter(len(f) for f in fct)),
        "factor_type_frequency": dict(Counter(k for f in fct for k in f)),
        "top_evidence_for_patterns": templ.most_common(12),
        "top_evidence_against_patterns": templ_against.most_common(8),
        "top_risk_patterns": risks.most_common(8),
        "proposed_adjustment_direction": dict(Counter((e.get("proposed_adjustment") or {}).get("direction", "none") for _, _, e in recs)),
        "model_missing_filled": sum(bool(e.get("model_missing")) for _, _, e in recs),
        "summary_repeated_patterns": Counter(mask(e.get("summary") or "") for _, _, e in recs).most_common(5),
    }

    # ---- 4. graded results so far (history.json; written by grade.py)
    res = {}
    for lg in ("nba", "nfl"):
        try:
            h = json.loads(rd.get(f"v1/gemini/{lg}/history.json"))
        except Exception:  # noqa: BLE001
            res[lg] = "no history yet"
            continue
        s = h.get("summary", {})
        pick = lambda r: {k: (r or {}).get(k) for k in ("win", "loss", "push", "void", "pending", "graded", "hit_rate", "expected", "units", "priced")}  # noqa: E731
        res[lg] = {"ai": pick(s.get("gemini")), "model_same_bets": pick(s.get("model_same")), "model_rule": pick(s.get("model_rule")),
                   "by_price": {k: pick(v) for k, v in (s.get("by_price") or {}).items()}}
    out["graded"] = res
    try:
        out["shadow_comparison"] = json.loads(rd.get("v1/gemini/shadow/comparison.json"))
    except Exception:  # noqa: BLE001
        out["shadow_comparison"] = "not written yet"
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="modelroom.gemini.audit")
    ap.add_argument("--since", default="2026-11-30")
    a = ap.parse_args(argv)
    out = run(a.since)
    for k, v in out.items():
        print(f"== {k}")
        print(json.dumps(v, indent=1, default=str) if isinstance(v, (dict, list)) else v)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
