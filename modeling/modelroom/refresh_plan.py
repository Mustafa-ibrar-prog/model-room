"""Refresh planner: decides whether a data refresh is due right now, and which one.

    python -m modelroom.refresh_plan due     [--now ISO]  → prints JSON; with GITHUB_OUTPUT set, writes run=, slots=, kind=
    python -m modelroom.refresh_plan next    [--now ISO]  → when the scheduler should next ask (JSON: at, reason)
    python -m modelroom.refresh_plan record  --slots a,b --status success|failed [--note ...]

Standard library only, so the scheduler's every-few-minutes check runs in seconds without installing anything.

Slots (all Pacific time):
  morning   07:00 PT every day             FULL refresh, today's AND tomorrow's games: schedules and status, injuries,
                                           projections, player-prop sportsbook lines (games not yet captured), game lines
  gamelines 12:00 PT every day             game lines only (spreads, totals, moneylines); no projections
  midday    12:30 PT every day             FULL refresh, today AND tomorrow (reuses the 12:00 game-line prices)
  afternoon 16:00 PT every day             FULL refresh, today AND tomorrow (late reports before evening games)
  (until 2026-11-27: lines 05:30 player points for today only, linesretry 09:30; retired, Moose 2026-11-27)
  inactives kickoff − 90 min, each NFL kickoff time   official NFL inactive lists (when a source is connected)
  pregame   start − 60 min, each game start time (NFL and NBA)   late scratches, confirmed lineups
            (− 30 min until 2026-12; moved to − 60 so projections are published before tip-off, Moose 2026-12-11)

A slot is due from its time until its window closes (morning / midday / afternoon: 3 hours; inactives: until the pregame
slot; pregame: until the game starts). Games sharing a start time share one slot. A slot that succeeded is
never run again (no duplicate refreshes); a failed one is retried on the next check while its window is open.
Every attempt is appended to modeling/preview-ledger/refresh_log.jsonl (append-only; nothing is rewritten).

`next` is what keeps the scheduler cheap: Supabase only dispatches a workflow once this time has arrived
(supabase/migrations/20261113000100_scheduler_wake.sql), instead of starting one every 5 minutes to ask. The slot
rules below stay the only source of truth; SQL never computes a slot time.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
ROOT = Path(__file__).resolve().parents[1]
LOG = Path(os.environ.get("MODELROOM_LEDGER_DIR", ROOT / "preview-ledger")) / "refresh_log.jsonl"
PUBLISHED = ROOT / "data" / "published"
# (2026-11-25) lines = 5:30 AM NBA player points to R2; linesretry = 9:30 AM retry of games whose 5:30 response had no
# player points; gamelines = 12:00 PM game-line fetch only; midday = 12:30 PM full refresh (injuries, lineups,
# projections; reuses the 12:00 prices). Game lines stay at exactly 7:00 AM (morning) and 12:00 PM (gamelines).
DAILY = (("lines", 5, 30), ("morning", 7, 0), ("linesretry", 9, 30), ("gamelines", 12, 0), ("midday", 12, 30), ("afternoon", 16, 0))
DAILY_WINDOW = timedelta(hours=3)
# The new slots start on 2026-11-26 (Pacific): on Nov 25 the old 12:00 refresh had already fetched game lines.
NEW_KINDS = {"lines", "linesretry", "gamelines"}
NEW_SCHEDULE_FROM = date(2026, 11, 26)
# From 2026-11-28 (Moose 2026-11-27) player-prop lines are checked inside each of the three full refreshes, for today's
# and tomorrow's games, so the 5:30 AM and 9:30 AM light slots are retired.
RETIRED_KINDS = {"lines", "linesretry"}
RETIRED_FROM = date(2026, 11, 28)
# How far back "missed" looks. The two daily days below, so a stale miss stops being reported and the alert clears.
MISSED_LOOKBACK = timedelta(days=2)
INACTIVES_BEFORE = timedelta(minutes=90)
# Moose 2026-12-11: − 60 min (was − 30). At − 30, 7 of 59 pregame refreshes from Nov 27 to Dec 11 published after the
# game had started (queueing behind another run plus a 15-minute median run). Slot ids are keyed on the game's start
# time, not on this offset, so the change creates no duplicate slots and earlier log lines keep their meaning.
PREGAME_BEFORE = timedelta(minutes=60)
# A slot that is due but has not succeeded is retried this often while its window is open.
RETRY_AFTER = timedelta(minutes=10)
# Never tell the scheduler to sleep longer than this, however far off the next slot looks: a game added to the
# schedule after this run would otherwise be missed.
MAX_SLEEP = timedelta(hours=4)


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def upcoming_starts(now: datetime) -> dict[str, set[datetime]]:
    """{league: start times} of scheduled games in the next 36 hours, from the published boards."""
    out: dict[str, set[datetime]] = {"nfl": set(), "nba": set()}
    for lg in out:
        f = PUBLISHED / f"{lg}.json"
        if not f.exists():
            continue
        try:
            games = json.loads(f.read_text()).get("upcoming") or []
        except (OSError, ValueError):
            continue
        for g in games:
            st = g.get("start_time")
            if not st or g.get("status") not in (None, "scheduled"):
                continue
            t = _ts(st)
            if now - timedelta(hours=1) <= t <= now + timedelta(hours=36):
                out[lg].add(t)
    return out


def recent_starts(now: datetime, hours: float = 36) -> dict[str, set[datetime]]:
    """{league: start times} of games that started in the last `hours` (published boards, upcoming + recent)."""
    out: dict[str, set[datetime]] = {"nfl": set(), "nba": set()}
    for lg in out:
        f = PUBLISHED / f"{lg}.json"
        if not f.exists():
            continue
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        for g in (d.get("upcoming") or []) + (d.get("recent") or []):
            st = g.get("start_time")
            if st and now - timedelta(hours=hours) <= _ts(st) <= now:
                out[lg].add(_ts(st))
    return out


def all_slots(now: datetime) -> list[dict]:
    """Every slot around `now`: the daily ones for yesterday, today and tomorrow, and one per game start time
    on the published boards (which reach 36 hours ahead)."""
    local = now.astimezone(PT)
    out = []
    for day in (local.date() - timedelta(days=1), local.date(), local.date() + timedelta(days=1)):
        for name, h, m in DAILY:
            at = datetime(day.year, day.month, day.day, h, m, tzinfo=PT).astimezone(UTC)
            if name in NEW_KINDS and day < NEW_SCHEDULE_FROM:
                continue                    # today's game lines already ran under the old noon refresh: never twice
            if name in RETIRED_KINDS and day >= RETIRED_FROM:
                continue
            out.append({"id": f"{name}:{day.isoformat()}", "kind": name, "at": at, "until": at + DAILY_WINDOW})
    starts = upcoming_starts(now)
    for lg, ts in starts.items():
        for t in ts:
            if lg == "nfl":
                out.append({"id": f"inactives:nfl:{t.isoformat()}", "kind": "inactives", "at": t - INACTIVES_BEFORE, "until": t - PREGAME_BEFORE})
            out.append({"id": f"pregame:{lg}:{t.isoformat()}", "kind": "pregame", "at": t - PREGAME_BEFORE, "until": t})
    return out


def slots(now: datetime) -> list[dict]:
    """Every slot whose window contains `now`."""
    return [s for s in all_slots(now) if s["at"] <= now < s["until"]]


def log_entries() -> list[dict]:
    if not LOG.exists():
        return []
    rows = []
    for line in LOG.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def due(now: datetime) -> list[dict]:
    done = {r["slot"] for r in log_entries() if r.get("status") == "success"}
    return sorted((s for s in slots(now) if s["id"] not in done), key=lambda s: s["at"])


def _recently_failed(now: datetime) -> set[str]:
    """Slots whose latest log line is a failure less than RETRY_AFTER ago (they wait out the retry delay)."""
    last: dict[str, dict] = {}
    for r in log_entries():
        last[r.get("slot")] = r
    out = set()
    for sid, r in last.items():
        if r.get("status") == "failed":
            try:
                if now - _ts(r["at"]) < RETRY_AFTER:
                    out.add(sid)
            except (KeyError, ValueError):
                out.add(sid)                      # unreadable time: be conservative
    return out


def next_check(now: datetime, attempted: set[str] | None = None) -> tuple[datetime, str]:
    """When the scheduler should next ask whether a refresh is due, and why.

    Due, and not yet tried   → now (2026-12-18): a slot that opened while the reporting run was busy (attempted = the
                               slots that run covered) and has no recent failure is picked up at the scheduler's next
                               tick, instead of waiting RETRY_AFTER on top of the run. The dispatch side still applies
                               its own limits (never two dispatches within 4 minutes, the lease, the 12-dispatch back-off).
    Due, tried or failed     → a short retry (RETRY_AFTER), so a failed slot is tried again while its window is open but
                               a slot this run could not finish is never re-dispatched in a tight loop.
    Nothing due              → the start of the next slot that has not succeeded, never more than MAX_SLEEP away.
    Earlier than `now` is never returned, so the scheduler cannot be put into a dispatch loop."""
    d = due(now)
    if d:
        tried = set(attempted or ()) | _recently_failed(now)
        fresh = [s for s in d if s["id"] not in tried]
        if fresh:
            return now, "due now: " + ",".join(s["id"] for s in fresh[:4])
        return now + RETRY_AFTER, "retry: " + ",".join(s["id"] for s in d[:4])
    done = {r["slot"] for r in log_entries() if r.get("status") == "success"}
    ahead = sorted((s for s in all_slots(now) if s["at"] > now and s["id"] not in done), key=lambda s: s["at"])
    if not ahead:
        return now + MAX_SLEEP, "no slot ahead on the boards; sleeping the maximum"
    nxt = ahead[0]
    if nxt["at"] <= now + MAX_SLEEP:
        return nxt["at"], f"next slot {nxt['id']}"
    return now + MAX_SLEEP, f"sleeping the maximum; next slot {nxt['id']} at {nxt['at'].isoformat(timespec='minutes')}"


def record(slot_ids: list[str], status: str, note: str | None = None, now: datetime | None = None) -> list[str]:
    """Append one line per slot; returns the slots written. A slot that already succeeded is never recorded as a new
    success (2026-12-18: a queued run used to re-record a slot an earlier run had finished); failures are always kept."""
    now = now or datetime.now(UTC)
    done = {r["slot"] for r in log_entries() if r.get("status") == "success"} if status == "success" else set()
    wrote = []
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        for s in dict.fromkeys(x for x in slot_ids if x):
            if s in done:
                continue
            f.write(json.dumps({"slot": s, "status": status, "at": now.isoformat(timespec="seconds"), "note": note}) + "\n")
            wrote.append(s)
    return wrote


def pending(slot_ids: list[str]) -> list[str]:
    """The given slots that have not succeeded yet (a queued run re-checks before refreshing: no duplicates)."""
    done = {r["slot"] for r in log_entries() if r.get("status") == "success"}
    return [s for s in slot_ids if s and s not in done]


def _schedule_text() -> str:
    def clock(h: int, m: int) -> str:
        return f"{(h - 1) % 12 + 1}:{m:02d} {'AM' if h < 12 else 'PM'}"
    labels = {"morning": "full refresh", "gamelines": "game lines", "midday": "full refresh", "afternoon": "full refresh"}
    daily = ", ".join(f"{clock(h, m)} {labels.get(n, n)}" for n, h, m in DAILY if n not in RETIRED_KINDS)
    return (f"{daily} PT; NFL kickoff − {int(INACTIVES_BEFORE.total_seconds() // 60)} min; "
            f"every game − {int(PREGAME_BEFORE.total_seconds() // 60)} min")


# Built from the slot table itself, so the text shown on the site can never list a retired slot again.
SCHEDULE_TEXT = _schedule_text()
# Daily slots that rebuild projections. Game lines (12:00) only fetch prices, so a board is not stale for missing it.
FULL_KINDS = ("morning", "midday", "afternoon")


def expected_success_since(now: datetime) -> datetime:
    """The time the latest successful refresh should be at least as new as: the start of the most recent full daily
    refresh whose window has already closed. Overnight that is yesterday's 4:00 PM slot, so the quiet gap until 7:00 AM
    is not stale; at 10:30 AM a board still from yesterday afternoon is (the 7:00 AM window closed at 10:00)."""
    local = now.astimezone(PT)
    closed = []
    for day in (local.date() - timedelta(days=1), local.date()):
        for name, h, m in DAILY:
            if name not in FULL_KINDS:
                continue
            at = datetime(day.year, day.month, day.day, h, m, tzinfo=PT).astimezone(UTC)
            if at + DAILY_WINDOW <= now:
                closed.append(at)
    return max(closed)


def status(now: datetime | None = None) -> dict:
    """For the site: the latest success, the latest success of each kind, recent failures, and missed slots
    (a daily slot whose window closed without a successful run in the last two days, or a game slot that
    only ever failed)."""
    now = now or datetime.now(UTC)
    rows = log_entries()
    ok = [r for r in rows if r.get("status") == "success"]
    bad = [r for r in rows if r.get("status") == "failed"][-10:]
    done = {r["slot"] for r in ok}
    by_kind = {}
    for r in ok:
        by_kind[r["slot"].split(":")[0]] = r
    missed = []
    local = now.astimezone(PT)
    for day in (local.date() - timedelta(days=1), local.date()):
        for name, h, m in DAILY:
            at = datetime(day.year, day.month, day.day, h, m, tzinfo=PT).astimezone(UTC)
            sid = f"{name}:{day.isoformat()}"
            if name in NEW_KINDS and day < NEW_SCHEDULE_FROM:
                continue
            if name in RETIRED_KINDS and day >= RETIRED_FROM:
                continue                    # retired slots never run, so they can't be missed (same rule as all_slots)
            if at + DAILY_WINDOW <= now and sid not in done:
                missed.append(sid)
    # Game slots come from the games' start times, so a pregame refresh that never started still counts as
    # missed (not only ones that were attempted and failed).
    for lg, ts in recent_starts(now).items():
        for t in sorted(ts):
            if lg == "nfl" and f"inactives:nfl:{t.isoformat()}" not in done and t - PREGAME_BEFORE <= now:
                missed.append(f"inactives:nfl:{t.isoformat()}")
            if f"pregame:{lg}:{t.isoformat()}" not in done:
                missed.append(f"pregame:{lg}:{t.isoformat()}")
    # A game slot that was attempted and never succeeded, from the ledger rather than the boards (the boards only
    # hold recent games). Bounded to the same two days as the daily slots: a refresh for a game that kicked off
    # last week can never happen now, and an alert that can never clear is an alert nobody reads.
    for r in rows:
        sl = r.get("slot", "")
        if sl.startswith(("pregame:", "inactives:")) and sl not in done and sl not in missed:
            try:
                t = _ts(sl.split(":", 2)[2])
            except ValueError:
                continue
            if now - MISSED_LOOKBACK <= t <= now:
                missed.append(sl)
    return {"last_success": ok[-1] if ok else None, "last_success_by_kind": by_kind, "recent_failures": bad, "missed": missed[-20:],
            "schedule": SCHEDULE_TEXT,
            "expected_success_since": expected_success_since(now).isoformat(timespec="seconds"),
            "next_check": next_check(now)[0].isoformat(timespec="seconds"),
            "triggers": "Supabase wakes a run only when a slot is due (pg_cron checks every 5 min inside Postgres); "
                        "GitHub's own schedule every 6 hours is the backup"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["due", "next", "record", "status", "pending"])
    ap.add_argument("--now")
    ap.add_argument("--slots", default="")
    ap.add_argument("--status", default="success", choices=["success", "failed"])
    ap.add_argument("--note")
    ap.add_argument("--attempted", default="", help="next: the slots the reporting run covered (comma-separated)")
    a = ap.parse_args(argv)
    now = _ts(a.now) if a.now else datetime.now(UTC)
    if a.cmd == "record":
        asked = [x for x in a.slots.split(",") if x]
        wrote = record(asked, a.status, a.note, now)
        skipped = [x for x in dict.fromkeys(asked) if x not in wrote]
        if skipped:
            print(f"refresh log: already done, not recorded again: {','.join(skipped)}", file=sys.stderr)
        return 0
    if a.cmd == "pending":
        left = pending(a.slots.split(","))
        print(json.dumps({"pending": left}))
        gh = os.environ.get("GITHUB_OUTPUT")
        if gh:
            with open(gh, "a") as f:
                f.write(f"pending={','.join(left)}\n")
        return 0
    if a.cmd == "next":
        at, why = next_check(now, {x for x in a.attempted.split(",") if x})
        print(json.dumps({"at": at.isoformat(timespec="seconds"), "reason": why}))
        gh = os.environ.get("GITHUB_OUTPUT")
        if gh:
            with open(gh, "a") as f:
                f.write(f"next_check={at.isoformat(timespec='seconds')}\nnext_reason={why}\n")
        return 0
    if a.cmd == "status":
        print(json.dumps(status(now), indent=1, default=str))
        return 0
    d = due(now)
    kinds = sorted({s["kind"] for s in d})
    out = {"run": bool(d), "slots": [s["id"] for s in d], "kinds": kinds}
    print(json.dumps(out))
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a") as f:
            f.write(f"run={'yes' if d else 'no'}\nslots={','.join(out['slots'])}\nkinds={','.join(kinds)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
