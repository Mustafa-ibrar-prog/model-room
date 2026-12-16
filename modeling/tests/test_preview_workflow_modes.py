"""The Preview workflow's scheduler-* modes (2026-12-11) only change the TEST scheduler setting: no refresh job runs.

GitHub skips a job whose `if` is false, and a job that needs a skipped job is skipped too unless its own `if` uses
always()/failure()/cancelled(). These tests check exactly that structure, so a scheduler-* run can never download,
project, publish or push anything, and a normal run never touches the scheduler setting."""
import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WF = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "preview.yml"
GATE = "!startsWith(github.event.inputs.mode || '', 'scheduler-')"


def load():
    d = yaml.safe_load(WF.read_text())
    return d, d[True] if True in d else d["on"]


def needs(job):
    n = job.get("needs") or []
    return [n] if isinstance(n, str) else n


def test_scheduler_modes_are_offered_with_a_two_value_branch_choice():
    _, on = load()
    inputs = on["workflow_dispatch"]["inputs"]
    assert inputs["mode"]["options"] == ["force", "plan", "scheduler-check", "scheduler-backup", "scheduler-install",
                                         "scheduler-ref", "scheduler-uninstall",
                                         # lease heartbeat (2026-12-15, test_scheduler_lease.py)
                                         "scheduler-lease-install", "scheduler-lease", "scheduler-lease-uninstall"]
    assert inputs["mode"]["default"] == "force"
    assert inputs["scheduler_ref"]["options"] == ["main", "test/pipeline"] and inputs["scheduler_ref"]["default"] == "main"


def test_every_refresh_job_is_skipped_in_scheduler_modes():
    d, _ = load()
    jobs = d["jobs"]
    assert set(jobs) == {"scheduler-config", "plan", "deploy"}
    gated = set()
    for name, job in jobs.items():
        if name == "scheduler-config":
            continue
        cond = str(job.get("if", ""))
        assert not re.search(r"\b(always|failure|cancelled)\(\)", cond), f"{name} could run after a skipped job"
        if GATE in cond.replace("${{", "").replace("}}", "").strip():
            gated.add(name)
        else:
            assert any(n in gated or GATE in str(jobs[n].get("if", "")) for n in needs(job)), f"{name} is not gated"
            gated.add(name)
    assert gated == {"plan", "deploy"}


def test_the_scheduler_job_runs_only_in_scheduler_modes_and_never_from_main():
    d, _ = load()
    job = d["jobs"]["scheduler-config"]
    assert job["if"] == "startsWith(github.event.inputs.mode, 'scheduler-') && github.ref_name != 'main'"
    assert job["permissions"] == {"contents": "read"}                     # cannot push anything
    assert not needs(job)
    text = yaml.safe_dump(job)
    assert set(re.findall(r"secrets\.([A-Z_]+)", text)) == {"SUPABASE_DB_URL"}
    run = "\n".join(s.get("run", "") for s in job["steps"])
    for mode, cmd in (("scheduler-check", "check"), ("scheduler-install", "install"), ("scheduler-ref", 'ref "$REF"'),
                      ("scheduler-uninstall", "uninstall")):
        assert f'{mode}) bash scripts/scheduler-config.sh {cmd}' in re.sub(r"\s+", " ", run).replace(" ;;", ";;").replace(") ", ") ")
    up = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    assert up and up[0]["if"] == "always()" and up[0]["with"]["retention-days"] == 90


def test_normal_runs_never_reach_the_scheduler_job():
    # push and schedule events have no inputs: mode is empty, so startsWith(...) is false.
    d, on = load()
    assert "push" in on and "schedule" in on
    assert d["jobs"]["scheduler-config"]["if"].startswith("startsWith(github.event.inputs.mode, 'scheduler-')")


def test_backup_mode_runs_only_from_test_pipeline_and_verifies_the_saved_artifact():
    d, _ = load()
    steps = d["jobs"]["scheduler-config"]["steps"]
    run = "\n".join(s.get("run", "") for s in steps)
    assert '[ "${{ github.ref_name }}" = test/pipeline ] || { echo "::error::scheduler-backup runs only from test/pipeline"; exit 1; }' in run
    assert "bash scripts/scheduler-config.sh backup ;;" in run
    names = [s.get("name", "") for s in steps]
    up = names.index("Keep the backup of the live functions")
    dl = names.index("Download the saved backup (scheduler-backup only)")
    ver = names.index("Verify the saved backup (scheduler-backup only)")
    assert up < dl < ver                                                          # verified after it was saved
    assert steps[up]["id"] == "upload"
    assert steps[dl]["uses"].startswith("actions/download-artifact@") and steps[dl]["with"]["name"] == "scheduler-backup-${{ github.run_id }}"
    for i in (dl, ver):
        assert steps[i]["if"] == "github.event.inputs.mode == 'scheduler-backup' && success()"
    v = steps[ver]["run"]
    assert "steps.upload.outputs.artifact-id" in str(steps[ver]["env"]) and "bash scripts/scheduler-config.sh verify-backup" in v
    assert "diff -r" in v
    # Still no schedule can reach it, and it can only read the repository.
    assert d["jobs"]["scheduler-config"]["permissions"] == {"contents": "read"}
