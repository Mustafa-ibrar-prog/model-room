"""Restore archived rows from the R2 archive into a SCRATCH table and prove them identical (TEST; Moose 2026-12-04).

Scratch mode, the only mode this tool offers: everything happens inside ONE database transaction that is always
rolled back, so nothing is left behind and no live table is written.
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


def test_odds(conn, store, table: str, league: str, max_segments: int) -> dict:
    import psycopg
    man = odds.read_manifest(store, PREFIX, table, league)
    segs = sorted(man["segments"], key=lambda s: s["first"])[:max_segments]
    out = {"table": f"odds.{table}", "league": league, "blocks": len(segs), "checks": {}, "problems": []}
    if not segs:
        out["problems"].append("no archived blocks")
        return out | {"ok": False}
    cols = segs[0]["columns"]
    first, last = segs[0]["first"], segs[-1]["last"]
    where, params = "league = %s and seq between %s and %s", (league, first, last)
    cur = conn.cursor()
    cur.execute("set time zone 'UTC'")
    live_before = _digest(cur, f"odds.{S._table(table)}", cols, where, params, "seq")
    rows, per_block = [], []
    for s in segs:
        b = store.get(s["key"])
        if ST.sha256(b) != s["sha256"]:
            out["problems"].append(f"{s['key']}: object checksum differs from the manifest")
            return out | {"ok": False}
        got = odds.from_parquet(b)
        per_block.append(len(got) == s["rows"])
        rows += got
    c = out["checks"]
    try:
        with conn.transaction():
            _scratch(cur, f"odds.{S._table(table)}")
            c["rows_loaded_first_pass"] = _copy_in(cur, cols, rows)
            c["rows_added_second_pass"] = _copy_in(cur, cols, rows)          # must be 0: no duplicates
            cur.execute(f"select count(*), count(distinct id), count(distinct seq), count(distinct content_key), count(distinct row_hash) from {SCRATCH}")
            n, d_id, d_seq, d_key, d_hash = cur.fetchone()
            c["row_count_matches_archive"] = n == sum(s["rows"] for s in segs) and all(per_block)
            c["ids_seqs_keys_hashes_distinct"] = n == d_id == d_seq == d_key == d_hash
            per = []
            for s in segs:                                                  # every field, block by block
                d = _digest(cur, SCRATCH, cols, where, (league, s["first"], s["last"]), "seq")
                per.append(d == (s["fields_sha256"], s["rows"]))
            c["every_field_matches_manifest_per_block"] = all(per)
            c["every_field_matches_live_table"] = _digest(cur, SCRATCH, cols, where, params, "seq") == live_before
            cur.execute(f"""with x as (select seq, prev_hash, row_hash, payload, lag(row_hash) over (order by seq) lr, lag(seq) over (order by seq) ls
                                       from {SCRATCH})
                            select count(*) filter (where row_hash <> encode(sha256(convert_to(prev_hash || payload, 'UTF8')), 'hex')),
                                   count(*) filter (where lr is not null and prev_hash <> lr),
                                   count(*) filter (where ls is not null and seq <> ls + 1),
                                   min(seq), max(seq),
                                   (select prev_hash from x order by seq limit 1) from x""")
            bad_hash, bad_link, gaps, mn, mx, first_prev = cur.fetchone()
            c["chain_hashes_valid"] = bad_hash == 0
            c["chain_links_valid"] = bad_link == 0 and first_prev == segs[0]["first_prev_hash"]
            c["seq_contiguous"] = gaps == 0 and (mn, mx) == (first, last)
            raise psycopg.Rollback()                                        # always: nothing is kept
    except Exception as e:  # noqa: BLE001
        if not isinstance(e, psycopg.Rollback):
            out["problems"].append(f"{type(e).__name__}: {str(e)[:200]}")
    c["scratch_rolled_back_and_gone"] = _gone(cur)
    c["live_range_unchanged"] = _digest(cur, f"odds.{S._table(table)}", cols, where, params, "seq") == live_before
    c["rows_loaded_first_pass"] = c.get("rows_loaded_first_pass", 0) == len(rows) and c.get("rows_loaded_first_pass")
    c["no_duplicates_on_second_pass"] = c.get("rows_added_second_pass") == 0
    out["rows"] = len(rows)
    out["seq_range"] = [first, last]
    out["ok"] = not out["problems"] and all(bool(v) for k, v in c.items() if k != "rows_added_second_pass")
    return out


def test_audit(conn, store, max_days: int) -> dict:
    import psycopg
    mk = f"{PREFIX}/audit/potd_model_outputs/manifest.json"
    man = json.loads(store.get(mk)) if store.exists(mk) else {"days": {}}
    days = sorted(man["days"].items())[:max_days]
    out = {"table": "odds.potd_model_outputs", "days": [d for d, _ in days], "checks": {}, "problems": []}
    if not days:
        out["problems"].append("no archived days")
        return out | {"ok": False}
    cols = days[0][1].get("columns", audit.COLS)
    where, params = "game_date = any(%s::date[])", ([d for d, _ in days],)
    cur = conn.cursor()
    cur.execute("set time zone 'UTC'")
    live_before = _digest(cur, "odds.potd_model_outputs", cols, where, params, "id")
    rows = []
    for d, m in days:
        b = store.get(m["key"])
        if ST.sha256(b) != m["sha256"]:
            out["problems"].append(f"{d}: object checksum differs from the manifest")
            return out | {"ok": False}
        rows += audit._rows(b)
    c = out["checks"]
    try:
        with conn.transaction():
            _scratch(cur, "odds.potd_model_outputs")
            c["rows_loaded_first_pass"] = _copy_in(cur, cols, rows)
            c["rows_added_second_pass"] = _copy_in(cur, cols, rows)
            cur.execute(f"select count(*), count(distinct id) from {SCRATCH}")
            n, d_id = cur.fetchone()
            c["row_count_matches_archive"] = n == sum(m["rows"] for _, m in days)
            c["ids_distinct"] = n == d_id
            c["every_field_matches_manifest_per_day"] = all(
                _digest(cur, SCRATCH, cols, "game_date = %s::date", (d,), "id") == (m["fields_sha256"], m["rows"]) for d, m in days)
            c["every_field_matches_live_table"] = _digest(cur, SCRATCH, cols, where, params, "id") == live_before
            raise psycopg.Rollback()
    except Exception as e:  # noqa: BLE001
        if not isinstance(e, psycopg.Rollback):
            out["problems"].append(f"{type(e).__name__}: {str(e)[:200]}")
    c["scratch_rolled_back_and_gone"] = _gone(cur)
    c["live_range_unchanged"] = _digest(cur, "odds.potd_model_outputs", cols, where, params, "id") == live_before
    c["rows_loaded_first_pass"] = c.get("rows_loaded_first_pass", 0) == len(rows) and c.get("rows_loaded_first_pass")
    c["no_duplicates_on_second_pass"] = c.get("rows_added_second_pass") == 0
    out["rows"] = len(rows)
    out["ok"] = not out["problems"] and all(bool(v) for k, v in c.items() if k != "rows_added_second_pass")
    return out


def run(conn, store, plan=(("snapshots", "nba", 6), ("snapshots", "nfl", 2), ("comparisons", "nba", 1), ("reports", "nba", 1)),
        audit_days: int = 2) -> dict:
    res = [test_odds(conn, store, t, lg, n) for t, lg, n in plan]
    if audit_days:
        res.append(test_audit(conn, store, audit_days))
    return {"tests": res, "ok": all(r["ok"] for r in res)}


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
