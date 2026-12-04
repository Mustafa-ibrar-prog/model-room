"""Private archive (R2 / local folder) for the odds tables, closed ledgers and Pick of the Day audit days.
Database tests need MODELROOM_TEST_PG (a disposable Postgres); the R2 test uses moto's S3 mock when installed."""
import io
import json
import os
import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from modelroom.archive import audit, ledgers, odds
from modelroom.archive.store import LocalStore, R2Store, sha256
from modelroom.common import ledger as L
from modelroom.sources import odds_store as S

PG = os.environ.get("MODELROOM_TEST_PG")
pg = pytest.mark.skipif(not PG, reason="MODELROOM_TEST_PG not set")
MIG = Path(__file__).resolve().parents[2] / "supabase/migrations"


@pytest.fixture
def db(monkeypatch, tmp_path):
    import psycopg
    name = "mr_arc_" + uuid.uuid4().hex[:8]
    admin = psycopg.connect(PG, autocommit=True)
    admin.execute(f"create database {name}")
    url = re.sub(r"dbname=\S+", f"dbname={name}", PG) if "dbname=" in PG else PG + f" dbname={name}"
    c = psycopg.connect(url, autocommit=True)
    for role in ("anon", "authenticated"):
        c.execute(f"do $$ begin create role {role} nologin; exception when duplicate_object then null; end $$")
    for m in ("20261111000100_odds_snapshots.sql", "20261111000200_odds_analysis.sql", "20261122000100_potd_model_audit.sql"):
        c.execute((MIG / m).read_text())
    c.close()
    monkeypatch.setenv("MODELROOM_LEDGER_DIR", str(tmp_path / "ledger"))
    yield url
    admin.execute(f"drop database {name} with (force)")
    admin.close()


def fill(url, n=57):
    conn = S.connect(url)
    S.insert_payloads(conn, "reports", "nba", [(f"r{i}", {"report": i, "lines": list(range(i))}) for i in range(n)], "t")
    return conn


def tamper(url, sql):
    import psycopg
    c = psycopg.connect(url, autocommit=True)
    c.execute("set session_replication_role = replica")
    c.execute(sql)
    c.close()


@pg
def test_only_closed_segments_archived_and_chain_verified(db, tmp_path):
    conn = fill(db)                                                       # 57 reports, segments of 25 -> 2 closed
    st = LocalStore(tmp_path / "bucket")
    r = odds.archive_table(conn, st, "dryrun/v1", "reports", "nba", run_id="t")
    assert not r["problems"] and r["db_chain_ok"]
    assert [(s["first"], s["last"]) for s in r["new_segments"]] == [(1, 25), (26, 50)]
    assert r["archived_rows"] == 50 and r["tail_rows_in_supabase_only"] == 7
    v = odds.verify_archive(st, "dryrun/v1", "reports", "nba", conn)
    assert v["ok"] and v["rows"] == 50 and v["head"] == S._fetchone(conn.cursor().execute("select row_hash from odds.reports where seq = 50"))[0]
    # the archive matches the database row for row
    back = odds.load_archived(st, "dryrun/v1", "reports", "nba")
    db_rows = conn.cursor().execute("select seq, payload, row_hash from odds.reports where seq <= 50 order by seq").fetchall()
    assert list(back[["seq", "payload", "row_hash"]].itertuples(index=False, name=None)) == [tuple(x) for x in db_rows]
    # a second run downloads nothing it already has
    S._READ.update(bytes=0, rows=0, queries=0)
    r2 = odds.archive_table(conn, st, "dryrun/v1", "reports", "nba")
    assert r2["skipped_existing"] == 2 and not r2["new_segments"] and S.bytes_read()["bytes"] < 500


@pg
def test_partial_read_touches_only_needed_segments(db, tmp_path):
    conn = fill(db, 80)
    st = LocalStore(tmp_path / "b")
    odds.archive_table(conn, st, "v1", "reports", "nba", rows_per_segment=10)
    got = odds.load_archived(st, "v1", "reports", "nba", 31, 35)
    assert list(got["seq"]) == [31, 32, 33, 34, 35]


@pg
def test_corrupt_or_missing_archive_objects_are_caught(db, tmp_path):
    conn = fill(db)
    st = LocalStore(tmp_path / "b")
    odds.archive_table(conn, st, "v1", "reports", "nba")
    f = tmp_path / "b" / "v1/odds/reports/nba/seg-00000026-00000050.parquet"
    f.write_bytes(f.read_bytes()[:-10] + b"0123456789")                 # corrupted object
    v = odds.verify_archive(st, "v1", "reports", "nba", conn)
    assert not v["ok"] and "checksum" in v["problems"][0]
    f.unlink()                                                            # missing object
    with pytest.raises(Exception):
        odds.verify_archive(st, "v1", "reports", "nba", conn)


@pg
def test_database_tampering_stops_archiving_and_is_reported(db, tmp_path):
    conn = fill(db)
    tamper(db, "update odds.reports set payload = payload || ' ' where seq = 7")
    r = odds.archive_table(conn, LocalStore(tmp_path / "b"), "v1", "reports", "nba")
    assert not r["db_chain_ok"] and r["problems"] and not r["new_segments"]


@pg
def test_rewritten_history_after_archiving_is_caught_against_the_database(db, tmp_path):
    conn = fill(db)
    st = LocalStore(tmp_path / "b")
    odds.archive_table(conn, st, "v1", "reports", "nba")
    tamper(db, "update odds.reports set row_hash = repeat('a', 64) where seq = 25")
    v = odds.verify_archive(st, "v1", "reports", "nba", conn)
    assert not v["ok"] and any("database row 25" in p for p in v["problems"])


def test_verify_block_catches_gaps_reordering_and_edits():
    rows, prev = [], S.GENESIS
    for i in range(1, 6):
        p = json.dumps({"i": i}); h = S.chain(prev, p)
        rows.append({"seq": i, "payload": p, "prev_hash": prev, "row_hash": h}); prev = h
    assert odds.verify_block(rows, 1, S.GENESIS) == []
    assert odds.verify_block(rows[:2] + rows[3:], 1, S.GENESIS)                          # missing row
    assert odds.verify_block([rows[1], rows[0]] + rows[2:], 1, S.GENESIS)                 # reordered
    bad = [dict(r) for r in rows]; bad[2]["payload"] = bad[2]["payload"].replace("3", "4")
    assert odds.verify_block(bad, 1, S.GENESIS)                                          # edited
    assert odds.verify_block(rows[2:], 3, "f" * 64)                                       # doesn't continue the previous segment


def _ledger(tmp_path, name, n=4):
    base = tmp_path / "led"; base.mkdir(exist_ok=True)
    f = base / name
    L.append(f, [{"game_id": f"g{i}", "model_version": "0.2.0", "inputs_hash": "x", "params_hash": "y",
                  "generated_at": "2026-11-10T00:00:00+00:00", "game_start": "2026-11-11T00:00:00+00:00", "p": i} for i in range(n)])
    return base, f


def test_closed_ledgers_copied_byte_for_byte_open_week_left(tmp_path):
    base, f = _ledger(tmp_path, "nba_props_shadow_0.2.3c_2026-W47.jsonl")
    _ledger(tmp_path, "nba_props_week_2026-W48.jsonl")
    st = LocalStore(tmp_path / "b")
    r = ledgers.archive_ledgers(st, "v1", base, now=datetime(2026, 11, 24, tzinfo=timezone.utc))
    assert [c["file"] for c in r["copied"]] == ["nba_props_shadow_0.2.3c_2026-W47.jsonl"]
    assert r["skipped_open"] == ["nba_props_week_2026-W48.jsonl"]
    import zstandard
    assert zstandard.ZstdDecompressor().decompress(st.get("v1/ledgers/nba_props_shadow_0.2.3c_2026-W47.jsonl.zst")) == f.read_bytes()
    assert ledgers.verify_ledgers(st, "v1")["ok"]
    # a closed ledger that later changes is never silently replaced
    t = f.read_text(); f.write_text(t.replace('"p": 1', '"p": 9').replace('"p":1', '"p":9'))
    assert f.read_text() != t
    r2 = ledgers.archive_ledgers(st, "v1", base, now=datetime(2026, 11, 24, tzinfo=timezone.utc))
    assert r2["problems"] and "changed since it was archived" in r2["problems"][0]


def test_broken_ledger_is_not_archived(tmp_path):
    base, f = _ledger(tmp_path, "nba_props_week_2026-W40.jsonl")
    lines = f.read_text().splitlines(); f.write_text("\n".join(lines[:1] + lines[2:]) + "\n")   # a line removed
    r = ledgers.archive_ledgers(LocalStore(tmp_path / "b"), "v1", base, now=datetime(2026, 11, 24, tzinfo=timezone.utc))
    assert r["problems"] and not r["copied"]


@pg
def test_audit_days_copied_with_counts_and_versions(db, tmp_path):
    import psycopg
    c = psycopg.connect(db, autocommit=True)
    for d, n in (("2026-11-20", 3), ("2026-11-21", 2), ("2026-11-23", 4)):
        for i in range(n):
            c.execute("insert into odds.potd_model_outputs (game_date, game_id, player_id, player, stat, model_version, board_generated_at, projection, reference, explanation) "
                      "values (%s, 'g', %s, 'P', 'points', '0.2.0', now() + make_interval(secs => %s), 20, 'season average', 'x')", (d, f"p{i}", i))
    c.close()
    conn = S.connect(db)
    st = LocalStore(tmp_path / "b")
    r = audit.archive_days(conn, st, "v1", today=date(2026, 11, 23))
    assert [x["day"] for x in r["copied"]] == ["2026-11-20", "2026-11-21"] and r["rows_archived"] == 5 and not r["problems"]
    assert audit.archive_days(conn, st, "v1", today=date(2026, 11, 23))["already"] == 2


def test_r2_store_round_trip_with_checksum_metadata():
    moto = pytest.importorskip("moto")
    import boto3
    with moto.mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="mr-test")
        st = R2Store.__new__(R2Store)
        st.bucket, st.s3 = "mr-test", boto3.client("s3", region_name="us-east-1")
        put = st.put("v1/x.bin", b"hello", {"rows": 1})
        assert put["sha256"] == sha256(b"hello") and st.get("v1/x.bin") == b"hello" and st.exists("v1/x.bin") and not st.exists("v1/nope")
        assert st.s3.head_object(Bucket="mr-test", Key="v1/x.bin")["Metadata"]["sha256"] == sha256(b"hello")


@pg
def test_refresh_load_uses_archive_plus_tail_and_falls_back_on_mismatch(db, tmp_path, monkeypatch):
    from modelroom.sources import odds as O
    conn = S.connect(db)
    for h in range(10, 22):                                               # 12 collections x 3 lines = 36 snapshot rows
        ev = [{"home_team": "H", "away_team": "A", "commence_time": "2026-11-30T00:30:00Z", "bookmakers": [{"key": "bk", "last_update": f"2026-11-11T{h}:00:00Z", "markets": [
            {"key": "spreads", "outcomes": [{"name": "H", "price": -110, "point": -1.5 - h}, {"name": "A", "price": -110, "point": 1.5 + h}]},
            {"key": "totals", "outcomes": [{"name": "Over", "price": -110, "point": 200 + h}, {"name": "Under", "price": -110, "point": 200 + h}]},
            {"key": "h2h", "outcomes": [{"name": "H", "price": -150, "point": None}, {"name": "A", "price": 130, "point": None}]}]}]}]
        df = O.parse_odds_api(ev, "nba", collected_at=f"2026-11-11T{h}:00:05+00:00").assign(game_id="g1", raw_sha256="a" * 64)
        S.insert(conn, "nba", df, "t")
    full = S.load_with_hashes(conn, "nba", use_archive=False)
    st = LocalStore(tmp_path / "bucket")
    odds.archive_table(conn, st, "v1", "snapshots", "nba", rows_per_segment=10)          # 30 archived, 6 left in Supabase
    import modelroom.archive.store as ST
    monkeypatch.setattr(ST, "from_env", lambda local_root=None: st)
    monkeypatch.setenv("MODELROOM_ARCHIVE_READ", "on")
    for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"):
        monkeypatch.setenv(k, "test")                                     # "configured" (the store itself is the local stand-in)
    S._READ.update(bytes=0, rows=0, queries=0)
    mixed = S.load_with_hashes(conn, "nba")
    assert S.bytes_read()["rows"] == 6                                    # only the tail came from Supabase
    pd.testing.assert_frame_equal(mixed, full)
    monkeypatch.setenv("MODELROOM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODELROOM_ODDS_DB_URL", db)
    assert S.cmd("load", "nba")["verify"]["ok"]
    # a corrupted archive object is refused (checksum) and the full Supabase read is used instead
    f = tmp_path / "bucket" / "v1/odds/snapshots/nba/seg-00000011-00000020.parquet"
    f.write_bytes(b"x" + f.read_bytes()[1:])
    S._READ.update(bytes=0, rows=0, queries=0)
    assert len(S.load_with_hashes(conn, "nba")) == 36 and S.bytes_read()["rows"] == 36


def test_check_probe_writes_reads_and_removes_one_object(tmp_path):
    from modelroom.archive import run as AR
    st = LocalStore(tmp_path / "b")
    r = AR.check(st)
    assert r["ok"] and r["write"] and r["read_back"] and r["deleted"] and r["private"] is None   # local: no privacy probe
    assert not any((tmp_path / "b").rglob("*.txt"))


@pg
def test_interrupted_archive_recovers_without_duplicates(db, tmp_path, monkeypatch):
    conn = fill(db)
    st = LocalStore(tmp_path / "b")
    real_put = st.put
    def put_no_manifest(key, body, meta=None):
        if key.endswith("manifest.json"):
            raise RuntimeError("runner lost before the manifest was written")
        return real_put(key, body, meta)
    monkeypatch.setattr(st, "put", put_no_manifest)
    with pytest.raises(RuntimeError):
        odds.archive_table(conn, st, "v1", "reports", "nba")
    monkeypatch.setattr(st, "put", real_put)
    r = odds.archive_table(conn, st, "v1", "reports", "nba")             # segments re-written (same keys), manifest saved
    assert not r["problems"] and len(r["new_segments"]) == 2
    assert odds.verify_archive(st, "v1", "reports", "nba", conn)["ok"]
    assert len(list((tmp_path / "b").rglob("*.parquet"))) == 2


@pg
def test_index_rows_recorded_once_in_run_mode(db, tmp_path):
    import psycopg
    from modelroom.archive import run as AR
    c = psycopg.connect(db, autocommit=True)
    c.execute((MIG / "20261124000100_archive_index.sql").read_text())
    c.close()
    conn = fill(db)
    r = odds.archive_table(conn, LocalStore(tmp_path / "b"), "v1", "reports", "nba")
    assert AR.record_index(conn, r["index_rows"], "run-1") == {"inserted": 2}
    assert AR.record_index(conn, r["index_rows"], "run-2") == {"inserted": 0}            # same objects: nothing duplicated
    rows = conn.cursor().execute("select object_key, rows, sha256 from archive.objects order by seq_first").fetchall()
    assert [x[1] for x in rows] == [25, 25] and all(len(x[2]) == 64 for x in rows)
    with pytest.raises(Exception):
        conn.cursor().execute("delete from archive.objects")                                # append-only


@pg
def test_index_skipped_cleanly_when_table_missing(db):
    from modelroom.archive import run as AR
    conn = S.connect(db)
    assert AR.record_index(conn, [{"dataset": "x"}], None)["inserted"] == 0


@pg
def test_load_command_stdout_is_pure_json_whatever_the_archive_state(db, tmp_path, monkeypatch, capsys):
    """Regression (2026-11-24 07:28 UTC refresh): with archive reads on but R2 not configured, a note went to stdout and
    broke the workflow's JSON parsing. The CLI's stdout must be exactly one JSON document in every archive state."""
    from modelroom import cli
    fill(db).close()
    monkeypatch.setenv("MODELROOM_ODDS_DB_URL", db)
    monkeypatch.setenv("MODELROOM_DATA_DIR", str(tmp_path / "data"))
    for env in ({"MODELROOM_ARCHIVE_READ": "on"}, {"MODELROOM_ARCHIVE_READ": "on", "R2_ACCOUNT_ID": "x", "R2_ACCESS_KEY_ID": "y",
                                                  "R2_SECRET_ACCESS_KEY": "z", "R2_BUCKET": "b"}, {"MODELROOM_ARCHIVE_READ": "off"}):
        for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        import modelroom.archive.store as ST
        monkeypatch.setattr(ST, "from_env", lambda local_root=None: (_ for _ in ()).throw(RuntimeError("unreachable")))
        assert cli.main(["odds-store", "load", "--league", "nba"]) == 0
        out = capsys.readouterr().out
        assert json.loads(out)["action"] == "load"


# ------------------------------------------------------------------ every field, verified against the database (2026-12-04)
def _snapshots(conn, hours=range(10, 22)):
    from modelroom.sources import odds as O
    for h in hours:
        ev = [{"home_team": "H", "away_team": "A", "commence_time": "2026-11-30T00:30:00Z", "bookmakers": [{"key": "bk", "last_update": f"2026-11-11T{h}:00:00Z", "markets": [
            {"key": "spreads", "outcomes": [{"name": "H", "price": -110, "point": -1.5 - h}, {"name": "A", "price": -110, "point": 1.5 + h}]},
            {"key": "totals", "outcomes": [{"name": "Over", "price": -110, "point": 200.25 + h}, {"name": "Under", "price": -110, "point": 200.25 + h}]},
            {"key": "h2h", "outcomes": [{"name": "H", "price": -150, "point": None}, {"name": "A", "price": 130, "point": None}]}]}]}]
        df = O.parse_odds_api(ev, "nba", collected_at=f"2026-11-11T{h}:00:05.123456+00:00").assign(game_id="g1", raw_sha256="a" * 64)
        S.insert(conn, "nba", df, "t")


@pg
def test_every_column_archived_exactly_and_matched_to_the_database(db, tmp_path):
    conn = S.connect(db)
    _snapshots(conn)                                                       # 36 rows, typed columns, NULL prices, microseconds
    st = LocalStore(tmp_path / "b")
    r = odds.archive_table(conn, st, "v1", "snapshots", "nba", rows_per_segment=10)
    assert not r["problems"] and len(r["new_segments"]) == 3
    seg = r["new_segments"][0]
    cols = odds.table_columns(conn, "snapshots")
    assert seg["columns"] == cols and {"id", "league", "raw_sha256", "line", "home_price", "commence_time", "captured_at"} <= set(cols)
    back = pd.read_parquet(io.BytesIO(st.get(seg["key"])))
    assert list(back.columns) == cols                                      # every original column kept
    conn.cursor().execute("set time zone 'UTC'")
    db_rows = conn.cursor().execute(f"select {', '.join(c + '::text' for c in cols)} from odds.snapshots t where t.seq <= 10 order by t.seq").fetchall()
    for got, want in zip(back.to_dict("records"), db_rows):
        assert [None if odds._is_null(got[c]) else str(got[c]) for c in cols] == list(want)   # identical, field by field
    v = odds.verify_archive(st, "v1", "snapshots", "nba", conn)
    assert v["ok"] and v["fields_checked_segments"] == 3 and v["rows"] == 30


@pg
def test_repeat_run_adds_nothing_and_a_changed_original_field_is_caught(db, tmp_path):
    conn = S.connect(db)
    _snapshots(conn)
    st = LocalStore(tmp_path / "b")
    odds.archive_table(conn, st, "v1", "snapshots", "nba", rows_per_segment=10)
    objects = st.list("v1/")
    r2 = odds.archive_table(conn, st, "v1", "snapshots", "nba", rows_per_segment=10)
    assert r2["skipped_existing"] == 3 and not r2["new_segments"] and st.list("v1/") == objects   # no duplicates
    m = json.loads(st.get("v1/odds/snapshots/nba/manifest.json"))
    assert len(m["segments"]) == 3 and len({s["key"] for s in m["segments"]}) == 3
    tamper(db, "update odds.snapshots set batch = 'changed' where seq = 4")   # a field the hash chain does not cover
    v = odds.verify_archive(st, "v1", "snapshots", "nba", conn)
    assert not v["ok"] and any("differ from the database originals" in p for p in v["problems"])


@pg
def test_audit_days_keep_every_column_verify_and_do_not_duplicate(db, tmp_path):
    import psycopg
    c = psycopg.connect(db, autocommit=True)
    for d, n in (("2026-11-20", 12), ("2026-11-21", 2), ("2026-11-23", 4)):
        for i in range(n):
            c.execute("insert into odds.potd_model_outputs (game_date, game_id, game_start, player_id, player, stat, model_version, board_generated_at, "
                      "projection, reference, reference_value, model_side, model_prob, explanation, contributions) "
                      "values (%s, 'g', '2026-11-20T03:00:00.5Z', %s, 'P', 'points', '0.2.0', now() + make_interval(secs => %s), 20.125, 'season average', "
                      "19.5, 'over', 0.5734, 'x', '{\"a\": 1}')", (d, f"p{i}", i))
    c.close()
    conn = S.connect(db)
    st = LocalStore(tmp_path / "b")
    r = audit.archive_days(conn, st, "v1", today=date(2026, 11, 23))
    assert [x["day"] for x in r["copied"]] == ["2026-11-20", "2026-11-21"] and r["rows_archived"] == 14 and not r["problems"]
    back = pd.read_parquet(io.BytesIO(st.get("v1/audit/potd_model_outputs/2026-11-20.parquet")))
    assert list(back.columns) == audit.COLS and list(back["id"]) == [str(i) for i in range(1, 13)]   # id order, not text order
    v = audit.verify_days(st, "v1", conn)
    assert v["ok"] and v["days"] == 2 and v["rows"] == 14
    objects = st.list("v1/")
    r2 = audit.archive_days(conn, st, "v1", today=date(2026, 11, 23))
    assert r2["already"] == 2 and not r2["copied"] and st.list("v1/") == objects
    tamper(db, "update odds.potd_model_outputs set explanation = 'changed' where game_date = '2026-11-21'")
    v2 = audit.verify_days(st, "v1", conn)
    assert not v2["ok"] and "2026-11-21: archived day differs from the database" in v2["problems"]


@pg
def test_run_without_index_or_ledgers_writes_nothing_to_supabase(db, tmp_path, monkeypatch):
    import psycopg
    from modelroom.archive import run as AR
    c = psycopg.connect(db, autocommit=True)
    c.execute((MIG / "20261124000100_archive_index.sql").read_text())
    c.close()
    conn = fill(db)
    _snapshots(conn)
    monkeypatch.setenv("MODELROOM_ODDS_DB_URL", db)
    monkeypatch.setenv("MODELROOM_ARCHIVE_LOCAL", str(tmp_path / "b"))
    out = AR.main("run", str(tmp_path / "b"), None, True, write_index=False)
    assert out["ok"] and out["ledgers"] is None and out["ledgers_verify"] is None          # ledger archive untouched
    assert out["index"]["inserted"] == 0 and "nothing written to Supabase" in out["index"]["note"]
    assert any(r["new_segments"] for r in out["odds"]) and out["audit_verify"]["ok"]
    assert all("fields_sha256" in s for r in out["odds"] for s in r["new_segments_detail"])
    assert psycopg.connect(db).execute("select count(*) from archive.objects").fetchone()[0] == 0


@pg
def test_step_d_read_test_combines_archive_and_tail_and_every_fallback_works(db, tmp_path, monkeypatch):
    from modelroom.archive import read_test as RT
    conn = S.connect(db)
    _snapshots(conn)                                                       # 36 rows
    st = LocalStore(tmp_path / "b")
    odds.archive_table(conn, st, "v1", "snapshots", "nba", rows_per_segment=10)          # 30 archived, 6 left
    for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"):
        monkeypatch.setenv(k, "test")
    res = RT.run(st, conn, leagues=("nba",))
    n = res["leagues"]["nba"]
    assert res["ok"] and n["archive_used"] and n["rows_combined_load"] == 36 and n["supabase_rows_with_archive"] == 6
    assert n["supabase_bytes_with_archive"] < n["supabase_bytes_without_archive"]
    assert set(res["fallbacks"]) == {"r2_unreachable", "missing_segment", "corrupted_segment", "manifest_gap"}
    assert all(f["ok"] for f in res["fallbacks"].values())
    assert os.environ.get("MODELROOM_ARCHIVE_READ") == "off"


@pg
def test_restore_into_scratch_proves_identical_rows_and_leaves_nothing_behind(db, tmp_path):
    from modelroom.archive import restore as R
    conn = S.connect(db)
    _snapshots(conn)                                                       # 36 snapshot rows
    fill(db)                                                               # 57 reports
    import psycopg
    c = psycopg.connect(db, autocommit=True)
    for d, n in (("2026-11-20", 5), ("2026-11-21", 3)):
        for i in range(n):
            c.execute("insert into odds.potd_model_outputs (game_date, game_id, game_start, player_id, player, stat, model_version, board_generated_at, "
                      "projection, reference, reference_value, model_side, model_prob, explanation, contributions) values (%s, 'g', '2026-11-20T03:00:00.5Z', "
                      "%s, 'P', 'points', '0.2.0', now(), 20.125, 'season average', 19.5, 'over', 0.5734, 'x', '{\"a\": [1, 2.5]}')", (d, f"p{i}"))
    c.close()
    st = LocalStore(tmp_path / "b")
    odds.archive_table(conn, st, "v1", "snapshots", "nba", rows_per_segment=10)
    odds.archive_table(conn, st, "v1", "reports", "nba")
    audit.archive_days(conn, st, "v1", today=date(2026, 11, 23))
    count = lambda t: psycopg.connect(db).execute(f"select count(*) from odds.{t}").fetchone()[0]     # noqa: E731
    before = {t: count(t) for t in ("snapshots", "reports", "potd_model_outputs")}
    res = R.run(conn, st, plan=(("snapshots", "nba"), ("reports", "nba")))
    assert res["ok"], json.dumps(res, indent=1, default=str)
    snap, rep, aud = res["tests"]
    assert snap["rows"] == 30 and len(snap["blocks"]) == 3 and rep["rows"] == 50 and aud["rows"] == 8 and res["blocks"] == 3 + 2 + 2
    for b in snap["blocks"] + rep["blocks"]:
        c = b["checks"]
        assert c["chain_hashes_valid"] and c["links_to_previous_block"] and c["seq_contiguous"] and c["no_duplicates_on_second_pass"]
        assert c["every_field_matches_manifest"] and c["every_field_matches_live_table"] and c["scratch_rolled_back_and_gone"] and c["live_unchanged"]
    assert all(b["checks"]["ids_distinct"] and b["checks"]["every_field_matches_live_table"] for b in aud["blocks"])
    assert {t: count(t) for t in before} == before                         # live tables untouched


@pg
def test_restore_catches_an_archived_value_that_differs(db, tmp_path):
    from modelroom.archive import restore as R
    conn = S.connect(db)
    _snapshots(conn)
    st = LocalStore(tmp_path / "b")
    odds.archive_table(conn, st, "v1", "snapshots", "nba", rows_per_segment=10)
    mk = "v1/odds/snapshots/nba/manifest.json"
    m = json.loads(st.get(mk)); seg = m["segments"][1]
    df = pd.read_parquet(io.BytesIO(st.get(seg["key"])))
    df.loc[3, "captured_at"] = "2026-11-11 10:00:01+00"                     # one timestamp altered, checksum re-signed
    buf = io.BytesIO(); df.to_parquet(buf, index=False, compression="zstd")
    st.put(seg["key"], buf.getvalue()); seg["sha256"] = sha256(buf.getvalue()); st.put(mk, json.dumps(m).encode())
    t = R.test_odds(conn, st, "snapshots", "nba")
    bad = t["blocks"][1]["checks"]
    assert not t["ok"] and not bad["every_field_matches_manifest"] and not bad["every_field_matches_live_table"]
    assert t["blocks"][0]["ok"] and t["blocks"][2]["ok"]                   # only the altered block fails
    assert all(b["checks"]["scratch_rolled_back_and_gone"] and b["checks"]["live_unchanged"] for b in t["blocks"])


@pg
def test_restore_stops_before_a_block_when_the_database_is_over_the_safety_limit(db, tmp_path):
    from modelroom.archive import restore as R
    conn = S.connect(db)
    _snapshots(conn)
    st = LocalStore(tmp_path / "b")
    odds.archive_table(conn, st, "v1", "snapshots", "nba", rows_per_segment=10)
    t = R.test_odds(conn, st, "snapshots", "nba", guard_bytes=1)
    assert not t["ok"] and all("safety limit" in b["problems"][0] for b in t["blocks"])
