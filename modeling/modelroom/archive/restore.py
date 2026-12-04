"""Restore archived rows from the R2 archive into a SCRATCH table and prove them identical (TEST; Moose 2026-12-04).

Scratch mode, the only mode this tool offers: everything happens inside ONE database transaction that is always
rolled back, so nothing is left behind and no live table is written.
  Each archived block (and each audit day) is restored in its OWN transaction, so scratch data never piles up in the
  database; the run stops before a block if the database is over a safety limit (450 MB of the 500 MB plan).
  1. A TEMP scratch table shaped like the live table (LIKE ... INCLUDING DEFAULTS, CONSTRAINTS, INDEXES): its unique
     constraints refuse duplicate ids, seqs, content keys and row hashes. No identity column, no triggers.
  2. Every archived row of the chosen blocks is loaded with COPY (each field's exact database text) into a staging
     table, then moved with INSERT ... ON CONFLICT DO NOTHING. The load is run TWICE; the second pass must add 0 rows.
  3. Verified inside the database (only digests and counts come back):
     - rows per block = the manifest's count;
     - a digest of every field of every row (ids, timestamps, hashes, payloads) = the manifest's fields_sha256 = the
       live table's digest of the same range;
     - ids, seqs, content keys and row hashes are all distinct;
     - odds tables: every row_hash = sha256(prev_hash || payload), every prev_hash links to the row before, seq has no
       gaps, and the first row links to the block's recorded first_prev_hash.
  4. Rolled back; then it confirms the scratch tables are gone and the live digest of the same range is unchanged.

    python -m modelroom.archive.restore > restore_test.json
"""
from __future__ import annotations

import json
import sys

from modelroom.sources import odds_store as S

from . import audit, odds
from . import store as ST

PREFIX = "v1"
SCRATCH, STAGE = "restore_scratch", "restore_stage"


def _digest(cur, rel: str, cols: list[str], where: str, params: tuple, order: str) -> tuple[str, int]:
    fields = ", ".join(f"coalesce({c}::text, E'\\\\N')" for c in cols)
    cur.execute(f"select encode(sha256(convert_to(coalesce(string_agg(concat_ws(E'\\x1f', {fields}), E'\\n' order by {order}), ''), 'UTF8')), 'hex'), "
                f"count(*) from {rel} where {where}", params)
    d, n = cur.fetchone()
    return d, int(n)


def _copy_in(cur, cols: list[str], rows: list[dict]) -> int:
    """COPY rows (each field's exact text) into the staging table, then into the scratch table; returns rows added."""
    cur.execute(f"truncate {STAGE}")
    with cur.copy(f"copy {STAGE} ({', '.join(cols)}) from stdin") as cp:
        for r in rows:
            cp.write_row([None if odds._is_null(r.get(c)) else str(r[c]) for c in cols])
    cur.execute(f"insert into {SCRATCH} ({', '.join(cols)}) select {', '.join(cols)} from {STAGE} on conflict do nothing")
    return cur.rowcount


def _scratch(cur, live: str) -> None:
    cur.execute(f"create temp table {SCRATCH} (like {live} including defaults including constraints including indexes) on commit drop")
    cur.execute(f"create temp table {STAGE} (like {live} including defaults) on commit drop")


def _gone(cur) -> bool:
    cur.execute(f"select to_regclass('pg_temp.{SCRATCH}') is null and to_regclass('pg_temp.{STAGE}') is null")
    return bool(cur.fetchone()[0])


def _db_bytes(cur) -> int:
    cur.execute("select pg_database_size(current_database())")
    return int(cur.fetchone()[0])


def _block(conn, cur, live: str, cols: list[str], rows: list[dict], where: str, params: tuple, order: str,
           expect: tuple[str, int], chained: bool, guard_bytes: int) -> dict:
    """One block (or one day) restored into scratch inside its own transaction, verified, rolled back."""
    import psycopg
    c, problems = {}, []
    live_before = _digest(cur, live, cols, where, params, order)
    size_before = _db_bytes(cur)
    if size_before > guard_bytes:
        return {"checks": {}, "problems": [f"database {size_before} bytes is over the {guard_bytes} safety limit: not started"], "ok": False}
    peak = size_before
    try:
        with conn.transaction():
            _scratch(cur, live)
            c["rows_loaded_first_pass"] = _copy_in(cur, cols, rows)
            c["rows_added_second_pass"] = _copy_in(cur, cols, rows)          # must be 0: no duplicates
            peak = max(peak, _db_bytes(cur))
            if chained:
                cur.execute(f"select count(*), count(distinct id), count(distinct seq), count(distinct content_key), count(distinct row_hash) from {SCRATCH}")
                n, *distinct = cur.fetchone()
            else:
                cur.execute(f"select count(*), count(distinct id) from {SCRATCH}")
                n, *distinct = cur.fetchone()
            c["row_count_matches_archive"] = n == expect[1] == len(rows)
            c["ids_distinct" if not chained else "ids_seqs_keys_hashes_distinct"] = all(x == n for x in distinct)
            c["every_field_matches_manifest"] = _digest(cur, SCRATCH, cols, where, params, order) == expect
            c["every_field_matches_live_table"] = _digest(cur, SCRATCH, cols, where, params, order) == live_before
            if chained:
                cur.execute(f"""with x as (select seq, prev_hash, row_hash, payload, lag(row_hash) over (order by seq) lr, lag(seq) over (order by seq) ls
                                           from {SCRATCH})
                                select count(*) filter (where row_hash <> encode(sha256(convert_to(prev_hash || payload, 'UTF8')), 'hex')),
                                       count(*) filter (where lr is not null and prev_hash <> lr),
                                       count(*) filter (where ls is not null and seq <> ls + 1), min(seq), max(seq),
                                       (select prev_hash from x order by seq limit 1), (select row_hash from x order by seq desc limit 1) from x""")
                bad_hash, bad_link, gaps, mn, mx, first_prev, last_hash = cur.fetchone()
                c["chain_hashes_valid"] = bad_hash == 0
                c["chain_links_valid_inside_block"] = bad_link == 0
                c["seq_contiguous"] = gaps == 0 and (mn, mx) == (params[1], params[2])
                c["_first_prev_hash"], c["_last_row_hash"] = first_prev, last_hash
            raise psycopg.Rollback()                                        # always: nothing is kept
    except Exception as e:  # noqa: BLE001
        if not isinstance(e, psycopg.Rollback):
            problems.append(f"{type(e).__name__}: {str(e)[:200]}")
    c["scratch_rolled_back_and_gone"] = _gone(cur)
    c["live_unchanged"] = _digest(cur, live, cols, where, params, order) == live_before
    c["no_duplicates_on_second_pass"] = c.get("rows_added_second_pass") == 0
    c["all_rows_loaded"] = c.get("rows_loaded_first_pass") == len(rows)
    ok = not problems and all(bool(v) for k, v in c.items() if not k.startswith("_") and k not in ("rows_added_second_pass", "rows_loaded_first_pass"))
    return {"checks": c, "problems": problems, "ok": ok, "db_bytes_before": size_before, "db_bytes_peak": peak}


def test_odds(conn, store, table: str, league: str, max_segments: int | None = None, guard_bytes: int = 450_000_000) -> dict:
    """Every archived block of one table and league, each in its own rolled-back transaction, then the links between
    blocks: each block's first prev_hash must equal the previous restored block's last row_hash (64 zeros for seq 1)."""
    man = odds.read_manifest(store, PREFIX, table, league)
    segs = sorted(man["segments"], key=lambda s: s["first"])[:max_segments]
    out = {"table": f"odds.{table}", "league": league, "blocks": [], "problems": []}
    if not segs:
        return out | {"problems": ["no archived blocks"], "ok": False}
    cur = conn.cursor()
    cur.execute("set time zone 'UTC'")
    live = f"odds.{S._table(table)}"
    prev = S.GENESIS
    for s in segs:
        b = store.get(s["key"])
        if ST.sha256(b) != s["sha256"]:
            out["blocks"].append({"seq": [s["first"], s["last"]], "ok": False, "problems": ["object checksum differs from the manifest"]})
            continue
        rows = odds.from_parquet(b)
        r = _block(conn, cur, live, s["columns"], rows, "league = %s and seq between %s and %s", (league, s["first"], s["last"]), "seq",
                   (s["fields_sha256"], s["rows"]), True, guard_bytes)
        c = r["checks"]
        c["links_to_previous_block"] = c.pop("_first_prev_hash", None) == prev == s["first_prev_hash"]
        last = c.pop("_last_row_hash", None)
        c["last_hash_matches_manifest"] = last == s["last_row_hash"]
        prev = last
        r["ok"] = r["ok"] and c["links_to_previous_block"] and c["last_hash_matches_manifest"]
        out["blocks"].append({"seq": [s["first"], s["last"]], "rows": len(rows), "object_sha256": s["sha256"], **r})
    out["rows"] = sum(b.get("rows", 0) for b in out["blocks"])
    out["ok"] = all(b["ok"] for b in out["blocks"]) and len(out["blocks"]) == len(segs)
    return out


def test_audit(conn, store, max_days: int | None = None, guard_bytes: int = 450_000_000) -> dict:
    mk = f"{PREFIX}/audit/potd_model_outputs/manifest.json"
    man = json.loads(store.get(mk)) if store.exists(mk) else {"days": {}}
    days = sorted(man["days"].items())[:max_days]
    out = {"table": "odds.potd_model_outputs", "blocks": [], "problems": []}
    if not days:
        return out | {"problems": ["no archived days"], "ok": False}
    cur = conn.cursor()
    cur.execute("set time zone 'UTC'")
    for d, m in days:
        b = store.get(m["key"])
        if ST.sha256(b) != m["sha256"]:
            out["blocks"].append({"day": d, "ok": False, "problems": ["object checksum differs from the manifest"]})
            continue
        rows = audit._rows(b)
        r = _block(conn, cur, "odds.potd_model_outputs", m.get("columns", audit.COLS), rows, "game_date = %s::date", (d,), "id",
                   (m["fields_sha256"], m["rows"]), False, guard_bytes)
        out["blocks"].append({"day": d, "rows": len(rows), "object_sha256": m["sha256"], **r})
    out["rows"] = sum(b.get("rows", 0) for b in out["blocks"])
    out["ok"] = all(b["ok"] for b in out["blocks"]) and len(out["blocks"]) == len(days)
    return out


ALL = (("snapshots", "nba"), ("snapshots", "nfl"), ("comparisons", "nba"), ("comparisons", "nfl"), ("reports", "nba"), ("reports", "nfl"))


def run(conn, store, plan=None, audit_days: int | None = None, include_audit: bool = True) -> dict:
    """Default: EVERY archived block of every table and league, and every archived audit day."""
    res = [test_odds(conn, store, t, lg, n) for t, lg, *rest in (plan or ALL) for n in [rest[0] if rest else None]]
    if include_audit:
        res.append(test_audit(conn, store, audit_days))
    blocks = [b for r in res for b in r["blocks"]]
    return {"tests": res, "blocks": len(blocks), "rows": sum(b.get("rows", 0) for b in blocks),
            "db_bytes_peak": max((b.get("db_bytes_peak", 0) for b in blocks), default=0), "ok": all(r["ok"] for r in res)}


def main() -> int:
    store = ST.reader_from_env()                                     # the READ-ONLY token
    conn = S.connect()
    try:
        out = run(conn, store)
    finally:
        conn.close()
    print(json.dumps(out, indent=1))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
