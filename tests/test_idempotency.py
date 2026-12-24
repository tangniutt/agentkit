"""Acceptance 4: idempotency key -> same run_id, one worker."""

from conftest import run_cli, start_with_stub, wait_terminal


def test_same_key_twice_returns_same_run(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path,
        repo,
        ["echo one > a.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        extra_args=["--key", "job-123"],
    )
    rc, out, _, _ = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "make the change",
            "--runs-dir",
            str(runs_dir),
            "--key",
            "job-123",
        ],
        env=env,
    )
    assert rc == 0
    assert out["run_id"] == run_id
    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "done"

    # After completion, same key still returns the existing run
    rc, out2, _, _ = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "make the change",
            "--runs-dir",
            str(runs_dir),
            "--key",
            "job-123",
        ],
        env=env,
    )
    assert rc == 0 and out2["run_id"] == run_id and out2["state"] == "done"

    # exactly one run dir
    run_dirs = [
        p
        for p in runs_dir.iterdir()
        if p.is_dir() and p.name != "worktrees" and (p / "status.json").is_file()
    ]
    assert len(run_dirs) == 1, run_dirs
    # one worker process launched: one started event, one trajectory
    events = [line for line in (runs_dir / run_id / "events.jsonl").read_text().splitlines() if line.strip()]
    assert sum(1 for e in events if '"started"' in e) == 1


def test_different_keys_make_different_runs(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path,
        repo,
        ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        extra_args=["--key", "k1"],
    )
    rc, out, _, _ = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir), "--key", "k2"],
        env=env,
    )
    assert rc == 0 and out["run_id"] != run_id
    rc, res, _, _ = run_cli(["run", "list", "--runs-dir", str(runs_dir)], env=env)
    assert rc == 0
    assert len(res["runs"]) == 2
    assert all({"run_id", "state", "elapsed_s"} <= set(r) for r in res["runs"])
