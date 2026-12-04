"""Copy CLOSED days of the private Pick of the Day audit table (odds.potd_model_outputs) into the archive, one object per
game date (TEST; Moose 2026-11-23). Read-only toward the table: its rows, triggers and write behaviour are untouched.

The table holds model outputs only (no market prices, lines or decisions), so the archive does too. A day is closed
once its games are two days old. Verification: row count per day equals the database's, and the SHA-256 of the day's
rows in canonical JSON (ordered by id) matches before and after upload.
Layout: {prefix}/audit/potd_model_outputs/{game_date}.parquet + manifest.json.
"""
from __future__ import annotations

import io
import json
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from modelroom.sources import odds_store as S

from .odds import _is_null, fields_digest
from .store import sha256

COLS = ["id", "game_date", "game_id", "game_start", "player_id", "player", "team", "opp", "stat", "model_version", "params_hash",
        "board_generated_at", "projection", "reference", "reference_value", "model_side", "model_prob", "explanation", "contributions",
        "run_id", "inserted_at"]


def _db_day_digest(conn, d: str) -> tuple[str, int]:
    """Digest of every field of a day's rows, computed inside the database (ordered by id); only the digest comes back."""
    fields = ", ".join(f"coalesce({c}::text, E'\\\\N')" for c in COLS)
    cur = conn.cursor()
    cur.execute(f"select encode(sha256(convert_to(coalesce(string_agg(concat_ws(E'\\x1f', {fields}), E'\\n' order by id), ''), 'UTF8')), 'hex'), "
                "count(*) from odds.potd_model_outputs where game_date = %s", (d,))
    h, n = S._fetchone(cur)
    return h, int(n)


def _to_parquet(rows: list[dict]) -> bytes:
    df = pd.DataFrame(rows, columns=COLS).astype(object)
    for c in COLS:
        df[c] = [None if _is_null(v) else str(v) for v in df[c]]
    buf = io.BytesIO()
    df.to_parquet(buf, index=False, compression="zstd")
    return buf.getvalue()


def _rows(b: bytes) -> list[dict]:
    return pd.read_parquet(io.BytesIO(b)).to_dict("records")


def archive_days(conn, store, prefix: str, today: date | None = None, max_days: int = 60) -> dict:
    """Copy each CLOSED day (games two or more days old) not yet archived with identical contents. Every column is kept,
    exactly as the database prints it; the day's field digest is checked against the database's own digest and the
    read-back object before the manifest records it. Re-running copies nothing new (no duplicates): a day is re-copied,
    to the same key, only if its rows in the database differ from the archived copy."""
    today = today or datetime.now(timezone.utc).date()
    mk = f"{prefix}/audit/potd_model_outputs/manifest.json"
    man = json.loads(store.get(mk)) if store.exists(mk) else {"days": {}}
    cur = conn.cursor()
    cur.execute("set time zone 'UTC'")                                  # session setting: timestamps print the same way every run
    cur.execute("select game_date::text, count(*) from odds.potd_model_outputs where game_date <= %s group by 1 order by 1",
                (today - timedelta(days=2),))
    days = [(str(d), int(n)) for d, n in S._fetchall(cur)]
    out = {"days_closed": len(days), "copied": [], "already": 0, "problems": [], "versions": {}}
    cur.execute("select column_name from information_schema.columns where table_schema = 'odds' and table_name = 'potd_model_outputs' "
                "order by ordinal_position")
    actual = [r[0] for r in S._fetchall(cur)]
    if actual != COLS:                                                  # every field or nothing
        out["problems"].append(f"table columns changed ({len(actual)} vs {len(COLS)} expected): nothing copied")
        return out | {"rows_archived": sum(v["rows"] for v in man["days"].values()), "bytes_stored": sum(v["bytes"] for v in man["days"].values())}
    for d, n in days[:max_days]:
        db_digest, db_n = _db_day_digest(conn, d)
        m = man["days"].get(d, {})
        if m.get("fields_sha256") == db_digest and m.get("rows") == db_n and store.exists(m.get("key", "")):
            out["already"] += 1
            continue
        cur.execute(f"select {', '.join(f'{c}::text as {c}' for c in COLS)} from odds.potd_model_outputs t where game_date = %s order by t.id", (d,))
        rows = [dict(zip(COLS, r)) for r in S._fetchall(cur)]
        digest = fields_digest(rows, COLS)
        if len(rows) != n or (db_digest, db_n) != (digest, len(rows)):
            out["problems"].append(f"{d}: rows read differ from the database ({len(rows)} vs {db_n})")
            continue
        key = f"{prefix}/audit/potd_model_outputs/{d}.parquet"
        put = store.put(key, _to_parquet(rows), {"rows": n, "fields_sha256": digest})
        back = store.get(key)
        if sha256(back) != put["sha256"] or fields_digest(_rows(back), COLS) != digest:
            out["problems"].append(f"{d}: read-back differs")
            continue
        ins = sorted(r["inserted_at"] for r in rows)
        vers = pd.Series([r["model_version"] for r in rows]).value_counts().to_dict()
        man["days"][d] = {"key": key, "rows": n, "columns": COLS, "fields_sha256": digest, "sha256": put["sha256"], "bytes": put["bytes"],
                          "inserted_first": ins[0], "inserted_last": ins[-1], "model_versions": vers}
        out["copied"].append({"day": d, "rows": n, "bytes": put["bytes"], "sha256": put["sha256"], "fields_sha256": digest,
                              "inserted_first": ins[0], "inserted_last": ins[-1]})
    if out["copied"]:
        man["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        store.put(mk, json.dumps(man, indent=1, sort_keys=True).encode())
    out["rows_archived"] = sum(v["rows"] for v in man["days"].values())
    out["bytes_stored"] = sum(v["bytes"] for v in man["days"].values())
    return out


def verify_days(store, prefix: str, conn=None) -> dict:
    """Every archived day: object checksum vs manifest, row count and field digest of the object vs manifest, and (with a
    connection) vs the database's own digest of the same day."""
    mk = f"{prefix}/audit/potd_model_outputs/manifest.json"
    man = json.loads(store.get(mk)) if store.exists(mk) else {"days": {}}
    problems, rows = [], 0
    if conn is not None:
        conn.cursor().execute("set time zone 'UTC'")
    for d, m in sorted(man["days"].items()):
        b = store.get(m["key"])
        if sha256(b) != m["sha256"]:
            problems.append(f"{d}: object checksum differs from the manifest")
            continue
        got = _rows(b)
        if len(got) != m["rows"] or fields_digest(got, m.get("columns", COLS)) != m.get("fields_sha256"):
            problems.append(f"{d}: object fields differ from the manifest")
            continue
        if conn is not None and _db_day_digest(conn, d) != (m["fields_sha256"], m["rows"]):
            problems.append(f"{d}: archived day differs from the database")
            continue
        rows += m["rows"]
    return {"days": len(man["days"]), "rows": rows, "ok": not problems, "problems": problems[:20]}
