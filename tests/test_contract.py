"""Acceptance 6: status line <=800 chars; every failure JSON has reason + next."""

import json

from conftest import run_cli, start_with_stub, wait_terminal

REASONS = {
    "step_limit",
    "wall_limit",
    "model_error",
    "crash",
    "empty_submission",
    "needs_input",
    "cancelled",
    "env_error",
}


def test_status_line_short_and_shape(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path,
        repo,
        ["printf 'x%.0s' {1..5000} > big.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "done"
    rc, out, raw, _ = run_cli(["run", "status", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 0
    line = raw.strip()
    assert len(line) <= 800, len(line)
    assert set(out) == {"run_id", "state", "step", "elapsed_s", "wall_limit_s", "reason", "next"}
    assert isinstance(out["step"], int) and isinstance(out["elapsed_s"], int)
    assert isinstance(out["wall_limit_s"], int)
    assert out["reason"] is None


def test_failure_status_line_short_with_reason_and_next(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path, repo, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
    )
    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "failed" and final["reason"] == "empty_submission"
    assert final["reason"] in REASONS
    assert final["next"]
    rc, out, raw, _ = run_cli(["run", "status", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 1
    assert len(raw.strip()) <= 800
    assert out["reason"] == "empty_submission"
    assert out["next"].startswith("agentkit run ")


def test_every_failure_json_has_reason_and_next(tmp_path, repo, monkeypatch):
    env = dict(__import__("conftest").base_env())
    cases = [
        (["run", "start"], 2),  # missing required args
        (["run", "status", "nonexistent"], 3),
        (["run", "result", "nonexistent"], 3),
        (["run", "cancel", "nonexistent"], 3),
        (["run", "start", "--repo", "/no/such/repo", "--task", "x", "--runs-dir", str(tmp_path / "runs")], 3),
        (["run", "start", "--repo", str(repo), "--task", "x", "--wall-minutes", "0",
          "--runs-dir", str(tmp_path / "runs")], 2),
    ]
    for args, expected_rc in cases:
        rc, out, raw, _ = run_cli(args, env=env)
        assert rc == expected_rc, (args, rc, raw)
        assert out is not None, (args, raw)
        assert out.get("reason") in REASONS, (args, out)
        assert isinstance(out.get("next"), str) and out["next"], (args, out)
        assert len(raw.strip()) <= 800, (args, len(raw.strip()))


def test_cancel_run(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path, repo, ["sleep 60", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
    )
    import time

    time.sleep(0.8)
    rc, out, raw, _ = run_cli(["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 0, (raw,)
    assert out["state"] == "failed"
    assert out["reason"] == "cancelled"
    assert out["next"]
    rc, res, _, _ = run_cli(["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 1 and res["reason"] == "cancelled"
    # worker must be dead
    import json, os

    status = json.loads((runs_dir / run_id / "status.json").read_text())
    if status.get("pid"):
        try:
            os.kill(status["pid"], 0)
            alive = True
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
        assert not alive or _is_zombie(status["pid"])
    events = [json.loads(l) for l in (runs_dir / run_id / "events.jsonl").read_text().splitlines() if l.strip()]
    assert any(e["kind"] == "cancelled" for e in events)


def _is_zombie(pid):
    try:
        stat = open(f"/proc/{pid}/stat").read()
        return stat.rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True
