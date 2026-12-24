"""Acceptance 2: SIGKILL mid-run -> failed/crash, never stuck running."""

import os
import signal
import time

from conftest import run_cli, start_with_stub, wait_terminal


def test_sigkill_worker_mid_run_becomes_crash(tmp_path, repo):
    # stub command sleeps so the worker is definitely mid-step when killed
    run_id, runs_dir, env = start_with_stub(tmp_path, repo, ["sleep 30", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    status_path = runs_dir / run_id / "status.json"
    pid = None
    deadline = time.time() + 15
    while time.time() < deadline:
        import json

        try:
            status = json.loads(status_path.read_text())
        except Exception:
            time.sleep(0.05)
            continue
        if status.get("pid") and status.get("step", 0) >= 0:
            pid = status["pid"]
            if status.get("state") == "running":
                break
        time.sleep(0.05)
    assert pid, "worker pid never recorded"
    time.sleep(0.5)  # let it enter the sleep action
    os.kill(pid, signal.SIGKILL)

    final = wait_terminal(runs_dir, run_id, env, timeout=15)
    assert final["state"] == "failed", final
    assert final["reason"] == "crash", final
    assert final["next"]
    rc, res, _, _ = run_cli(["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 1
    assert res["state"] == "failed" and res["reason"] == "crash" and res["next"]

    events = [line for line in (runs_dir / run_id / "events.jsonl").read_text().splitlines() if line.strip()]
    import json

    kinds = [json.loads(e)["kind"] for e in events]
    assert "started" in kinds and "failed" in kinds
