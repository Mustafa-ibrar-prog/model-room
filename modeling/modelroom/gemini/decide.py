"""Model Room AI decisions, recorded before games start (TEST, Moose 2026-11-30; direction correction the same day).

    python -m modelroom.gemini decide [--league nba,nfl]

The statistical engines generate the data; the AI studies it, reads the research and makes the final decision on
EVERY supported opportunity (candidates.py: every game line and every player-stat the active models publish, priced or
model-only). Per refresh:

  1. For each game starting in the next WINDOW_H hours: one AI request with the game's model numbers, every player's
     model inputs and recent games, every opportunity with BOTH sides (the model's chance for each, the price when a real
     one exists), and the research for that game (research.py). The AI must return a decision for every opportunity:
     recommend a side, or pass (with the side it leans to and why). Coverage is measured; anything it skips is recorded
     as "not evaluated" (a pass), never guessed.
  2. One more request ranks every current recommendation across the NBA and NFL slate together.

A game is asked again only when its inputs changed AND (it starts within REFRESH_SOON_H hours OR its last decision is
older than REFRESH_STALE_H hours); at most MAX_CALLS_PER_RUN game requests per refresh and DAILY_CAP per Pacific day
(a counter in the private bucket). A refused request (free quota) keeps the previous decision and stops the run's calls.

Records (nothing is ever edited; a new decision is a new record):
  private R2   v1/gemini/<league>/games/<date>/<game id>/run-<ts>.json   the whole game run: opportunities with the
               ORIGINAL model numbers and prices, players' model inputs, research, the AI's evaluations, notes
               v1/gemini/<league>/slate.json                              the newest decision for every game (the site)
               v1/gemini/ranking.json                                     the cross-slate ranking
  public Git   preview-ledger/gemini_decisions_day_<date>.jsonl          before each game: one commitment line per game
               run (SHA-256 of the private record, counts) and one line per recommendation or withdrawal (side, model
               chance, evidence quality). No lines, prices or text (the repository is public).
Official decision for a bet = the last line recorded before its game started. Nothing here changes a model.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from modelroom.common import ledger
from modelroom.common.paths import data_root, ledger_path

from . import candidates as C
from . import client
from . import research as R
from .validate import validate

PT = ZoneInfo("America/Los_Angeles")
WINDOW_H = 30
REFRESH_SOON_H = 6
REFRESH_STALE_H = 3
MAX_CALLS_PER_RUN = int(os.environ.get("MODELROOM_AI_MAX_CALLS", "16"))
DAILY_CAP = int(os.environ.get("MODELROOM_AI_DAILY_CALLS", "500"))
PARALLEL = 3
SHADOW_MIN_S = 480                 # 2026-12-18: shadow tests (3 variants per game) only with at least 8 minutes left
VERSION = "ai-decision-4"          # 4: evidence follow-up and chunk retry (2026-11-30); 3: statistical evidence counts
PREFIX = "v1/gemini"

SYSTEM = """You are Model Room's prediction analyst. You make the FINAL decision on every bet in one game.

Model Room's statistical engine is your foundation. For this game you get:
- GAME: the model's projected score, margin, total, win chance, ratings, rest, injury adjustments, and the market lines.
- PLAYERS: each player's model inputs (projected minutes, starter rate, usage freed by absences, teammates out,
  opponent factors), recent games (minutes, snaps, targets, carries), season splits and the opponent's defense ranks.
- OPPORTUNITIES (o1, o2, ...): every bet the model covers. For each: the market, the line, line_kind, the model's
  projection and 80% range, the model's chance for BOTH sides (p_over/p_under or p_home/p_away), the price for each side
  when a real sportsbook price exists, the player's last 10 values for that stat, and the model's own pick.
  line_kind "book" = a real sportsbook line. line_kind "model_threshold" = the model's own threshold with NO sportsbook
  price: Over means at least the line, Under means below it.
- RESEARCH (r1, r2, ...): official injury report, ESPN injury and news items, weather, each with source, time and status:
  confirmed / unconfirmed / conflicting / reported. "stale": true means old news; never treat it as current.
- LESSONS: what earlier graded decisions showed (may be empty).

Your job, for EVERY opportunity:
- Judge both sides yourself. Do not just follow the model's pick. Ask: is the model over- or under-estimating this player?
  Are the projected minutes or snaps believable given injuries, role changes, blowout risk, back-to-backs, coaching or
  rotation news? Does the matchup change the outlook? Is recent form real or noise? Is the research confirmed or not?
- What counts as evidence: the model's chance for the side and its edge over the market (when priced), whether the
  player's recent games and minutes/snaps support the projection, a stable role, the opponent's defense rank for that
  stat, confirmed injuries to teammates or opponents that change usage, rest, and weather. Outside news is NOT required:
  several independent statistical factors that agree, with nothing important against them, are a valid case.
- Decide "recommend" (name the side) when at least three independent factors point the same way, the model's chance
  for that side is clearly better than a coin flip (or, when priced, better than the price implies), and nothing
  important is unresolved (questionable status, unclear minutes, conflicting reports). Otherwise "pass", still naming
  the side you lean to. Quality over quantity: most bets are passes and a game with no recommendation is normal, but
  do recommend the cases that genuinely meet this bar. Never recommend a player listed Out on a confirmed source.
- You may recommend a side the model does not pick, and a bet the model rates weakly, when the evidence supports it.
- If you think the model's projection or probability is off, say which way in proposed_adjustment (a number there is
  optional; it is recorded as unvalidated and never replaces the model's number).

Writing rules:
- Use ONLY the data and research given. Never invent statistics, prices, probabilities, injuries, lineups or sources.
  Every number you write must appear in the data or in a research item you cite. You cannot browse the web; if
  something important is unknown (for example tonight's starting lineup), say so and lower your confidence.
- reason: one short plain sentence for every opportunity.
- For each recommend: summary (2 sentences max), evidence_for and evidence_against (each claim cites research ids
  and/or "model", "stats", "market"), risks, and what the model may be missing.
- quality: how solid the evidence is (high / medium / low).
Return exactly one evaluation per opportunity id."""

CLAIM = {"type": "object", "properties": {"text": {"type": "string"}, "cites": {"type": "array", "items": {"type": "string"}}}, "required": ["text", "cites"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "game_notes": {"type": "string"},
        "information_gaps": {"type": "array", "items": {"type": "string"}},
        "evaluations": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "o": {"type": "string"},
                "decision": {"type": "string", "enum": ["recommend", "pass"]},
                "side": {"type": "string", "enum": ["home", "away", "over", "under"]},
                "quality": {"type": "string", "enum": ["high", "medium", "low"]},
                "reason": {"type": "string"},
                "summary": {"type": "string"},
                "evidence_for": {"type": "array", "items": CLAIM},
                "evidence_against": {"type": "array", "items": CLAIM},
                "risks": {"type": "array", "items": {"type": "string"}},
                "model_missing": {"type": "string"},
                "proposed_adjustment": {"type": "object", "properties": {
                    "direction": {"type": "string", "enum": ["higher", "lower", "none"]},
                    "projection": {"type": "number"}, "probability": {"type": "number"}, "reason": {"type": "string"}}, "required": ["direction"]},
            },
            "required": ["o", "decision", "side", "quality", "reason"],
        }},
    },
    "required": ["evaluations"],
}

RANK_SYSTEM = """You rank Model Room's current recommendations across the whole NBA and NFL slate, strongest first.
Strongest = the most independent, confirmed evidence for the side, the fewest unresolved risks, and the clearest reason
the model's view (and the market's, when there is a price) should hold. Use only the information given. Return every id
exactly once in "order"."""
RANK_SCHEMA = {"type": "object", "properties": {"order": {"type": "array", "items": {"type": "string"}}, "notes": {"type": "string"}}, "required": ["order"]}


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


def _get_json(reader, key: str):
    try:
        return json.loads(reader.get(key))
    except Exception:  # noqa: BLE001
        return None


def prop_views(reader, league: str, dates: list[str]) -> dict[str, dict]:
    from modelroom.archive import market_snapshots as MS
    pre = MS.PREFIX if league == "nba" else MS.NFL_PREFIX
    out = {}
    for d in dates:
        lat = MS.read_latest(reader, d, pre)
        v = _get_json(reader, lat["view"]) if lat else None
        if v:
            out[d] = v
    return out


def game_lines_view(reader, league: str) -> dict | None:
    p = _get_json(reader, f"v1/market-snapshots/{league}/game-lines/latest.json")
    return _get_json(reader, p["view"]) if p else None


def lessons(reader, league: str, now: datetime) -> list[str]:
    """Recent review patterns and the record by evidence quality (words and counts only; nothing that changes a probability)."""
    hist = _get_json(reader, f"{PREFIX}/{league}/history.json") if reader else None
    if not hist:
        return []
    cut = (now - timedelta(days=14)).date().isoformat()
    out = [p for r in hist.get("reviews", []) if r.get("date", "") >= cut for p in r.get("patterns", [])][-6:]
    s = (hist.get("summary") or {}).get("by_confidence") or {}
    for q in ("high", "medium", "low"):
        x = s.get(q)
        if x and x.get("graded"):
            out.append(f"Graded so far at {q} quality: {x['win']} won, {x['loss']} lost")
    return out[:10]


# ------------------------------------------------------------------------------------------------ building the slate
def build(league: str, now: datetime, reader) -> dict:
    board = _load(f"{league}.json")
    props_board = _load(f"{league}_props.json")
    evidence = _load(f"evidence_{league}.json")
    injuries = _load(f"injuries_live_{league}.json")
    end = now + timedelta(hours=WINDOW_H)
    games = [{"game_id": str(g["game_id"]), "start_time": g["start_time"], "home": g["home"]["abbr"], "away": g["away"]["abbr"],
              "home_name": g["home"].get("name"), "away_name": g["away"].get("name")}
             for g in board.get("upcoming", []) if g.get("start_time") and now < datetime.fromisoformat(g["start_time"]) <= end]
    if not games:
        return {"games": [], "candidates": [], "candidates_median": [], "players": {}, "research": None, "model_versions": {}}
    gids = {g["game_id"] for g in games}
    dates = sorted({datetime.fromisoformat(g["start_time"]).astimezone(PT).date().isoformat() for g in games})
    gl = game_lines_view(reader, league) if reader else None
    cands = [c for c in C.game_candidates(league, board, gl, now) if c["game_id"] in gids]
    pv0 = prop_views(reader, league, dates) if reader else {}
    props, players = C.prop_candidates(league, props_board, pv0, evidence, now)
    cands += [c for c in props if c["game_id"] in gids]
    C.model_rank(cands)
    # shadow C only: the same game lines and priced props; model-only props at the median threshold
    med, _ = C.prop_candidates(league, props_board, pv0, evidence, now, threshold="median")
    cands_med = [dict(c) for c in cands if c["kind"] == "game" or c.get("line_kind") == "book"] + \
        [c for c in med if c["game_id"] in gids and c.get("line_kind") == "model_threshold"]
    C.model_rank(cands_med)
    names = {c["player"] for c in cands if c["kind"] == "prop"}
    team_names = {g[k] for g in games for k in ("home_name", "away_name") if g.get(k)}
    res = R.collect(league, games, injuries, evidence, names, team_names, now)
    return {"games": games, "candidates": cands, "candidates_median": cands_med, "players": players, "research": res,
            "model_versions": {"games": (board.get("model") or {}).get("version"), "props": (props_board.get("model") or {}).get("version")}}


def game_research(items: list[dict], g: dict, names: set[str]) -> list[dict]:
    teams = {g["home"], g["away"]}
    tn = {g.get("home_name"), g.get("away_name")} - {None}
    out = [it for it in items if it.get("game_id") == g["game_id"] or it.get("team") in teams or it.get("player") in names
           or any(p in names for p in it.get("players") or []) or any(t in tn for t in it.get("teams") or [])]
    return [{**it, "id": f"r{i}"} for i, it in enumerate(out, 1)]


def _opp_view(c: dict, oid: str, hide_pick: bool = False) -> dict:
    s = c["sides"]
    x = {"o": oid, "market": c["market"], "line": c["line"], "line_kind": c.get("line_kind"), "model_pick": None if hide_pick else c.get("model_pick")}
    if c["kind"] == "prop":
        m, ctx = c["model"], c.get("context") or {}
        x.update({"player": c["player_id"], "proj": m.get("mean"), "median": m.get("median"), "range80": m.get("range_80"), "support": m.get("support"),
                  "p_over": s["over"]["model_prob"], "p_under": s["under"]["model_prob"], "push": s["over"].get("push_prob") or None,
                  "l10": ctx.get("last10_values"), "l5_avg": ctx.get("last5_avg"), "l10_avg": ctx.get("last10_avg"), "season_avg": ctx.get("season_avg"),
                  "l10_over_line": ctx.get("last10_over_line")})
        if c.get("line_kind") == "book":
            x.update({"price_over": s["over"]["price"], "price_under": s["under"]["price"], "mkt_over": s["over"]["market_prob_novig"]})
    else:
        a, b = ("home", "away") if c["market"] != "total" else ("over", "under")
        x.update({f"p_{a}": s[a]["model_prob"], f"p_{b}": s[b]["model_prob"], f"price_{a}": s[a]["price"], f"price_{b}": s[b]["price"],
                  f"mkt_{a}": s[a]["market_prob_novig"]})
    return {k: v for k, v in x.items() if v is not None}


def game_pack(league: str, g: dict, cands: list[dict], players: dict, research: list[dict], les: list[str], now: datetime,
              hide_pick: bool = False) -> tuple[str, dict]:
    ids = {f"o{i}": c["id"] for i, c in enumerate(cands, 1)}
    rev = {v: k for k, v in ids.items()}
    gl = next((c for c in cands if c["kind"] == "game"), None)
    pids = sorted({c["player_id"] for c in cands if c["kind"] == "prop"})
    pack = {"league": league.upper(), "now_utc": now.isoformat(timespec="minutes"),
            "GAME": {"game": f"{g['away']} @ {g['home']}", "start_pt": datetime.fromisoformat(g["start_time"]).astimezone(PT).strftime("%a %-I:%M %p PT"),
                     "model": gl["model"] if gl else None},
            "PLAYERS": {p: players.get(p) for p in pids},
            "OPPORTUNITIES": [_opp_view(c, rev[c["id"]], hide_pick) for c in cands],
            "RESEARCH": [{k: v for k, v in it.items() if k not in ("retrieved", "game_id") and v not in (None, [], "")} for it in research],
            "LESSONS": les}
    return json.dumps(pack, separators=(",", ":"), default=str), ids


def _to_eval(raw: dict, ids: dict) -> dict:
    """The compact answer (o-ids) in the validator's shape."""
    out = []
    for e in (raw or {}).get("evaluations", []) or []:
        out.append({"candidate_id": ids.get(e.get("o"), f"?{e.get('o')}"), "decision": e.get("decision"), "selection": e.get("side"),
                    "evidence_quality": e.get("quality"), "reason": e.get("reason"), "summary": e.get("summary"),
                    "evidence_for": e.get("evidence_for"), "evidence_against": e.get("evidence_against"), "risks": e.get("risks"),
                    "model_missing": e.get("model_missing"), "proposed_adjustment": e.get("proposed_adjustment")})
    return {"evaluations": out}


# ------------------------------------------------------------------------------------------------ public ledger
def _row(league, run_at, model, c, decision, sel, quality, key, sha, e, version: str = VERSION) -> dict:
    side = c["sides"].get(sel) if sel else None
    body = {"candidate": c["id"], "decision": decision, "selection": sel, "run": run_at}
    return {"game_id": c["id"], "model_version": f"{version}/{model or 'none'}", "inputs_hash": _h(e)[:16], "params_hash": _h(body)[:16],
            "generated_at": run_at, "game_start": c["start_time"], "league": league, "kind": c["kind"], "event_game_id": c["game_id"],
            "market": c["market"], "line_kind": c.get("line_kind"), "player": c.get("player"), "team": c.get("team"), "game": c["game"],
            "decision": decision, "selection": sel, "evidence_quality": quality,
            "model_side_prob": None if not side else side.get("model_prob"), "model_pick": c.get("model_pick"),
            "agrees_with_model": None if not sel else sel == c.get("model_pick"), "private_key": key, "private_sha256": sha}


def game_rows(league: str, g: dict, run: dict, key: str, sha: str, prior_recommended: set[str]) -> list[dict]:
    cands = {c["id"]: c for c in run["candidates"]}
    recs = [e for e in run["evaluations"] if e["decision"] == "recommend"]
    ver = run.get("version", VERSION)
    rows = [{"game_id": f"gamerun|{league}|{g['game_id']}", "model_version": f"{ver}/{run.get('ai_model') or 'none'}", "inputs_hash": sha[:16],
             "params_hash": run["run_at"], "generated_at": run["run_at"], "game_start": g["start_time"], "league": league, "kind": "game_run",
             "event_game_id": g["game_id"], "game": f"{g['away']} @ {g['home']}", "decision": "evaluated", "opportunities": len(run["candidates"]),
             "evaluated": run["coverage"]["evaluated"], "recommended": len(recs), "private_key": key, "private_sha256": sha}]
    for e in recs:
        rows.append(_row(league, run["run_at"], run.get("ai_model"), cands[e["candidate_id"]], "recommend", e["selection"], e["evidence_quality"], key, sha, e, ver))
    now_rec = {e["candidate_id"] for e in recs}
    for cid in sorted(prior_recommended - now_rec):
        if cid in cands:
            rows.append(_row(league, run["run_at"], run.get("ai_model"), cands[cid], "withdrawn", None, None, key, sha, {"candidate_id": cid}, ver))
    return rows


def official(rows: list[dict]) -> dict[str, dict]:
    """Last recommendation / withdrawal line recorded before each bet's game started (the official decision)."""
    out: dict[str, dict] = {}
    for r in sorted(rows, key=lambda r: r["generated_at"]):
        if r.get("kind") == "game_run":
            continue
        if r["generated_at"] < r["game_start"]:
            out[r["game_id"]] = r
    return out


# ------------------------------------------------------------------------------------------------ one game
FOLLOW_UP = """

FOLLOW-UP: in your previous answer you recommended the opportunities below but gave no sourced evidence. For each one,
either give the full case (summary, evidence_for and evidence_against with citations, risks, model_missing) and keep
"recommend", or change it to "pass" if the case does not hold up. Evaluate only these opportunities."""

CHUNK = 45   # opportunities per request: Flash-Lite answered only a handful of 115-122 in one request, and cut off some 60s (2026-11-30)


def decide_game(league: str, g: dict, cands: list[dict], players: dict, items: list[dict], les: list[str], now: datetime,
                variant: dict | None = None) -> dict:
    """variant (shadow tests only): system / schema / hide_pick / post (extra checks) / version / name. None = live."""
    v = variant or {}
    system, schema, hide = v.get("system", SYSTEM), v.get("schema", SCHEMA), bool(v.get("hide_pick"))
    names = {c["player"] for c in cands if c["kind"] == "prop"}
    research = game_research(items, g, names)
    cmap = {c["id"]: c for c in cands}
    pl = {p: players.get(p) for p in {c.get("player_id") for c in cands} if p}
    # game lines first, then each player's markets together, cut into chunks (a player never split across requests)
    order = [c for c in cands if c["kind"] == "game"] + sorted([c for c in cands if c["kind"] == "prop"], key=lambda c: (c["player_id"], c["market"]))
    chunks, cur = [], []
    for c in order:
        if cur and len(cur) >= CHUNK and (c["kind"] == "game" or c.get("player_id") != cur[-1].get("player_id")):
            chunks.append(cur)
            cur = []
        cur.append(c)
    if cur:
        chunks.append(cur)
    gl = [c for c in cands if c["kind"] == "game"]
    evals, notes, raws, outs, packs, all_ids, raw_by_cid = [], [], [], [], 0, {}, {}
    cut = False                                       # the time budget ran out before every chunk was asked
    t_game = time.time()
    client.log(f"{league} {g['game_id']} ({v.get('name', 'live')}): {len(cands)} opportunities in {len(chunks)} request(s)")
    for part in chunks:
        ctx = part if any(c["kind"] == "game" for c in part) else gl[:1] + part        # every request sees the game model
        pack, ids = game_pack(league, g, ctx, players, research, les, now, hide)
        packs += len(pack)
        o = client.generate_json(system, pack, schema, max_tokens=24000)
        if (o.ok and not (o.json or {}).get("evaluations")) or (not o.ok and o.reason in ("format", "timeout", "error")):
            o = client.generate_json(system, pack, schema, max_tokens=24000)          # one retry: empty, cut-off or failed answer
        outs.append(o)
        if not o.ok:
            if o.reason == "budget":
                cut = True
                break
            if o.reason == "quota":
                break
            continue
        want = {c["id"] for c in part}
        ev, nt = validate(_to_eval(o.json, ids), {k: cmap[k] for k in want}, research, pl)
        evals += ev
        notes += nt
        base = len(all_ids)
        chunk_raw = [dict(x, o=f"{base}:{x.get('o')}") for x in (o.json or {}).get("evaluations", []) if ids.get(x.get("o")) in want]
        all_ids.update({f"{base}:{k}": cid for k, cid in ids.items()})
        raws += chunk_raw
        raw_by_cid.update({ids[x["o"]]: x for x in (o.json or {}).get("evaluations", []) if ids.get(x.get("o")) in want})
    # A recommendation that came back without any sourced evidence: ask once for the case (or a change to Pass) instead
    # of silently dropping it. The answer goes through the same validator.
    bare = [e["candidate_id"] for e in evals if e["decision"] == "pass" and any(x.get("decision") == "recommend" and ids_all.get(x.get("o")) == e["candidate_id"]
                                                                                  for x in raws for ids_all in [all_ids])]
    if bare and not cut:
        part = [cmap[c] for c in bare][:20]
        ctx = gl[:1] + [c for c in part if c["kind"] != "game"] if gl and all(c["kind"] != "game" for c in part) else part
        pack, ids = game_pack(league, g, ctx, players, research, les, now, hide)
        fo = client.generate_json(system + FOLLOW_UP, pack, schema, max_tokens=12000)
        outs.append(fo)
        if not fo.ok and fo.reason == "budget":
            cut = True                                # the follow-up never ran: the game is not finished
        if fo.ok:
            want = {c["id"] for c in part}
            raw_by_cid.update({ids[x["o"]]: x for x in (fo.json or {}).get("evaluations", []) if ids.get(x.get("o")) in want})
            ev2, nt2 = validate(_to_eval(fo.json, ids), {k: cmap[k] for k in want}, research, pl)
            fixed = {e["candidate_id"]: e for e in ev2}
            evals = [fixed.get(e["candidate_id"], e) for e in evals]
            notes += [f"follow-up: {n}" for n in nt2]
            notes.append(f"follow-up asked for the evidence behind {len(part)} recommendation(s); {sum(e['decision'] == 'recommend' for e in ev2)} kept")
    if v.get("post"):
        evals = v["post"](evals, raw_by_cid, cmap, research, pl, notes)
    ok = [o for o in outs if o.ok]
    o = ok[0] if ok else (outs[-1] if outs else client.Outcome(False, "", reason="error"))
    o.usage = {k: sum((x.usage or {}).get(k, 0) for x in outs) for k in ("prompt", "output", "thinking")}
    gnotes = " ".join(((x.json or {}).get("game_notes") or "") for x in ok)[:600]
    gaps = [str(y)[:300] for x in ok for y in ((x.json or {}).get("information_gaps") or [])][:8]
    recs = sorted([e for e in evals if e["decision"] == "recommend"], key=lambda e: e.get("rank") or 999)
    for i, e in enumerate(recs, 1):
        e["rank"] = i
    got = {e["candidate_id"] for e in evals}
    missing = [cid for cid in cmap if cid not in got]
    for cid in missing:
        c = cmap[cid]
        evals.append({"candidate_id": cid, "decision": "pass", "selection": None, "evidence_quality": "low", "summary": "", "reason": "",
                      "evidence_for": [], "evidence_against": [], "research_findings": [], "risks": [], "model_missing": "",
                      "disagrees_with_model": False, "rank": None, "not_evaluated": True,
                      "proposed_adjustment": {"direction": "none", "probability": None, "projection": None, "reason": "", "validated": False}})
    for e in evals:
        c = cmap[e["candidate_id"]]
        e["disagrees_with_model"] = bool(e["selection"]) and e["selection"] != c.get("model_pick")
    raw = raws
    fails: dict = {}
    for x in outs:
        if not x.ok:
            fails[x.reason] = fails.get(x.reason, 0) + 1
    diag = {"requests": len(outs), "failed_requests": sum(not x.ok for x in outs), "request_failures": fails,"raw_recommended": sum(1 for x in raw if x.get("decision") == "recommend"),
            "downgraded_no_evidence": sum("no supported evidence" in n for n in notes),
            "downgraded_out_player": sum("confirmed Out" in n for n in notes),
            "claims_dropped": sum("dropped a claim" in n for n in notes),
            "raw_quality": {q: sum(1 for x in raw if x.get("quality") == q) for q in ("high", "medium", "low")}}
    by_kind = {}
    for c in cands:
        k = "game_line" if c["kind"] == "game" else c["market"]
        d = by_kind.setdefault(k, {"opportunities": 0, "evaluated": 0, "recommended": 0})
        d["opportunities"] += 1
    for e in evals:
        c = cmap[e["candidate_id"]]
        d = by_kind["game_line" if c["kind"] == "game" else c["market"]]
        d["evaluated"] += not e.get("not_evaluated")
        d["recommended"] += e["decision"] == "recommend"
    # A game the time budget cut short is NOT ok, whatever was answered: it gets no public lines, keeps its earlier
    # decision and is asked again at the next refresh (2026-12-18). Never half a game's decisions.
    status = "unavailable: budget" if cut else ("ok" if ok else f"unavailable: {o.reason}")
    client.log(f"{league} {g['game_id']} ({v.get('name', 'live')}): {status} after {len(outs)} request(s), {round(time.time() - t_game, 1)}s")
    return {"league": league, "version": v.get("version", VERSION), "variant": v.get("name", "live"), "game": g, "run_at": now.isoformat(timespec="seconds"),
            "status": status, "ai_model": ",".join(sorted({x.model for x in ok})) or None, "usage": o.usage,
            "latency_s": round(sum(x.latency_s for x in outs), 1),
            "web_search": "on" if client.search_enabled() else "off", "candidates": cands, "players": pl, "research": research,
            "lessons": les, "evaluations": evals, "game_notes": gnotes, "information_gaps": gaps,
            "validator_notes": notes,
            "coverage": {"opportunities": len(cands), "evaluated": len(cands) - len(missing), "not_evaluated": len(missing),
                         "both_sides_have_model_chances": sum(1 for c in cands if all(v.get("model_prob") is not None for v in c["sides"].values())),
                         "priced": sum(1 for c in cands if any(v.get("price") is not None for v in c["sides"].values())), "by_market": by_kind},
            "diagnostics": diag, "pack_chars": packs}


def input_hash(g: dict, cands: list[dict], players: dict, items: list[dict], les: list[str]) -> str:
    names = {c["player"] for c in cands if c["kind"] == "prop"}
    research = game_research(items, g, names)
    return _h({"c": [[c["id"], c["line"], {k: [round(v["model_prob"] or 0, 3), v.get("price")] for k, v in c["sides"].items()}] for c in cands],
               "p": {p: (players.get(p) or {}).get("injury_status") for p in sorted({c.get("player_id") for c in cands if c.get("player_id")})},
               "r": sorted([it.get("text", ""), it.get("status"), it.get("published")] for it in research), "l": les, "v": VERSION})


# ------------------------------------------------------------------------------------------------ the run
def _usage(reader, store, now: datetime, add: int = 0, field: str = "requests") -> int:
    key = f"{PREFIX}/usage/{now.astimezone(PT).date().isoformat()}.json"
    cur = _get_json(reader, key) or {}
    n = cur.get(field, 0)
    if add and store is not None:
        store.put(key, json.dumps({**cur, field: n + add, "updated_at": now.isoformat(timespec="seconds")}).encode())
    return n + add


def due(prev: dict | None, h: str, g: dict, now: datetime) -> bool:
    if not prev or prev.get("status") != "ok":
        return True
    cov = prev.get("coverage") or {}
    if cov.get("opportunities") and cov.get("evaluated", 0) < 0.9 * cov["opportunities"]:
        return True                                    # the last answer left too much unevaluated: ask again
    if prev.get("input_hash") == h:
        return False
    soon = datetime.fromisoformat(g["start_time"]) - now <= timedelta(hours=REFRESH_SOON_H)
    stale = now - datetime.fromisoformat(prev["run_at"]) >= timedelta(hours=REFRESH_STALE_H)
    return soon or stale


def run(leagues=("nba", "nfl"), now: datetime | None = None, store=None, reader=None, write: bool = True) -> dict:
    from modelroom.archive import market_snapshots as MS
    now = now or datetime.now(timezone.utc)
    reader = reader if reader is not None else _reader()
    store = store if store is not None else (_store() if write else None)
    pub = ledger_path("gemini_decisions")
    pub_rows = ledger.read_series(pub)
    off = official(pub_rows)
    used = _usage(reader, None, now)
    out: dict = {}
    stop = False
    for lg in leagues:
        b = build(lg, now, reader)
        prev_slate = _get_json(reader, f"{PREFIX}/{lg}/slate.json") or {"games": {}}
        if not b["candidates"]:
            out[lg] = {"status": "no games in the window", "games": len(b["games"])}
            if write:
                store.put(f"{PREFIX}/{lg}/slate.json", json.dumps({"league": lg, "updated_at": now.isoformat(timespec="seconds"), "games": {}}).encode())
            continue
        les = lessons(reader, lg, now)
        by_game = {}
        for c in b["candidates"]:
            by_game.setdefault(c["game_id"], []).append(c)
        todo, hashes = [], {}
        for g in sorted(b["games"], key=lambda g: g["start_time"]):
            cands = by_game.get(g["game_id"]) or []
            if not cands:
                continue
            hashes[g["game_id"]] = input_hash(g, cands, b["players"], b["research"]["items"], les)
            if due(prev_slate["games"].get(g["game_id"]), hashes[g["game_id"]], g, now):
                todo.append(g)
        room = max(0, min(MAX_CALLS_PER_RUN, DAILY_CAP - used))
        skipped_cap = todo[room:]
        todo = [] if stop else todo[:room]
        results: dict[str, dict] = {}
        client.log(f"{lg}: {len(todo)} game(s) to decide, {len(by_game) - len(todo) - len(skipped_cap)} unchanged, {len(skipped_cap)} over the cap")
        if todo:
            with ThreadPoolExecutor(PARALLEL) as ex:
                futs = {g["game_id"]: ex.submit(decide_game, lg, g, by_game[g["game_id"]], b["players"], b["research"]["items"], les, now) for g in todo}
                results = {gid: f.result() for gid, f in futs.items()}
        used += sum(r.get("diagnostics", {}).get("requests", 1) for r in results.values())
        slate = {"league": lg, "updated_at": now.isoformat(timespec="seconds"), "research_errors": b["research"]["errors"],
                 "model_versions": b["model_versions"], "games": {}}
        summary = {"games": len(by_game), "asked": len(results), "requests": sum(r.get("diagnostics", {}).get("requests", 1) for r in results.values()), "unchanged": len(by_game) - len(todo) - len(skipped_cap), "over_cap": len(skipped_cap),
                   "opportunities": len(b["candidates"]), "research_items": len(b["research"]["items"]), "research_errors": len(b["research"]["errors"])}
        cov = {"opportunities": 0, "evaluated": 0, "recommended": 0, "failed_games": 0, "failures": {}, "models": set(), "by_market": {},
               "raw_recommended": 0, "downgraded_no_evidence": 0, "downgraded_out_player": 0, "claims_dropped": 0, "raw_quality": {"high": 0, "medium": 0, "low": 0}}
        for g in b["games"]:
            gid = g["game_id"]
            if gid not in by_game:
                continue
            r = results.get(gid)
            if r is None:                              # unchanged or over the cap: keep the newest earlier decision
                if gid in prev_slate["games"]:
                    slate["games"][gid] = prev_slate["games"][gid]
                continue
            r["input_hash"] = hashes[gid]
            if r["status"] != "ok":
                cov["failed_games"] += 1
                cov["failures"][r["status"]] = cov["failures"].get(r["status"], 0) + 1
                if "quota" in r["status"]:
                    stop = True
                if gid in prev_slate["games"]:
                    slate["games"][gid] = prev_slate["games"][gid]
                if write:
                    day = now.astimezone(PT).date().isoformat()
                    MS.put_verified(store, reader, f"{PREFIX}/{lg}/games/{day}/{gid}/attempt-{MS.stamp(now)}.json",
                                    json.dumps({k: r[k] for k in ("run_at", "status", "ai_model", "latency_s")}).encode())
                continue
            cov["opportunities"] += r["coverage"]["opportunities"]
            cov["evaluated"] += r["coverage"]["evaluated"]
            cov["recommended"] += sum(e["decision"] == "recommend" for e in r["evaluations"])
            cov["models"].add(r["ai_model"])
            for k in ("raw_recommended", "downgraded_no_evidence", "downgraded_out_player", "claims_dropped"):
                cov[k] += r["diagnostics"][k]
            for k, n in r["diagnostics"].get("request_failures", {}).items():
                cov["failures"][f"request {k}"] = cov["failures"].get(f"request {k}", 0) + n
            cov["follow_up_kept"] = cov.get("follow_up_kept", 0) + sum(int(n.split("; ")[1].split(" ")[0]) for n in r["validator_notes"] if n.startswith("follow-up asked"))
            for q, n in r["diagnostics"]["raw_quality"].items():
                cov["raw_quality"][q] += n
            for k, v in r["coverage"]["by_market"].items():
                d = cov["by_market"].setdefault(k, {"opportunities": 0, "evaluated": 0, "recommended": 0})
                for kk in d:
                    d[kk] += v[kk]
            if not write:
                slate["games"][gid] = r
                continue
            body = json.dumps(r, sort_keys=True, separators=(",", ":"), default=str).encode()
            day = now.astimezone(PT).date().isoformat()
            key = f"{PREFIX}/{lg}/games/{day}/{gid}/run-{MS.stamp(now)}.json"
            put = MS.put_verified(store, reader, key, body)
            slate["games"][gid] = {**r, "private_key": key, "private_sha256": put["sha256"]}
            prior = {cid for cid, x in off.items() if x.get("league") == lg and x.get("event_game_id") == gid and x["decision"] == "recommend"}
            res = ledger.append_daily(pub, now, game_rows(lg, g, r, key, put["sha256"], prior))
            summary["public_lines"] = summary.get("public_lines", 0) + res.appended
        summary["coverage_this_run"] = {**{k: v for k, v in cov.items() if k != "models"}, "models": sorted(m for m in cov["models"] if m)}
        left = client.remaining()
        if not stop and os.environ.get("MODELROOM_AI_SHADOWS", "on") == "on" and left is not None and left < SHADOW_MIN_S:
            summary["shadows"] = {"status": f"skipped: time budget ({int(left)}s left)"}
            client.log(f"{lg}: shadow tests skipped ({int(left)}s left, they need {SHADOW_MIN_S}s)")
        elif not stop and os.environ.get("MODELROOM_AI_SHADOWS", "on") == "on":
            summary["shadows"], stop = run_shadows(lg, b, results, les, now, reader, store, write, used)
            used += summary["shadows"].get("requests", 0)
        summary["budget_cut_games"] = sum(1 for r in results.values() if r.get("status") == "unavailable: budget")
        if write:
            store.put(f"{PREFIX}/{lg}/slate.json", json.dumps(slate, sort_keys=True, separators=(",", ":"), default=str).encode())
        out[lg] = summary
        out[f"_{lg}_slate"] = slate
    if write:
        asked = sum(out[lg].get("requests", 0) for lg in leagues if isinstance(out.get(lg), dict))
        if asked:
            _usage(reader, store, now, add=asked)
    out["ranking"] = rank(out, leagues, now, reader, store, write) if not stop else {"status": "skipped: quota"}
    out["daily_cap"] = apply_daily_cap(out, now, reader, store, write)          # every refresh, even when ranking was skipped
    for lg in leagues:
        out.pop(f"_{lg}_slate", None)
    return out


def apply_daily_cap(out: dict, now: datetime, reader, store, write: bool, at: datetime | None = None) -> dict:
    """Daily cap on official Model Picks (daily_cap.py): after the ranking, on every refresh. Writes "capped" /
    re-"recommend" public lines only when a pick's status changes, and the kept set into ranking.json ("selected")."""
    from . import daily_cap as DC
    # real time, never earlier than this run's decisions: a cap line is never backdated before a game it affects
    at = (at or max(now + timedelta(seconds=1), datetime.now(timezone.utc))).astimezone(timezone.utc).replace(microsecond=0)
    slates = {lg: out.get(f"_{lg}_slate") or (_get_json(reader, f"{PREFIX}/{lg}/slate.json") if reader else None) or {} for lg in ("nba", "nfl")}
    recs = [x for lg in ("nba", "nfl") for x in current_recs(slates[lg], at)]
    ranking = (_get_json(reader, f"{PREFIX}/ranking.json") if reader else None) or {"updated_at": at.isoformat(timespec="seconds"), "order": []}
    cap_from = DC.start_date(reader, store, at, write)
    pub = ledger_path("gemini_decisions")
    sel = DC.select(ledger.read_series(pub), recs, ranking.get("order") or [], at, cap_from)
    runs = {gid: r for lg in slates for gid, r in (slates[lg].get("games") or {}).items()}
    lines = [DC.line(c, e, d, k, at, runs.get(c["game_id"]) or {}, ranking.get("ai_model")) for c, e, d, k in sel["lines"]]
    res = {"from": cap_from, "per_league_day": DC.DAILY_PICKS, "selected": len(sel["selected"]), "capped": len(sel["capped"]),
           "lines": len(lines), "days": sel["days"]}
    if write:
        res["public_lines"] = ledger.append_daily(pub, at, lines).appended
        ranking.update(selected=sel["selected"], capped=sel["capped"],
                       daily_cap={"per_league_day": DC.DAILY_PICKS, "from": cap_from, "applied_at": at.isoformat(timespec="seconds"), "days": sel["days"]})
        store.put(f"{PREFIX}/ranking.json", json.dumps(ranking).encode())
    client.log(f"daily cap: {res['selected']} kept, {res['capped']} capped, {len(lines)} new public line(s), from {cap_from}")
    return res


def current_recs(slate: dict, now: datetime) -> list[dict]:
    out = []
    for gid, r in (slate.get("games") or {}).items():
        cmap = {c["id"]: c for c in r.get("candidates", [])}
        for e in r.get("evaluations", []):
            c = cmap.get(e["candidate_id"])
            if e["decision"] == "recommend" and c and datetime.fromisoformat(c["start_time"]) > now:
                out.append((c, e))
    return out


def rank(out: dict, leagues, now: datetime, reader, store, write: bool) -> dict:
    """Across BOTH leagues: a league not refreshed in this run contributes its stored slate."""
    slates = {lg: out.get(f"_{lg}_slate") or (_get_json(reader, f"{PREFIX}/{lg}/slate.json") if reader else None) or {} for lg in ("nba", "nfl")}
    recs = [x for lg in ("nba", "nfl") for x in current_recs(slates[lg], now)]
    if not recs:
        if write:
            store.put(f"{PREFIX}/ranking.json", json.dumps({"updated_at": now.isoformat(timespec="seconds"), "order": []}).encode())
        return {"status": "no recommendations", "n": 0}
    sig = _h(sorted([c["id"], e["selection"], e["evidence_quality"]] for c, e in recs))
    prev = _get_json(reader, f"{PREFIX}/ranking.json") if reader else None
    if prev and prev.get("signature") == sig:
        return {"status": "unchanged", "n": len(recs)}
    ids = {f"k{i}": c["id"] for i, (c, _) in enumerate(recs, 1)}
    pack = [{"id": f"k{i}", "league": c["league"], "game": c["game"], "bet": f"{c.get('player') or ''} {c['market']} {e['selection']} {c['line'] if c['line'] is not None else ''}".strip(),
             "line_kind": c.get("line_kind"), "model_chance": c["sides"][e["selection"]]["model_prob"], "price": c["sides"][e["selection"]].get("price"),
             "quality": e["evidence_quality"], "summary": e.get("summary") or e.get("reason"), "for": [x["text"] for x in e["evidence_for"]][:3],
             "against": [x["text"] for x in e["evidence_against"]][:3], "risks": e.get("risks", [])[:2]} for i, (c, e) in enumerate(recs, 1)]
    o = client.generate_json(RANK_SYSTEM, json.dumps({"recommendations": pack}, default=str), RANK_SCHEMA, max_tokens=2000)
    order = []
    if o.ok:
        order = list(dict.fromkeys(ids[k] for k in (o.json or {}).get("order", []) if k in ids))
    order += [cid for cid in ids.values() if cid not in order]                 # anything the ranking left out goes last, in model order
    res = {"updated_at": now.isoformat(timespec="seconds"), "signature": sig, "status": "ok" if o.ok else f"unavailable: {o.reason}",
           "ai_model": o.model or None, "order": order, "notes": ((o.json or {}).get("notes") or "")[:400] if o.ok else ""}
    if write:
        store.put(f"{PREFIX}/ranking.json", json.dumps(res).encode())
        if o.ok:
            _usage(reader, store, now, add=1)
    return {"status": res["status"], "n": len(order)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="modelroom.gemini decide")
    ap.add_argument("--league", default="nba,nfl")
    a = ap.parse_args(argv)
    print(json.dumps(run(tuple(a.league.split(","))), default=str))
    return 0


# ------------------------------------------------------------------------------------------------ shadow tests
def run_shadows(lg: str, b: dict, results: dict, les: list[str], now: datetime, reader, store, write: bool, used_live: int) -> tuple[dict, bool]:
    """Shadows A, B and C on exactly the games the live engine just decided (same moment, same inputs)."""
    from modelroom.archive import market_snapshots as MS
    from . import shadow as S
    V = S.variants(SYSTEM, SCHEMA)
    games = {g["game_id"]: g for g in b["games"]}
    due_games = [gid for gid, r in results.items() if r.get("status") == "ok"
                 and datetime.fromisoformat(games[gid]["start_time"]) - now <= timedelta(hours=S.SHADOW_WINDOW_H)]
    sh_used = _usage(reader, None, now, field="shadow_requests")
    room = max(0, min(S.SHADOW_DAILY_CAP - sh_used, S.TOTAL_DAILY_CAP - used_live - sh_used)) // (S.REQUESTS_PER_GAME * len(V))
    due_games = due_games[:room]
    out = {"games": len(due_games), "requests": 0, "skipped_for_budget": len([gid for gid, r in results.items() if r.get("status") == "ok"]) - len(due_games)}
    if not due_games:
        return out, False
    by_game = {gid: [c for c in b["candidates"] if c["game_id"] == gid] for gid in due_games}
    by_game_med = {gid: [c for c in b.get("candidates_median", []) if c["game_id"] == gid] for gid in due_games}
    jobs = [(name, gid) for gid in due_games for name in V]
    with ThreadPoolExecutor(PARALLEL) as ex:
        futs = {(name, gid): ex.submit(decide_game, lg, games[gid], by_game_med[gid] if V[name].get("candidates") == "median" else by_game[gid],
                                       b["players"], b["research"]["items"], les, now, V[name]) for name, gid in jobs}
        res = {k: f.result() for k, f in futs.items()}
    stop = False
    pub = ledger_path("gemini_shadow_decisions")
    prior_rows = ledger.read_series(pub)
    day = now.astimezone(PT).date().isoformat()
    for (name, gid), r in res.items():
        n = r.get("diagnostics", {}).get("requests", 1)
        out["requests"] += n
        d = out.setdefault(name, {"games": 0, "opportunities": 0, "evaluated": 0, "recommended": 0, "failed": 0})
        if r["status"] != "ok":
            d["failed"] += 1
            stop = stop or "quota" in r["status"]
            continue
        d["games"] += 1
        d["opportunities"] += r["coverage"]["opportunities"]
        d["evaluated"] += r["coverage"]["evaluated"]
        d["recommended"] += sum(e["decision"] == "recommend" for e in r["evaluations"])
        if not write:
            continue
        body = json.dumps(r, sort_keys=True, separators=(",", ":"), default=str).encode()
        key = f"{PREFIX}/shadow/{name}/{lg}/games/{day}/{gid}/run-{MS.stamp(now)}.json"
        put = MS.put_verified(store, reader, key, body)
        ver = V[name]["version"]
        prior = {cid for cid, x in official([x for x in prior_rows if str(x.get("model_version", "")).startswith(ver + "/")]).items()
                 if x.get("event_game_id") == gid and x["decision"] == "recommend"}
        ledger.append_daily(pub, now, game_rows(lg, games[gid], r, key, put["sha256"], prior))
    if write and out["requests"]:
        _usage(reader, store, now, add=out["requests"], field="shadow_requests")
    return out, stop
