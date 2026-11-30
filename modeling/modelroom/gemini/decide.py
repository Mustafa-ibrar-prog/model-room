"""Gemini-assisted decisions, recorded before games start (TEST, Moose 2026-11-30).

    python -m modelroom.gemini decide [--league nba,nfl]

At each TEST refresh, per league: build the candidates (candidates.py), collect research (research.py), and ask Gemini
ONE question covering every game in the window: which of these bets to Recommend, which to Pass or Reject, and why,
citing the research items and the model data. Gemini is not asked for a number of picks; zero is a valid answer.
The answer is checked (validate.py) and recorded:

  private R2   v1/gemini/<league>/runs/<YYYY-MM-DD>/run-<ts>.json   the whole run, write-once and read back: candidates
                                                                    with the ORIGINAL model numbers and the sportsbook
                                                                    prices, research items, Gemini's evaluations, notes
               v1/gemini/<league>/latest.json                        pointer to the newest run (what the site shows)
  public Git   preview-ledger/gemini_decisions_day_<date>.jsonl      one hash-chained line per decision, written before
                                                                    its game starts: candidate, side, decision, rank,
                                                                    evidence quality, the model's own side and chance,
                                                                    and the SHA-256 + key of the private record. No
                                                                    lines, prices or text (the repository is public).

A decision is never edited. When a later run (new injury news, a new price) changes it, a new line is written; the
official decision for a bet is the last one recorded before its game started. A bet recommended earlier and not
recommended in a later run gets a "withdrawn" line. Unchanged inputs since the last run -> no Gemini call at all.
Nothing here changes a model, a projection or a published prediction.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from modelroom.common import ledger
from modelroom.common.paths import data_root, ledger_path

from . import candidates as C
from . import client
from . import research as R
from .validate import validate

PT = ZoneInfo("America/Los_Angeles")
WINDOW_H = {"nba": 30, "nfl": 30}
MAX_CANDIDATES = 80
TOP_BY_MODEL = 50
VERSION = "gemini-decision-1"
PREFIX = "v1/gemini"

SYSTEM = """You are Model Room's decision-maker for NBA and NFL bets. You decide which bets to recommend.

You receive:
- CANDIDATES: bets with a real sportsbook line. Each has Model Room's statistical numbers (projection, the model's
  chance for each side at that line, the no-vig market chance, edge = model minus market), the model's own pick and rank,
  player context (recent games, minutes/targets, opponent defense) and the sportsbook price.
- RESEARCH: items our pipeline collected (official injury report, ESPN injury and news, weather), each with an id (r1...),
  source, time and status: confirmed / unconfirmed / conflicting / reported.
- LESSONS: what past graded decisions showed (may be empty).

How to decide:
- Judge each bet yourself. You may agree with the model, disagree, pick the other side, or pick a bet the model ranked low.
- Look for what the model may have missed: injuries and lineup changes, minutes restrictions, role changes, teammates
  returning, back-to-backs, blowout risk, weather, misleading recent form, a market move with a credible reason.
- Recommend only when several independent pieces of evidence point the same way and nothing important contradicts them.
  Quality over quantity: zero, one or three recommendations are all fine. Never recommend to fill a quota.
- Pass when evidence is thin, stale, unconfirmed or conflicting on something that matters. Reject when the evidence
  points against the bet.
- The model's probability is the calibrated number; you do not replace it. If you think it is wrong, say which way and
  why in proposed_adjustment (a probability there is optional and will be treated as unvalidated).
- A player listed Out on a confirmed source must never be recommended.

Rules for what you write:
- Use ONLY the candidates and research given. Do not invent statistics, prices, probabilities, injuries, lineups,
  quotes or sources. Every claim cites research ids and/or "model", "market" or "stats" (candidate data).
- Every number you write must appear in the candidate data or in a research item you cite.
- You cannot browse the web. If something important is unknown (e.g. tonight's lineup not announced), say so.
- Plain, short sentences a sports fan understands. No hype, no guarantees.
- Return an evaluation for EVERY candidate with model_rank 1 to 15, and for any other candidate you recommend or reject.
  Each evaluation names the side you considered (selection) even when you pass or reject. Unmentioned candidates count
  as Pass. Give each evaluation at least one evidence_for or evidence_against claim with citations.
- rank: 1 = your strongest recommendation across all games."""

CLAIM = {"type": "object", "properties": {"text": {"type": "string"}, "cites": {"type": "array", "items": {"type": "string"}}}, "required": ["text", "cites"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "slate_notes": {"type": "string"},
        "information_gaps": {"type": "array", "items": {"type": "string"}},
        "evaluations": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "candidate_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["recommend", "pass", "reject"]},
                "selection": {"type": "string", "enum": ["home", "away", "over", "under"]},
                "rank": {"type": "integer"},
                "evidence_quality": {"type": "string", "enum": ["high", "medium", "low"]},
                "summary": {"type": "string"},
                "evidence_for": {"type": "array", "items": CLAIM},
                "evidence_against": {"type": "array", "items": CLAIM},
                "research_findings": {"type": "array", "items": CLAIM},
                "risks": {"type": "array", "items": {"type": "string"}},
                "model_missing": {"type": "string"},
                "disagrees_with_model": {"type": "boolean"},
                "proposed_adjustment": {"type": "object", "properties": {
                    "direction": {"type": "string", "enum": ["higher", "lower", "none"]},
                    "probability": {"type": "number"}, "reason": {"type": "string"}}, "required": ["direction", "reason"]},
            },
            "required": ["candidate_id", "decision", "selection", "evidence_quality", "summary", "evidence_for", "evidence_against", "risks"],
        }},
    },
    "required": ["evaluations"],
}


def _h(x) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True, default=str).encode()).hexdigest()


def _load(name: str) -> dict:
    f = data_root() / "published" / name
    return json.loads(f.read_text()) if f.exists() else {}


def _reader():
    from modelroom.archive.store import reader_from_env
    return reader_from_env()


def _store():
    from modelroom.archive.store import from_env
    return from_env()


def prop_views(reader, league: str, dates: list[str]) -> dict[str, dict]:
    from modelroom.archive import market_snapshots as MS
    pre = MS.PREFIX if league == "nba" else MS.NFL_PREFIX
    out = {}
    for d in dates:
        lat = MS.read_latest(reader, d, pre)
        if lat:
            try:
                out[d] = json.loads(reader.get(lat["view"]))
            except Exception:  # noqa: BLE001
                pass
    return out


def game_lines_view(reader, league: str) -> dict | None:
    try:
        p = json.loads(reader.get(f"v1/market-snapshots/{league}/game-lines/latest.json"))
        return json.loads(reader.get(p["view"]))
    except Exception:  # noqa: BLE001
        return None


def trim(cands: list[dict]) -> list[dict]:
    """Everything the model ranks in its top TOP_BY_MODEL, then an even spread of the rest (so Gemini also sees bets
    the model did not rank highly), at most MAX_CANDIDATES. Game lines are always kept."""
    games = [c for c in cands if c["kind"] == "game"]
    props = sorted([c for c in cands if c["kind"] == "prop"], key=lambda c: c["model_rank"])
    room = max(0, MAX_CANDIDATES - len(games))
    if len(props) <= room:
        return games + props
    top, rest = props[: min(TOP_BY_MODEL, room)], props[min(TOP_BY_MODEL, room):]
    k = room - len(top)
    step = max(1, len(rest) // max(1, k))
    return games + top + rest[::step][:k]


def lessons(reader, league: str, now: datetime) -> list[str]:
    """The last two weeks' review patterns (written by grade.py after games are graded). Words only, never numbers
    that change a probability."""
    out = []
    try:
        hist = json.loads(reader.get(f"{PREFIX}/{league}/history.json"))
    except Exception:  # noqa: BLE001
        return out
    cut = (now - timedelta(days=14)).date().isoformat()
    for r in hist.get("reviews", []):
        if r.get("date", "") >= cut:
            out += [p for p in r.get("patterns", [])][:3]
    s = (hist.get("summary") or {}).get("by_confidence") or {}
    for q in ("high", "medium", "low"):
        x = s.get(q)
        if x and x.get("graded"):
            out.append(f"Graded so far at {q} evidence quality: {x['hit']}-{x['miss']}" + (f" ({x['push']} push)" if x.get("push") else ""))
    return out[:10]


def build(league: str, now: datetime, reader) -> dict:
    board = _load(f"{league}.json")
    props_board = _load(f"{league}_props.json")
    evidence = _load(f"evidence_{league}.json")
    injuries = _load(f"injuries_live_{league}.json")
    end = now + timedelta(hours=WINDOW_H[league])
    games = [{"game_id": str(g["game_id"]), "start_time": g["start_time"], "home": g["home"]["abbr"], "away": g["away"]["abbr"]}
             for g in board.get("upcoming", []) if g.get("start_time") and now < datetime.fromisoformat(g["start_time"]) <= end]
    gids = {g["game_id"] for g in games}
    if not games:
        return {"games": [], "candidates": [], "research": None}
    dates = sorted({datetime.fromisoformat(g["start_time"]).astimezone(PT).date().isoformat() for g in games})
    gl = game_lines_view(reader, league) if reader else None
    cands = [c for c in C.game_candidates(league, board, gl, now) if c["game_id"] in gids]
    pv = prop_views(reader, league, dates) if reader else {}
    cands += [c for c in C.prop_candidates(league, props_board, pv, evidence, now) if c["game_id"] in gids]
    C.model_rank(cands)
    cands = trim(cands)
    names = {c["player"] for c in cands if c["kind"] == "prop"}
    team_names = {g[k]["name"] for g in board.get("upcoming", []) if str(g["game_id"]) in gids for k in ("home", "away") if g[k].get("name")}
    res = R.collect(league, games, injuries, evidence, names, team_names, now)
    return {"games": games, "candidates": cands, "research": res, "model_versions": {"games": (board.get("model") or {}).get("version"),
            "props": (props_board.get("model") or {}).get("version")}}


def _pack(league: str, b: dict, les: list[str]) -> str:
    def c_view(c):
        x = {k: v for k, v in c.items() if k not in ("league", "price_source", "start_time")}
        x["start_pt"] = datetime.fromisoformat(c["start_time"]).astimezone(PT).strftime("%a %-I:%M %p PT")
        x["price_books"] = c["price_source"].get("books")
        return x
    research = [{k: v for k, v in it.items() if k not in ("retrieved",) and v not in (None, [], "")} for it in b["research"]["items"]]
    return json.dumps({"league": league.upper(), "now_utc": datetime.now(timezone.utc).isoformat(timespec="minutes"),
                       "CANDIDATES": [c_view(c) for c in b["candidates"]], "RESEARCH": research, "RESEARCH_ERRORS": b["research"]["errors"],
                       "LESSONS": les}, separators=(",", ":"), default=str)


def _last_run(reader, league: str) -> dict | None:
    try:
        p = json.loads(reader.get(f"{PREFIX}/{league}/latest.json"))
        return json.loads(reader.get(p["run"]))
    except Exception:  # noqa: BLE001
        return None


def public_rows(run: dict, key: str, sha: str, prior_recommended: set[str]) -> list[dict]:
    """One public ledger line per explicit decision, plus 'withdrawn' for earlier recommendations dropped now."""
    cands = {c["id"]: c for c in run["candidates"]}
    rows, mentioned = [], set()
    for e in run["evaluations"]:
        c = cands[e["candidate_id"]]
        mentioned.add(c["id"])
        sel = e.get("selection")
        rows.append(_row(run, c, e["decision"], sel, e.get("rank"), e["evidence_quality"], key, sha, e))
    for cid in prior_recommended - mentioned:
        if cid in cands:
            rows.append(_row(run, cands[cid], "withdrawn", None, None, None, key, sha, {"candidate_id": cid}))
    return rows


def _row(run, c, decision, sel, rank, quality, key, sha, e) -> dict:
    side = c["sides"].get(sel) if sel else None
    body = {"candidate": c["id"], "decision": decision, "selection": sel, "run": run["run_at"]}
    return {"game_id": c["id"], "model_version": f"{VERSION}/{run.get('gemini_model') or 'none'}", "inputs_hash": _h(e)[:16], "params_hash": _h(body)[:16],
            "generated_at": run["run_at"], "game_start": c["start_time"], "league": c["league"], "event_game_id": c["game_id"],
            "market": c["market"], "kind": c["kind"], "player": c.get("player"), "team": c.get("team"), "game": c["game"],
            "decision": decision, "selection": sel, "rank": rank, "evidence_quality": quality,
            "model_side_prob": None if not side else side.get("model_prob"), "model_pick": c.get("model_pick"), "model_rank": c.get("model_rank"),
            "agrees_with_model": None if not sel else sel == c.get("model_pick"), "private_key": key, "private_sha256": sha}


def official(rows: list[dict], now: datetime | None = None) -> dict[str, dict]:
    """Last public decision recorded before each bet's game started (the official one)."""
    out: dict[str, dict] = {}
    for r in sorted(rows, key=lambda r: r["generated_at"]):
        if r["generated_at"] < r["game_start"]:
            out[r["game_id"]] = r
    return out


def run(leagues=("nba", "nfl"), now: datetime | None = None, store=None, reader=None, write: bool = True) -> dict:
    from modelroom.archive import market_snapshots as MS
    now = now or datetime.now(timezone.utc)
    reader = reader if reader is not None else _reader()
    store = store if store is not None else (_store() if write else None)
    out = {}
    pub = ledger_path("gemini_decisions")
    pub_rows = ledger.read_series(pub)
    for lg in leagues:
        b = build(lg, now, reader)
        if not b["candidates"]:
            out[lg] = {"status": "no candidates", "games": len(b["games"])}
            continue
        les = lessons(reader, lg, now)
        pack = _pack(lg, b, les)
        in_hash = _h({"c": [{k: c[k] for k in ("id", "line", "sides")} for c in b["candidates"]],
                      "r": [{k: it.get(k) for k in ("text", "status", "published")} for it in b["research"]["items"]], "l": les})
        last = _last_run(reader, lg)
        if last and last.get("input_hash") == in_hash and last.get("status") == "ok":
            out[lg] = {"status": "unchanged since the last run: no Gemini call", "candidates": len(b["candidates"])}
            continue
        o = client.generate_json(SYSTEM, pack, SCHEMA, max_tokens=12000)
        cmap = {c["id"]: c for c in b["candidates"]}
        evals, notes = validate(o.json if o.ok else {}, cmap, b["research"]["items"]) if o.ok else ([], [])
        run_rec = {"league": lg, "version": VERSION, "run_at": now.isoformat(timespec="seconds"), "status": "ok" if o.ok else f"unavailable: {o.reason}",
                   "gemini_model": o.model or None, "usage": o.usage, "latency_s": o.latency_s, "input_hash": in_hash,
                   "web_search": "on" if client.search_enabled() else "off", "grounding": o.grounding,
                   "model_versions": b["model_versions"], "games": b["games"], "candidates": b["candidates"], "research": b["research"],
                   "lessons": les, "evaluations": evals, "slate_notes": (o.json or {}).get("slate_notes", "")[:800] if o.ok else "",
                   "information_gaps": [str(x)[:300] for x in ((o.json or {}).get("information_gaps") or [])][:10] if o.ok else [],
                   "validator_notes": notes}
        must = {c["id"] for c in b["candidates"] if c.get("model_rank", 99) <= 15}
        missing = must - {e["candidate_id"] for e in evals}
        if o.ok and missing:
            notes.append(f"Gemini did not evaluate {len(missing)} of the model's top {len(must)} bets (they count as Pass)")
            run_rec["validator_notes"] = notes
        summary = {"status": run_rec["status"], "model": o.model, "candidates": len(b["candidates"]), "research_items": len(b["research"]["items"]),
                   "research_errors": len(b["research"]["errors"]), "recommended": sum(e["decision"] == "recommend" for e in evals),
                   "evaluated": len(evals), "validator_notes": len(notes), "tokens": o.usage}
        if not write:
            out[lg] = {**summary, "run": run_rec}
            continue
        body = json.dumps(run_rec, sort_keys=True, separators=(",", ":"), default=str).encode()
        day = now.astimezone(PT).date().isoformat()
        key = f"{PREFIX}/{lg}/runs/{day}/run-{MS.stamp(now)}.json"
        put = MS.put_verified(store, reader, key, body)
        if o.ok:
            store.put(f"{PREFIX}/{lg}/latest.json", json.dumps({"run": key, "sha256": put["sha256"], "run_at": run_rec["run_at"]}).encode())
            prior = {gid for gid, r in official([r for r in pub_rows if r.get("league") == lg]).items() if r["decision"] == "recommend" and r["game_start"] > run_rec["run_at"]}
            rows = public_rows(run_rec, key, put["sha256"], prior)
            res = ledger.append_daily(pub, now, rows)
            summary["public_lines"] = res.appended
        else:
            # keep showing the last good run; this failed attempt is still kept privately for the audit trail
            store.put(f"{PREFIX}/{lg}/last_attempt.json", json.dumps({"run": key, "status": run_rec["status"], "run_at": run_rec["run_at"]}).encode())
        out[lg] = summary
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="modelroom.gemini decide")
    ap.add_argument("--league", default="nba,nfl")
    a = ap.parse_args(argv)
    print(json.dumps(run(tuple(a.league.split(","))), default=str))
    return 0
