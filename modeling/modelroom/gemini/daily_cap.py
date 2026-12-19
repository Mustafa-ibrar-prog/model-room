"""Daily cap on official Model Picks: at most DAILY_PICKS per league per Pacific day (TEST, Moose 2026-12-19).

The AI still decides every opportunity (decide.py) and those records never change. This only limits which of its
recommendations are the OFFICIAL Model Picks, so the site, grading (grade.py) and Performance all follow one capped set.

Per league and per Pacific date of game start, on every refresh after the cross-slate ranking:
  locked   official recommendations whose game has started (the last public line before tip-off was "recommend")
           can no longer change; they take slots first
  open     the AI's current recommendations for games not started, in the existing ranking order (ranking.json "order";
           anything it has not placed yet goes last, by start time, then the game request's own rank: the same rule the
           site uses), take the remaining slots
  capped   open recommendations beyond the cap get a public line with decision "capped"; one that comes back inside the
           cap before its game starts gets a fresh "recommend" line. Lines are written only when the status changes.
Leagues are capped separately and never fill each other's slots; a day with fewer picks publishes fewer.

The cap starts on CAP_FROM: the Pacific day after the first refresh that runs this code, written once to the private
bucket (v1/gemini/daily_cap.json, write-once) so it can never move. MODELROOM_AI_DAILY_PICKS_FROM overrides it (tests,
or an explicit decision). Days before it are never touched, nor is any game that has started: history stays as it was.

Public lines carry no line, price or text (the repository is public); model_version "daily-cap-1/<ranking model>" keeps
them apart from the AI's own lines (shadow_compare.py reads only the AI versions).
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
DAILY_PICKS = int(os.environ.get("MODELROOM_AI_DAILY_PICKS", "10"))
VERSION = "daily-cap-1"
START_KEY = "v1/gemini/daily_cap.json"


def pt_date(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(PT).date().isoformat()


def _t(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def _h(x) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True, default=str).encode()).hexdigest()


def latest_pre_start(rows: list[dict]) -> dict[str, dict]:
    """Same rule as decide.official(): each bet's last recommend/withdrawn/capped line written before its game started."""
    out: dict[str, dict] = {}
    for r in sorted(rows, key=lambda r: r["generated_at"]):
        if r.get("kind") == "game_run":
            continue
        if _t(r["generated_at"]) < _t(r["game_start"]):
            out[r["game_id"]] = r
    return out


def select(rows: list[dict], recs: list[tuple[dict, dict]], order: list[str], at: datetime, cap_from: str,
           per_day: int = DAILY_PICKS) -> dict:
    """Pure. rows: the public decision lines so far. recs: the AI's current recommendations (candidate, evaluation) for
    games not started. order: ranking.json order. at: the time the new lines will carry.

    Returns {"selected": [ids], "capped": [ids], "lines": [(candidate, evaluation, "recommend"|"capped", day_rank)],
             "days": {"nba|2026-12-20": {"locked": n, "selected": n, "capped": n}}}
    "selected" also holds every open recommendation on days before cap_from (nothing changes there)."""
    last = latest_pre_start(rows)
    locked: dict[tuple[str, str], int] = {}
    for cid, r in last.items():
        if r["decision"] == "recommend" and _t(r["game_start"]) <= at:
            k = (r["league"], pt_date(r["game_start"]))
            locked[k] = locked.get(k, 0) + 1
    pos = {cid: i for i, cid in enumerate(order)}
    open_ = [(c, e) for c, e in recs if _t(c["start_time"]) > at]
    open_.sort(key=lambda ce: (pos.get(ce[0]["id"], len(pos)), ce[0]["start_time"] if ce[0]["id"] not in pos else "",
                               ce[1].get("rank") or 999, ce[0]["id"]))
    groups: dict[tuple[str, str], list] = {}
    for c, e in open_:
        groups.setdefault((c["league"], pt_date(c["start_time"])), []).append((c, e))
    selected, capped, lines, days = [], [], [], {}
    for (lg, day), xs in sorted(groups.items()):
        if day < cap_from:
            selected += [c["id"] for c, _ in xs]
            continue
        lk = locked.get((lg, day), 0)
        room = max(0, per_day - lk)
        for i, (c, e) in enumerate(xs):
            keep = i < room
            (selected if keep else capped).append(c["id"])
            prev = last.get(c["id"])
            want = "recommend" if keep else "capped"
            # write only when the official status (or its side) would otherwise be wrong
            if not prev or prev["decision"] != want or prev.get("selection") != e["selection"]:
                if keep and prev and prev["decision"] == "recommend":
                    continue                     # already official with this side (the AI's own line)
                lines.append((c, e, want, lk + i + 1))
        days[f"{lg}|{day}"] = {"locked": lk, "selected": min(room, len(xs)), "capped": max(0, len(xs) - room)}
    return {"selected": selected, "capped": capped, "lines": lines, "days": days}


def line(c: dict, e: dict, decision: str, day_rank: int, at: datetime, run: dict, ranking_model: str | None, per_day: int = DAILY_PICKS) -> dict:
    """One public ledger line. References the AI run the decision came from (private key and SHA-256)."""
    at_iso = at.isoformat(timespec="seconds")
    side = c["sides"].get(e["selection"]) or {}
    body = {"candidate": c["id"], "decision": decision, "selection": e["selection"], "at": at_iso, "day_rank": day_rank}
    return {"game_id": c["id"], "model_version": f"{VERSION}/{ranking_model or 'none'}", "inputs_hash": _h(body)[:16], "params_hash": _h(body)[:16],
            "generated_at": at_iso, "game_start": c["start_time"], "league": c["league"], "kind": c["kind"], "event_game_id": c["game_id"],
            "market": c["market"], "line_kind": c.get("line_kind"), "player": c.get("player"), "team": c.get("team"), "game": c["game"],
            "decision": decision, "selection": e["selection"], "evidence_quality": e.get("evidence_quality"),
            "model_side_prob": side.get("model_prob"), "model_pick": c.get("model_pick"),
            "agrees_with_model": e["selection"] == c.get("model_pick"), "daily_cap": per_day, "day_rank": day_rank,
            "private_key": run.get("private_key"), "private_sha256": run.get("private_sha256")}


def start_date(reader, store, now: datetime, write: bool) -> str:
    """CAP_FROM: env override, else the stored start, else (first run) tomorrow in Pacific time, stored write-once.
    Only a genuinely missing object starts the clock; any other read error stops the step (raised) rather than guess."""
    env = os.environ.get("MODELROOM_AI_DAILY_PICKS_FROM")
    if env:
        return env
    from modelroom.archive.store import ArchiveError
    try:
        return json.loads(reader.get(START_KEY))["from"]
    except ArchiveError as e:
        if "missing object" not in str(e):
            raise
    start = (now.astimezone(PT).date() + timedelta(days=1)).isoformat()
    if not write:
        return start
    body = json.dumps({"from": start, "per_league_day": DAILY_PICKS, "set_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
                       "note": "Model Picks daily cap (Moose 2026-12-19): starts the Pacific day after the first refresh with the cap."}).encode()
    try:
        store.put_once(START_KEY, body)
    except ArchiveError as e:
        if "already exists" not in str(e):
            raise
        return json.loads(reader.get(START_KEY))["from"]       # another run set it first: use that one
    return start
