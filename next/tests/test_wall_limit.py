"""Acceptance 3: wall limit kills a sleeping stub run -> failed/wall_limit."""

import time

from conftest import run_cli, start_with_stub, wait_terminal


def test_wall_limit_fails_within_limit_plus_10s(tmp_path, repo):
    # wall limit 3s (0.05 min); bash command sleeps far longer
    limit_s = 3
    t0 = time.time()
    run_id, runs_dir, env = start_with_stub(
        tmp_path,
        repo,
        ["sleep 60", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        extra_args=["--wall-minutes", str(limit_s / 60)],
    )
    final = wait_terminal(runs_dir, run_id, env, timeout=limit_s + 10 + 5)
    elapsed = time.time() - t0
    assert final["state"] == "failed", final
    assert final["reason"] == "wall_limit", final
    assert final["wall_limit_s"] == limit_s
    assert elapsed <= limit_s + 10, f"took {elapsed:.1f}s"
    rc, res, _, _ = run_cli(["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 1
    assert res["reason"] == "wall_limit"
