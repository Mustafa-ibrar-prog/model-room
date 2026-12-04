"""Read-only R2 ledger verification (archive/readonly_verify.py), against moto's S3 mock (TEST; Moose 2026-12-04).

The unexpected-object check covers only the ledger folder ({prefix}/ledgers/). Other folders under the same prefix
(Model Picks runs, shadow tests, market snapshots) are ignored, while a stray object inside the ledger folder and any
damaged ledger still fail the verification."""
import io
import json
import sys
from contextlib import redirect_stdout
from datetime import datetime, timezone

import pytest

from modelroom.archive import ledgers
from modelroom.archive import readonly_verify as RV
from modelroom.archive.store import R2Store
from modelroom.common import ledger as L

moto = pytest.importorskip("moto")
pytest.importorskip("zstandard")
import boto3  # noqa: E402

BUCKET = "mr-verify-test"


def _ledger(base, name, n=4):
    f = base / name
    L.append(f, [{"game_id": f"g{i}", "model_version": "0.2.0", "inputs_hash": "x", "params_hash": "y",
                  "generated_at": "2026-11-10T00:00:00+00:00", "game_start": "2026-11-11T00:00:00+00:00", "p": i} for i in range(n)])
    return f


@pytest.fixture
def bucket(tmp_path, monkeypatch):
    """Two closed ledgers archived into a mocked bucket exactly as the archive job does; returns (s3, ledger folder)."""
    with moto.mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        st = R2Store.__new__(R2Store)
        st.bucket, st.s3 = BUCKET, s3
        base = tmp_path / "led"; base.mkdir()
        _ledger(base, "nba_props_week_2026-W46.jsonl")
        _ledger(base, "nfl_props_week_2026-W46.jsonl", n=6)
        r = ledgers.archive_ledgers(st, "v1", base, now=datetime(2026, 11, 24, tzinfo=timezone.utc))
        assert len(r["copied"]) == 2 and not r["problems"]
        for k, v in {"R2_ACCOUNT_ID": "acct", "R2_BUCKET": BUCKET, "R2_READ_ACCESS_KEY_ID": "k", "R2_READ_SECRET_ACCESS_KEY": "s"}.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(boto3, "client", lambda *a, **kw: s3)       # the verifier's R2 client -> the mock bucket
        yield s3, base


def _run(base):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = RV.main(["--ledgers", str(base), "--prefix", "v1"])
    return code, json.loads(buf.getvalue())


def test_clean_ledger_folder_verifies(bucket):
    s3, base = bucket
    code, out = _run(base)
    assert code == 0 and out["ok"] and out["files"] == 2
    assert out["objects_listed"] == out["objects_expected"] == 3          # 2 ledgers + manifest
    assert out["unexpected_objects"] == [] and out["problems"] == []
    assert all(r["ok"] and all(r["checks"].values()) for r in out["rows"])


def test_files_outside_the_ledger_folder_are_ignored(bucket):
    s3, base = bucket
    for key in ("v1/gemini/nba/slate.json", "v1/gemini/shadow/A/run.json", "v1/market-snapshots/nba/x.json",
                "v1/odds/snapshots/nba/manifest.json", "v1/ledgersX/not-the-folder.txt", "other/file.txt"):
        s3.put_object(Bucket=BUCKET, Key=key, Body=b"{}")
    code, out = _run(base)
    assert code == 0 and out["ok"]
    assert out["unexpected_objects"] == [] and out["objects_listed"] == 3


def test_unexpected_file_inside_the_ledger_folder_still_fails(bucket):
    s3, base = bucket
    s3.put_object(Bucket=BUCKET, Key="v1/ledgers/stray.jsonl.zst", Body=b"x")
    code, out = _run(base)
    assert code == 1 and not out["ok"]
    assert out["unexpected_objects"] == ["v1/ledgers/stray.jsonl.zst"]
    assert out["problems"] == []                                         # the ledgers themselves are still fine


def test_integrity_checks_unchanged_damaged_object_fails(bucket):
    s3, base = bucket
    key = "v1/ledgers/nba_props_week_2026-W46.jsonl.zst"
    body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
    s3.put_object(Bucket=BUCKET, Key=key, Body=body + b"\0", Metadata={"sha256": "0" * 64})
    code, out = _run(base)
    assert code == 1 and not out["ok"]
    row = next(r for r in out["rows"] if r["file"] == "nba_props_week_2026-W46.jsonl")
    assert row["checks"]["size_matches_manifest"] is False and row["checks"]["stored_sha256_matches_upload"] is False
    assert out["problems"] and out["problems"][0].startswith("nba_props_week_2026-W46.jsonl")


def test_integrity_checks_unchanged_git_source_mismatch_fails(bucket):
    s3, base = bucket
    f = base / "nfl_props_week_2026-W46.jsonl"
    f.write_text(f.read_text().replace('"p": 1', '"p": 9').replace('"p":1', '"p":9'))
    code, out = _run(base)
    assert code == 1
    row = next(r for r in out["rows"] if r["file"] == "nfl_props_week_2026-W46.jsonl")
    assert row["checks"]["identical_to_git_source"] is False
    assert all(v for k, v in row["checks"].items() if k != "identical_to_git_source")   # the stored copy itself is intact
