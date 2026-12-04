"""Step D verification (TEST; Moose 2026-12-04). READ-ONLY: reads Supabase and the R2 archive, writes nothing anywhere.

For each league, the refresh's snapshot load with archive reads ON (closed segments from R2 + newer rows from
Supabase) is compared with the same load from Supabase alone:
  - combined rows: same count, seq 1..N with no gap or duplicate, identical frames (every derived field), and the
    recomputed chain ends exactly at the database's stored head;
  - every field and timestamp of every archived segment re-checked against Supabase (database-side digests);
  - Supabase bytes read with and without the archive (egress).
Fallbacks (NBA): R2 unreachable, a missing segment, a corrupted segment and a manifest with a gap must each give the
full Supabase read and the identical result.

    python -m modelroom.archive.read_test > read_test.json
"""
from __future__ import annotations

import json
import os
import sys

import pandas as pd

from modelroom.sources import odds_store as S

from . import odds
from . import store as ST


class _Faulty:
    """Wraps a store; makes one key fail (missing), return altered bytes (corrupt), or hides one manifest segment (gap)."""
    kind = "faulty"

    def __init__(self, inner, mode: str, key: str | None = None):
        self.inner, self.mode, self.key = inner, mode, key

    def exists(self, k):
        return False if (self.mode == "missing" and k == self.key) else self.inner.exists(k)

    def get(self, k):
        if self.mode == "missing" and k == self.key:
            raise ST.ArchiveError(f"missing object {k}")
        b = self.inner.get(k)
        if self.mode == "corrupt" and k == self.key:
            return b[:-1] + bytes([b[-1] ^ 1])
        if self.mode == "gap" and k.endswith("manifest.json"):
            m = json.loads(b)
            if len(m["segments"]) > 2:
                m["segments"].pop(1)
            return json.dumps(m).encode()
        return b

    def list(self, p):
        return self.inner.list(p)


def _load(conn, league: str, store, archive: bool) -> tuple[pd.DataFrame, dict]:
    old = ST.from_env
    ST.from_env = (lambda local_root=None: (_ for _ in ()).throw(ST.ArchiveError("R2 unreachable (simulated)"))) if store == "down" \
        else (lambda local_root=None: store)
    os.environ["MODELROOM_ARCHIVE_READ"] = "on" if archive else "off"
    try:
        S._READ.update(bytes=0, rows=0, queries=0)
        df = S.load_with_hashes(conn, league, use_archive=archive)
        return df, S.bytes_read()
    finally:
        ST.from_env = old
        os.environ["MODELROOM_ARCHIVE_READ"] = "off"


def run(store, conn, leagues=("nba", "nfl"), fallback_league: str = "nba") -> dict:
    out = {"leagues": {}, "fallbacks": {}, "ok": True}
    for lg in leagues:
        man = odds.read_manifest(store, "v1", "snapshots", lg)
        archived = sum(s["rows"] for s in man["segments"])
        full, b_full = _load(conn, lg, store, archive=False)
        mixed, b_mixed = _load(conn, lg, store, archive=True)
        head = S._head(conn.cursor(), "snapshots", lg)
        seqs = list(mixed["snapshot_seq"])
        r = {"archived_rows_in_r2": archived, "rows_supabase_only_load": len(full), "rows_combined_load": len(mixed),
             "seq_continuous_no_duplicates": seqs == list(range(1, len(seqs) + 1)),
             "identical_to_supabase_only_load": full.equals(mixed),
             "chain_ends_at_stored_head": bool(len(mixed)) and (int(mixed["snapshot_seq"].iloc[-1]), str(mixed["snapshot_hash"].iloc[-1])) == head,
             "supabase_bytes_without_archive": b_full["bytes"], "supabase_bytes_with_archive": b_mixed["bytes"],
             "supabase_rows_with_archive": b_mixed["rows"], "archive_used": b_mixed["rows"] == len(mixed) - archived and archived > 0}
        v = odds.verify_archive(store, "v1", "snapshots", lg, conn)          # every field + timestamp vs Supabase
        r["every_field_vs_supabase"] = {"segments": v["segments"], "fields_checked_segments": v["fields_checked_segments"], "ok": v["ok"], "problems": v["problems"]}
        r["ok"] = all(r[k] for k in ("seq_continuous_no_duplicates", "identical_to_supabase_only_load", "chain_ends_at_stored_head", "archive_used")) and v["ok"]
        out["leagues"][lg] = r
        out["ok"] &= r["ok"]
        if lg == fallback_league:
            segs = man["segments"]
            cases = {"r2_unreachable": "down", "missing_segment": _Faulty(store, "missing", segs[1]["key"] if len(segs) > 1 else segs[0]["key"]),
                     "corrupted_segment": _Faulty(store, "corrupt", segs[0]["key"]), "manifest_gap": _Faulty(store, "gap")}
            for name, st in cases.items():
                df, b = _load(conn, lg, st, archive=True)
                f = {"fell_back_to_full_supabase_read": b["rows"] == len(full), "identical_result": full.equals(df), "supabase_bytes": b["bytes"]}
                f["ok"] = f["fell_back_to_full_supabase_read"] and f["identical_result"]
                out["fallbacks"][name] = f
                out["ok"] &= f["ok"]
    return out


def main() -> int:
    if os.environ.get("MODELROOM_ARCHIVE_READ") == "on":
        print("refusing: run with MODELROOM_ARCHIVE_READ unset; this test switches it per load itself", file=sys.stderr)
        return 2
    store = ST.reader_from_env()                                     # the READ-ONLY token
    conn = S.connect()
    try:
        res = run(store, conn)
    finally:
        conn.close()
    print(json.dumps(res, indent=1))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
