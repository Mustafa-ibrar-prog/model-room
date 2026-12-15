"""scripts/preview-publish.sh: checks before pushing, retries, merge-don't-overwrite, nothing dropped silently.

Runs against throwaway local repositories (a bare "origin" and a clone on branch `preview`); no network."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "preview-publish.sh"
pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def sh(cwd, *args, check=True, env=None):
    return subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, check=check, env=env)


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin.git"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "preview", str(origin))
    work = tmp_path / "work"
    sh(tmp_path, "git", "clone", "-q", str(origin), str(work))
    for k, v in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        sh(work, "git", "config", k, v)
    sh(work, "git", "checkout", "-q", "-b", "preview")
    (work / "modeling/preview-ledger").mkdir(parents=True)
    (work / "modeling/data/published").mkdir(parents=True)
    (work / "modeling/preview-ledger/refresh_log.jsonl").write_text('{"slot": "morning:2026-12-10", "status": "success"}\n')
    (work / "modeling/data/published/refresh_status.json").write_text("{}\n")
    sh(work, "git", "add", "-A")
    sh(work, "git", "commit", "-q", "-m", "base")
    sh(work, "git", "push", "-q", "origin", "preview")
    return tmp_path, origin, work


def publish(work, tmp, label="projections", **env):
    e = {**os.environ, "RUNNER_TEMP": str(tmp), "PUBLISH_DELAY": "0", "GITHUB_STEP_SUMMARY": str(tmp / "summary.md"), **env}
    e.pop("GITHUB_OUTPUT", None)
    r = sh(work, "bash", str(SCRIPT), "Preview data refresh test", label, check=False, env=e)
    lines = (tmp / "publish.jsonl").read_text().splitlines() if (tmp / "publish.jsonl").exists() else []
    return r, json.loads(lines[-1]) if lines else None


def remote_head(origin):
    return sh(origin, "git", "rev-parse", "preview").stdout.strip()


def test_publishes_staged_changes(repo):
    tmp, origin, work = repo
    (work / "modeling/preview-ledger/refresh_log.jsonl").write_text(
        (work / "modeling/preview-ledger/refresh_log.jsonl").read_text() + '{"slot": "midday:2026-12-10", "status": "success"}\n')
    sh(work, "git", "add", "-A")
    r, log = publish(work, tmp)
    assert r.returncode == 0 and log["outcome"] == "published" and log["attempts"] == 1 and log["files_changed"] == 1
    assert remote_head(origin) == sh(work, "git", "rev-parse", "HEAD").stdout.strip()
    assert "published after 1 attempt" in (tmp / "summary.md").read_text()


def test_nothing_to_publish_is_not_an_error(repo):
    tmp, origin, work = repo
    before = remote_head(origin)
    r, log = publish(work, tmp)
    assert r.returncode == 0 and log["outcome"] == "nothing" and remote_head(origin) == before


def test_oversize_file_is_refused_before_pushing_and_kept(repo):
    tmp, origin, work = repo
    before = remote_head(origin)
    (work / "modeling/preview-ledger/big.jsonl").write_bytes(b"x" * (2 * 1048576))
    log_path = work / "modeling/preview-ledger/refresh_log.jsonl"
    log_path.write_text(log_path.read_text() + '{"slot": "afternoon:2026-12-10", "status": "success"}\n')
    sh(work, "git", "add", "-A")
    r, log = publish(work, tmp, PUBLISH_MAX_MB="2", PUBLISH_WARN_MB="1")
    assert r.returncode == 1 and log["outcome"] == "refused-size" and "big.jsonl" in log["detail"]
    assert remote_head(origin) == before                                     # nothing pushed
    assert (tmp / "unpublished-projections.bundle").stat().st_size > 0        # but nothing silently dropped
    sh(work, "git", "bundle", "verify", str(tmp / "unpublished-projections.bundle"))
    # The scheduler must see the slot as still due: the local refresh log is back to the branch's.
    assert "afternoon" not in log_path.read_text()


def test_workflow_file_changes_are_refused_with_a_clear_reason(repo):
    tmp, origin, work = repo
    before = remote_head(origin)
    (work / ".github/workflows").mkdir(parents=True)
    (work / ".github/workflows/x.yml").write_text("name: x\n")
    sh(work, "git", "add", "-A")
    r, log = publish(work, tmp)
    assert r.returncode == 1 and log["outcome"] == "refused-workflows" and ".github/workflows/x.yml" in log["detail"]
    assert "workflows" in r.stdout and remote_head(origin) == before


def test_moved_branch_is_merged_not_overwritten(repo):
    tmp, origin, work = repo
    other = tmp / "other"
    sh(tmp, "git", "clone", "-q", "-b", "preview", str(origin), str(other))
    for k, v in (("user.name", "o"), ("user.email", "o@example.com"), ("commit.gpgsign", "false")):
        sh(other, "git", "config", k, v)
    (other / "modeling/data/published/nba.json").write_text("{}\n")
    sh(other, "git", "add", "-A")
    sh(other, "git", "commit", "-q", "-m", "someone else")
    sh(other, "git", "push", "-q", "origin", "preview")
    theirs = remote_head(origin)
    (work / "modeling/data/published/nfl.json").write_text("{}\n")
    sh(work, "git", "add", "-A")
    r, log = publish(work, tmp)
    assert r.returncode == 0 and log["outcome"] == "published" and log["attempts"] == 2
    head = remote_head(origin)
    assert sh(work, "git", "merge-base", "--is-ancestor", theirs, head, check=False).returncode == 0   # their commit kept
    files = sh(work, "git", "ls-tree", "-r", "--name-only", head).stdout.split()
    assert "modeling/data/published/nba.json" in files and "modeling/data/published/nfl.json" in files


def test_unreachable_remote_retries_then_keeps_the_commits(repo):
    tmp, origin, work = repo
    (work / "modeling/data/published/nfl.json").write_text("{}\n")
    sh(work, "git", "add", "-A")
    sh(work, "git", "remote", "set-url", "--push", "origin", str(tmp / "missing.git"))
    r, log = publish(work, tmp, PUBLISH_TRIES="3")
    assert r.returncode == 1 and log["outcome"] == "failed" and log["attempts"] == 3
    assert (tmp / "unpublished-projections.bundle").exists()
