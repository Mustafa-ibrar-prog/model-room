"""Research for Gemini's decisions (TEST, Moose 2026-11-30): free sources this pipeline fetches itself.

Gemini cannot search the web on our free key (verified 2026-11-30, see client.py), so it reads what is collected here.
Every item carries its source name, URL (when there is one), publication / update time, retrieval time and a status:

  confirmed     an official filing (the NBA's own injury report) or a team-submitted status
  unconfirmed   a status with no team report behind it, or an injury update older than STALE_HOURS
  conflicting   two sources disagree about the same player (both are listed)
  reported      a news article: what a reporter wrote, not an official statement

Sources (all free, no key, TEST only; ESPN licensing is still to be checked before production, as for the injury feed):
  injury feed   data/published/injuries_live_<league>.json (official NBA report + ESPN, already merged by the refresh)
  ESPN news     site.api.espn.com .../news (league) and each game's .../summary (game notes, team news, NFL venue weather)
  NWS forecast  evidence_nfl.json wind (already collected by the refresh)
Nothing here changes a prediction. Article text is trimmed; nothing is stored beyond the decision record.
"""
from __future__ import annotations

import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone

UA = {"User-Agent": "ModelRoom-TEST/1.0 (research; contact via repository)"}
ESPN = {"nba": "basketball/nba", "nfl": "football/nfl"}
STALE_HOURS = 36
TEXT_MAX = 320
# ESPN abbreviations that differ from the ones our NFL data (nflverse) uses
NFL_ABBR = {"LAR": "LA", "WSH": "WAS"}
NBA_ABBR = {"NOP": "NO", "SAS": "SA", "NYK": "NY", "UTA": "UTAH", "GSW": "GS", "WAS": "WSH"}


def _get(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _clip(t: str | None, n: int = TEXT_MAX) -> str:
    t = re.sub(r"\s+", " ", (t or "")).strip()
    return t if len(t) <= n else t[: n - 1].rsplit(" ", 1)[0] + "…"


def _abbr(league: str, a: str | None) -> str | None:
    if not a:
        return a
    return (NFL_ABBR if league == "nfl" else NBA_ABBR).get(a, a)


class Collector:
    def __init__(self, league: str, now: datetime, fetch=_get):
        self.league, self.now, self.fetch = league, now, fetch
        self.items: list[dict] = []
        self.errors: list[str] = []
        self.retrieved = now.isoformat(timespec="seconds")

    def add(self, **kw) -> None:
        kw.setdefault("retrieved", self.retrieved)
        kw["id"] = f"r{len(self.items) + 1}"
        kw["text"] = _clip(kw.get("text"))
        self.items.append(kw)

    # ---------------------------------------------------------------- our merged injury feed
    def injuries(self, feed: dict, teams: set[str]) -> None:
        if not feed:
            self.errors.append("injury feed missing")
            return
        url_official = ((feed.get("sources") or {}).get("nba_official") or {}).get("url")
        by_player: dict[str, list[dict]] = {}
        for p in feed.get("players", []):
            if p.get("team") not in teams or not p.get("current", True) or p.get("long_term"):
                continue
            if p.get("status") in (None, "available") and not p.get("restriction"):
                continue
            by_player.setdefault(str(p.get("player_id")), []).append(p)
        for pid, rows in by_player.items():
            statuses = {r.get("status") for r in rows}
            for r in rows:
                rt = r.get("report_time")
                stale = r.get("stale") or (rt and self.now - datetime.fromisoformat(rt) > timedelta(hours=STALE_HOURS))
                official = r.get("source") == "nba_official"
                status = ("conflicting" if len(statuses) > 1 or r.get("conflict") else
                          "confirmed" if (official or r.get("confirmed")) and not stale else "unconfirmed")
                restr = f" Minutes restriction{' about ' + str(r['restriction_minutes']) if r.get('restriction_minutes') else ''}." if r.get("restriction") else ""
                text = f"{r['player']} ({r['team']}): {r.get('raw_status') or r.get('status')}" + (f", {r['detail']}" if r.get("detail") else "") + f".{restr}"
                if r.get("comment") and r["comment"] != "None":
                    text += " " + r["comment"]
                self.add(kind="injury", source="NBA official injury report" if official else "ESPN injury report",
                         url=url_official if official else f"https://www.espn.com/{self.league}/injuries",
                         published=rt, status=status, team=r["team"], player_id=pid, player=r["player"],
                         injury_status=r.get("status"), stale=bool(stale), text=text)

    # ---------------------------------------------------------------- ESPN news and game notes
    def espn(self, games: list[dict]) -> None:
        base = f"https://site.api.espn.com/apis/site/v2/sports/{ESPN[self.league]}"
        try:
            news = self.fetch(f"{base}/news?limit=40")
            for a in news.get("articles", [])[:40]:
                self._article(a, "ESPN news")
        except Exception as e:  # noqa: BLE001
            self.errors.append(f"ESPN league news unavailable ({type(e).__name__})")
        # map our games to ESPN events by date + teams (NBA game ids already are ESPN ids)
        events: dict[tuple, str] = {}
        if self.league == "nfl":
            dates = sorted({g["start_time"][:10].replace("-", "") for g in games} | {(datetime.fromisoformat(g["start_time"]) - timedelta(hours=8)).strftime("%Y%m%d") for g in games})
            for d in dates:
                try:
                    sb = self.fetch(f"{base}/scoreboard?dates={d}")
                except Exception as e:  # noqa: BLE001
                    self.errors.append(f"ESPN scoreboard {d} unavailable ({type(e).__name__})")
                    continue
                for ev in sb.get("events", []):
                    comp = (ev.get("competitions") or [{}])[0]
                    side = {c.get("homeAway"): _abbr("nfl", (c.get("team") or {}).get("abbreviation")) for c in comp.get("competitors", [])}
                    events[(side.get("home"), side.get("away"))] = ev.get("id")
        for g in games:
            eid = str(g["game_id"]) if self.league == "nba" else events.get((g["home"], g["away"]))
            if not eid:
                self.errors.append(f"no ESPN event for {g['away']}@{g['home']}")
                continue
            try:
                s = self.fetch(f"{base}/summary?event={eid}")
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"ESPN game summary unavailable for {g['away']}@{g['home']} ({type(e).__name__})")
                continue
            for a in ((s.get("news") or {}).get("articles") or [])[:8]:
                self._article(a, "ESPN game news", game_id=str(g["game_id"]))
            w = (s.get("gameInfo") or {}).get("weather")
            if w and self.league == "nfl":
                parts = [f"{w['temperature']}°F" if w.get("temperature") is not None else None, w.get("displayValue")]
                self.add(kind="weather", source="ESPN game info", url=f"https://www.espn.com/nfl/game/_/gameId/{eid}", published=None,
                         status="reported", game_id=str(g["game_id"]), text=f"{g['away']} @ {g['home']} venue weather: " + ", ".join(p for p in parts if p))

    def _article(self, a: dict, source: str, game_id: str | None = None) -> None:
        url = ((a.get("links") or {}).get("web") or {}).get("href")
        if url and any(x.get("url") == url for x in self.items):
            return
        cats = a.get("categories") or []
        athletes = [c.get("description") for c in cats if c.get("type") == "athlete" and c.get("description")]
        teams = [c.get("description") for c in cats if c.get("type") == "team" and c.get("description")]
        self.add(kind="news", source=source, url=url, published=a.get("lastModified") or a.get("published"), status="reported",
                 game_id=game_id, players=athletes[:6], teams=teams[:4], text=f"{a.get('headline', '')}. {a.get('description') or ''}")

    # ---------------------------------------------------------------- NWS wind (already collected by the refresh)
    def weather(self, evidence: dict, games: list[dict]) -> None:
        w = (evidence or {}).get("weather") or {}
        for g in games:
            x = w.get(str(g["game_id"]))
            if not x:
                continue
            if x.get("wind_mph") is not None:
                self.add(kind="weather", source="NWS GFS MOS forecast", url="https://mesonet.agron.iastate.edu/mos/", published=x.get("forecast_issued"),
                         status="reported", game_id=str(g["game_id"]), text=f"{g['away']} @ {g['home']}: forecast wind {x['wind_mph']} mph near kickoff ({x.get('roof') or 'open air'}).")
            elif x.get("roof") in ("dome", "closed"):
                self.add(kind="weather", source="Schedule (nflverse)", url=None, published=None, status="confirmed", game_id=str(g["game_id"]),
                         text=f"{g['away']} @ {g['home']}: played indoors ({x['roof']}); weather does not apply.")


def relevant(items: list[dict], teams: set[str], names: set[str], game_ids: set[str], team_names: set[str]) -> list[dict]:
    """Keep news that names a player or team on today's slate, or belongs to one of its games."""
    out = []
    for it in items:
        if it["kind"] != "news":
            out.append(it)
            continue
        if it.get("game_id") in game_ids or any(n in names for n in it.get("players", [])) or any(t in team_names for t in it.get("teams", [])):
            out.append(it)
    return out


def collect(league: str, games: list[dict], injuries: dict, evidence: dict, names: set[str], team_names: set[str], now: datetime | None = None, fetch=_get) -> dict:
    now = now or datetime.now(timezone.utc)
    c = Collector(league, now, fetch)
    teams = {g["home"] for g in games} | {g["away"] for g in games}
    c.injuries(injuries, teams)
    c.espn(games)
    if league == "nfl":
        c.weather(evidence, games)
    items = relevant(c.items, teams, names, {str(g["game_id"]) for g in games}, team_names)
    for i, it in enumerate(items, 1):
        it["id"] = f"r{i}"
    counts: dict[str, int] = {}
    for it in items:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    return {"retrieved_at": c.retrieved, "items": items, "errors": c.errors, "counts": counts,
            "web_search": "off: the free Gemini key is refused for Google Search grounding (verified 2026-11-30); Gemini reads only these items"}
