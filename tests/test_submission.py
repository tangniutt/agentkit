"""Acceptance 5: submission extraction, empty submission, result shapes + exit codes."""

import json
from pathlib import Path

from conftest import run_cli, start_with_stub, wait_terminal


def test_empty_submission_fails(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path, repo, ["echo no changes here", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
    )
    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "failed"
    assert final["reason"] == "empty_submission"
    assert "agentkit run" in final["next"]
    rc, res, _, _ = run_cli(["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 1
    assert res["state"] == "failed"
    assert res["reason"] == "empty_submission"
    assert res["next"].startswith("agentkit run start")
    assert json.dumps(res).count("\n") == 0


def test_real_diff_produces_patch_and_result_shape(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path,
        repo,
        [
            "printf 'def add(a, b):\\n    return a + b\\n\\ndef sub(a, b):\\n    return a - b\\n' > app.py",
            "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
    )
    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "done", final
    assert final["reason"] is None

    rc, res, raw, _ = run_cli(["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 0
    assert res["run_id"] == run_id
    assert res["state"] == "done"
    patch = Path(res["patch"])
    assert patch.is_file() and patch.name == "patch.diff"
    assert patch.read_text() == (runs_dir / run_id / "patch.diff").read_text()
    assert "sub(a, b)" in patch.read_text()
    assert res["files"] == ["app.py"]
    assert "app.py" in res["diffstat"]
    assert res["next"]

    # Run dir artifacts per contract
    rd = runs_dir / run_id
    for name in ("brief.json", "status.json", "events.jsonl", "trajectory.json", "patch.diff", "worker.log"):
        assert (rd / name).exists(), name
    status = json.loads((rd / "status.json").read_text())
    assert status["state"] == "done" and status["reason"] is None
    assert status["step"] == 2
    events = [json.loads(l) for l in (rd / "events.jsonl").read_text().splitlines() if l.strip()]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "started" and "step" in kinds and "submitted" in kinds and kinds[-1] == "done"
    for e in events:
        assert {"seq", "ts", "kind", "reason"} <= set(e)

    # trajectory saved by mini
    traj = json.loads((rd / "trajectory.json").read_text())
    assert traj["info"]["exit_status"] == "Submitted"


def test_patch_applies_cleanly_to_base(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path,
        repo,
        ["echo extra >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "done"
    rc, res, _, _ = run_cli(["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 0
    dest = tmp_path / "copy"
    import subprocess

    subprocess.run(["git", "clone", "-q", str(repo), str(dest)], check=True)
    ap = subprocess.run(
        ["git", "-C", str(dest), "apply", res["patch"]], capture_output=True, text=True
    )
    assert ap.returncode == 0, ap.stderr
    assert "extra" in (dest / "hello.txt").read_text()


def test_step_limit_fails(tmp_path, repo):
    # 251 no-op-ish steps then never submits -> step_limit (default 250)
    cmds = ["true"] * 251
    run_id, runs_dir, env = start_with_stub(tmp_path, repo, cmds)
    final = wait_terminal(runs_dir, run_id, env, timeout=60)
    assert final["state"] == "failed"
    assert final["reason"] == "step_limit", final
    assert final["step"] == 250
