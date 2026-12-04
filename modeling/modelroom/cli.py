"""Command line: python -m modelroom <group> <command>.

  sources inventory [--docs]      build the data-source inventory
  sources validate [nba|nfl|all]  profile and check every processed dataset
  nba ingest                      download hoopR schedules, team and player box scores
  nba crosscheck [--season N]     Land of Basketball score cross-check (20 s between pages)
  nba odds                        optional: current lines from The Odds API (ODDS_API_KEY)
  nba lines                       load data/manual/nba_lines.csv
  nba backtest                    provisional walk-forward validation
  nfl ingest [--from DIR]         nflverse games, play-by-play and injuries
  nfl odds | nfl lines            same as NBA
  nfl backtest                    NFL walk-forward validation (writes params.json)
  nba project | nfl project       projections -> ledger -> published board for the site
  nba props                       NBA player-prop projections (next 3 days) -> ledger -> nba_props.json
  nba props-monitor               stored NBA prop predictions vs results, by model version -> props_monitor_nba.json
  nba props-shadow                active vs shadow candidates on identical player-games -> preview-ledger/reports/nba_props_shadow.json
  nba props-backtest              NBA prop walk-forward (tunes on 2021-22, tests 2022-23 to 2025-26; ~1 h)
  nfl props                       player-prop projections (+ stored market prices) -> ledger -> nfl_props.json
  injuries nba|nfl                fetch the injury sources, combine them -> injury_feed + injuries_live_<lg>.json
  nfl props-monitor               stored NFL prop predictions vs box scores, by version and depth rank -> props_monitor_nfl.json
  nfl weather                     TEST: store pregame NWS GFS MOS wind forecasts for open-air games (0.1.6 shadow)
  nfl props-backtest              walk-forward prop backtest (tunes on 2021-22, tests 2023-25; ~40 min)
  markets status                  which market-data providers are on, and why
  markets fetch nfl [--provider]  store a snapshot from each enabled provider (Polymarket US, Kalshi)
  markets depth nfl               order-book depth for Polymarket contracts the last props run flagged
  markets refresh nfl             fetch -> props -> depth -> props (the whole local loop)
  markets settle nfl              ask the exchanges which priced markets have officially settled; grade them
  markets report nfl              settle past contracts: model vs market accuracy, ROI, closing-line value
  markets backfill nfl --days 30  Kalshi: hourly price history of settled contracts (local only)
  markets replay nfl              price that history with the walk-forward model (then: markets report)
  markets sportsbook nba|nfl      sportsbook line history, movement, coverage and model-vs-book comparisons (TEST)
  ledger verify                   check the prediction ledgers' hash chains
  odds-store load|sync|verify|import --league nba|nfl
                                  sportsbook snapshots <-> append-only Supabase table odds.snapshots (TEST)
  history                         results history (recorded projections vs results) + performance files
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _sources(args) -> int:
    from modelroom.sources import inventory, validate

    if args.cmd == "inventory":
        path = inventory.write(docs=args.docs)
        print(f"Wrote {path}")
        return 0
    report = validate.run(args.league)
    for d in report["datasets"]:
        flag = "OK  " if d["ok"] else "FAIL"
        print(f"{flag} {d['dataset']}: {d['rows']:,} rows")
        for c in d["checks"]:
            if not c["ok"] or args.verbose:
                print(f"     {'pass' if c['ok'] else 'FAIL'}  {c['name']}  {c['detail']}")
    print("All datasets passed." if report["ok"] else "Some checks failed (see above).")
    return 0 if report["ok"] else 1


def _lines(league: str, cmd: str) -> int:
    from modelroom.sources import odds

    if league == "nba":
        from modelroom.nba.ingest import load

        games, _ = load()
    else:
        from modelroom.nfl.ingest import load_games

        games = load_games()
    if cmd == "odds":
        new = odds.collect_odds_api(league)
    else:
        new, problems = odds.load_manual(league)
        for p in problems:
            print(f"rejected {p}")
        if not len(new) and not problems:
            print(f"No manual file at {odds.manual_path(league)}. Copy modeling/templates/lines_template.csv there.")
    matched = odds.match_games(new, games, league)
    allrows = odds.store(league, matched)
    unmatched = int(matched["game_id"].isna().sum()) if len(matched) else 0
    print(f"{len(matched)} lines stored ({unmatched} not matched to a game); {len(allrows)} snapshots on file.")
    return 0


def _nba(args) -> int:
    from modelroom.nba import ingest

    if args.cmd == "ingest":
        from modelroom.nba import injuries
        from modelroom.sources import state

        summary = ingest.run()
        seasons = list(range(ingest.FIRST_SEASON, ingest.current_season() + 1))
        state.record("hoopr_schedule", seasons=summary["seasons"], latest_final=summary["latest_final"])
        state.record("hoopr_team_box", seasons=summary["seasons"])
        injuries.download(seasons)
        injuries.build(seasons)
        from modelroom.nba.props import data as prop_data

        summary["prop_players"] = prop_data.validate(prop_data.build())  # needs the player box scores just downloaded
        state.record("hoopr_player_box", seasons=summary["seasons"])
        _print(summary)
        return 0
    if args.cmd == "crosscheck":
        from modelroom.sources import land_of_basketball, reconcile

        if not args.no_fetch:
            land_of_basketball.collect(args.season or ingest.current_season())
        r = reconcile.nba_scores()
        print(f"Compared {r['compared']} games: {len(r.get('score_mismatches', []))} score mismatches, "
              f"{r.get('overtime_mismatches', 0)} overtime mismatches.")
        return 0 if r.get("ok") else 1
    if args.cmd in ("odds", "lines"):
        return _lines("nba", args.cmd)
    if args.cmd == "project":
        from modelroom.nba import pipeline

        _print(pipeline.run(days=args.days))
        return 0
    if args.cmd == "props":
        from modelroom.nba.props import pipeline as props

        _print(props.run(days=min(args.days, 3)))
        return 0
    if args.cmd == "props-monitor":
        from modelroom.nba.props import monitor

        _print(monitor.run())
        return 0
    if args.cmd == "props-shadow":
        from modelroom.nba.props import shadow

        _print(shadow.run())
        return 0
    if args.cmd == "props-backtest":
        from modelroom.nba.props import backtest as pb

        r = pb.run(log=lambda m: print(m, flush=True))
        _print({"test_log_loss": r["test_objective"], "vs_baseline": r["test"].get("overall_vs_baseline")})
        return 0
    if args.cmd == "backtest":
        from modelroom.nba import backtest, injuries

        games, team_games = ingest.load()
        report = backtest.run(games, team_games, player_box=injuries.load())
        _print({"test": {k: v for k, v in report["test"]["without_injuries"].items() if k in ("games", "margin", "total", "win_probability")}})
        return 0
    return 2


def _nfl(args) -> int:
    from modelroom.nfl import ingest

    if args.cmd == "ingest":
        from modelroom.nfl import player_data

        summary = ingest.run(local_dir=Path(args.from_dir) if args.from_dir else None)
        summary["players"] = player_data.run(download_current=None if args.from_dir else ingest.current_season())
        from modelroom.nfl import starters

        summary["starters"] = starters.summary(starters.build())
        _print(summary)
        return 0
    if args.cmd == "starters":
        from modelroom.nfl import starters

        _print(starters.summary(starters.build()))
        return 0
    if args.cmd == "weather":
        # TEST: store the current NWS GFS MOS forecast run for open-air games kicking off in the next 40 h (0.1.6 shadow).
        from modelroom.nfl import weather

        g = ingest.load_games()
        _print(weather.fetch(g[g["status"] == "scheduled"]))
        return 0
    if args.cmd in ("odds", "lines"):
        return _lines("nfl", args.cmd)
    if args.cmd == "props":
        from modelroom.nfl.props import pipeline as props

        _print(props.run(days=args.days))
        return 0
    if args.cmd == "props-monitor":
        from modelroom.nfl.props import monitor as nfl_monitor

        _print(nfl_monitor.run())
        return 0
    if args.cmd == "props-backtest":
        from modelroom.nfl.props import backtest as pb

        r = pb.run(log=lambda m: print(m, flush=True))
        _print({"test_log_loss": r["test_objective"], "vs_baseline": r["test"].get("overall_vs_baseline")})
        return 0
    if args.cmd == "backtest":
        from modelroom.nfl import backtest

        r = backtest.run()
        _print({"test": {k: r["test"]["model"][k] for k in ("games", "margin", "total", "win_probability")},
                "market": {k: {"model_mae": v["model_mae"], "market_mae": v["market_mae"]} for k, v in r["market_comparison"].items() if k != "note"}})
        return 0
    if args.cmd == "project":
        from modelroom.nfl import pipeline

        _print(pipeline.run(days=args.days))
        return 0
    return 2


def _markets(args) -> int:
    from modelroom.markets import run as markets

    if args.cmd == "status":
        _print(markets.provider_status())
        return 0
    if args.cmd == "depth":
        _print(markets.depth(args.league))
        return 0
    if args.cmd == "refresh":
        _print(markets.refresh(args.league))
        return 0
    if args.cmd == "settle":
        _print(markets.settle(args.league))
        return 0
    if args.cmd == "report":
        from modelroom.markets import evaluation

        _print(evaluation.report(args.league))
        return 0
    if args.cmd == "backfill":
        from modelroom.markets import history

        _print(history.backfill_kalshi(args.league, days=args.days))
        return 0
    if args.cmd == "sportsbook":
        from modelroom.markets import sportsbook

        res = sportsbook.run(args.league, write_store=not args.dry_run)
        _print(res)
        return 0 if all(res.get(k, True) for k in ("comparisons_chain_ok", "reports_chain_ok", "snapshots_chain_ok")) else 1
    if args.cmd == "replay":
        from modelroom.markets import history

        _print(history.replay(args.league))
        return 0
    providers = None if args.provider == "all" else [args.provider]
    _print(markets.fetch(args.league, providers, days=args.days))
    return 0


def _history(args) -> int:
    from modelroom import history

    _print(history.run(tuple(args.league.split(",")) if getattr(args, "league", None) else ("nfl", "nba")))
    return 0


def _ledger(args) -> int:
    from modelroom.common import ledger
    from modelroom.common.paths import ledger_path

    for league in ("nba", "nfl", "nfl_props", "nba_props", "nfl_weather", "potd", "potd_grades"):
        for name, n in ledger.verify_series(ledger_path(league)).items():
            print(f"{name}: {n} predictions, chain intact")
    from modelroom import picks as P
    for league in ("nfl", "nba"):                                                        # picks and their grade log
        for base in (P.picks_path(league), P.prop_picks_path(league)):
            for name, n in ledger.verify_series(base).items():
                print(f"{name}: {n} picks, chain intact")
        for name, n in P.verify_grades(league).items():
            print(f"{name}: {n} grade records, chain intact")
    for name, n in ledger.verify_series(ledger_path("nba_props_hybrid_shadow")).items():  # hybrid shadow (research)
        print(f"{name}: {n} records, chain intact")
    for f in sorted(ledger_path("nba_props").parent.glob("nba_props_shadow_*.jsonl")):   # NBA shadow candidates
        print(f"{f.name}: {ledger.verify(f)} predictions, chain intact")
    return 0


def _injuries(args) -> int:
    from modelroom.injuries import merge

    _print(merge.run(args.league))
    return 0


def _odds_store(args) -> int:
    import json as _json
    from modelroom.sources import odds_store as OS
    res = OS.cmd(args.cmd, args.league, path=args.path, batch=args.batch)
    print(_json.dumps(res, indent=1, default=str))
    if args.cmd == "load":
        return 0  # an integrity problem is reported (workflow warning) but never stops the refresh from using its lines
    v = res.get("verify") if args.cmd not in ("verify", "verify-full", "verify-anchors") else res
    return 0 if (v is None or v.get("ok", True)) else 1


def _archive(args) -> int:
    import json as _json
    from modelroom.archive import run as AR
    res = AR.main(args.cmd, args.local, args.ledgers, args.include_audit, use_supabase=not args.no_supabase, write_index=not args.no_index)
    print(_json.dumps(res, indent=1, default=str))
    return 0 if res["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="modelroom", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="group", required=True)

    s = sub.add_parser("sources")
    s.add_argument("cmd", choices=["inventory", "validate"])
    s.add_argument("league", nargs="?", default="all", choices=["nba", "nfl", "all"])
    s.add_argument("--docs", action="store_true", help="also write docs/data-inventory.md")
    s.add_argument("--verbose", action="store_true")

    b = sub.add_parser("nba")
    b.add_argument("cmd", choices=["ingest", "crosscheck", "odds", "lines", "backtest", "project", "props", "props-backtest", "props-monitor", "props-shadow"])
    b.add_argument("--days", type=int, default=7, help="project: how many days ahead")
    b.add_argument("--season", type=int)
    b.add_argument("--no-fetch", action="store_true", help="crosscheck: use saved snapshots only")

    f = sub.add_parser("nfl")
    f.add_argument("cmd", choices=["ingest", "odds", "lines", "backtest", "project", "props", "props-backtest", "props-monitor", "starters", "weather"])
    f.add_argument("--days", type=int, default=10, help="project: how many days ahead")
    f.add_argument("--from", dest="from_dir", help="folder with play_by_play_<season>.parquet / injuries_<season>.parquet")

    mk = sub.add_parser("markets")
    mk.add_argument("cmd", choices=["status", "fetch", "depth", "refresh", "settle", "report", "backfill", "replay", "sportsbook"])
    mk.add_argument("league", nargs="?", default="nfl", choices=["nfl", "nba"])
    mk.add_argument("--provider", default="all", choices=["all", "polymarket_us", "kalshi"])
    mk.add_argument("--days", type=int, default=10)
    mk.add_argument("--dry-run", action="store_true", help="sportsbook: analyse but write nothing to the store")

    sub.add_parser("ledger").add_argument("cmd", choices=["verify"])
    ar = sub.add_parser("archive", help="private R2 archive of odds tables, closed ledgers and audit days (TEST; copies only)")
    ar.add_argument("cmd", choices=["check", "dryrun", "run", "verify"])
    ar.add_argument("--no-supabase", action="store_true", help="ledgers only: no Supabase reads at all")
    ar.add_argument("--local", help="write to this folder instead of R2 (no credentials needed)")
    ar.add_argument("--ledgers", help="ledger folder to copy closed weekly files from")
    ar.add_argument("--include-audit", action="store_true", help="also copy closed days of odds.potd_model_outputs")
    ar.add_argument("--no-index", action="store_true", help="don't write pointers into archive.objects (no Supabase writes at all)")
    os_ = sub.add_parser("odds-store", help="sportsbook snapshots <-> append-only Supabase table (TEST)")
    os_.add_argument("cmd", choices=["load", "sync", "verify", "verify-full", "verify-anchors", "import"])
    os_.add_argument("--league", required=True, choices=["nba", "nfl"])
    os_.add_argument("--path", default=None)
    os_.add_argument("--batch", default=None)
    h = sub.add_parser("history", help="results history + performance files for the website")
    h.add_argument("--league", help="comma-separated leagues to build (default: nfl,nba)")
    pd_ = sub.add_parser("potd", help="TEST: NBA Pick of the Day (one NBA player prop; frozen once a day; graded)")
    pd_.add_argument("--league", help="nba (NBA only; anything else is ignored)")
    ij = sub.add_parser("injuries", help="fetch + combine injury sources (official NBA report, ESPN, nflverse)")
    ij.add_argument("league", choices=["nba", "nfl"])

    args = p.parse_args(argv)
    handler = {"sources": _sources, "nba": _nba, "nfl": _nfl, "markets": _markets, "ledger": _ledger, "history": _history, "potd": _potd, "injuries": _injuries, "odds-store": _odds_store, "archive": _archive}[args.group]
    return handler(args)


def _potd(args) -> int:
    from modelroom import potd

    _print(potd.run(tuple((args.league or "nba").split(","))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
