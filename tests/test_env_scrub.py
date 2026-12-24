"""Acceptance 8: worker bash children never see *_API_KEY / *_TOKEN / *_SECRET."""

from conftest import base_env, run_cli, start_with_stub, wait_terminal, write_stub


def test_env_scrub_in_bash_children(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path, repo, ["env > env_dump.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
    )
    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "done", final
    dump = (runs_dir / "worktrees" / run_id / "env_dump.txt").read_text()
    lines = dump.splitlines()
    names = {line.split("=", 1)[0] for line in lines if "=" in line}
    assert "PATH" in names  # env works
    for name in names:
        assert not name.endswith("_API_KEY"), f"leaked {name}"
        assert not name.endswith("_TOKEN"), f"leaked {name}"
        assert not name.endswith("_SECRET"), f"leaked {name}"


def test_env_scrub_actually_removes_injected_secrets(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, ["env > env_dump.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "AGENTKIT_API_KEY": "sk-test-secret-value",
            "MY_GITHUB_TOKEN": "ghp_test",
            "APP_SECRET": "shh",
        }
    )
    rc, out, _, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, err)
    final = wait_terminal(runs_dir, out["run_id"], env)
    assert final["state"] == "done"
    dump = (runs_dir / "worktrees" / out["run_id"] / "env_dump.txt").read_text()
    assert "sk-test-secret-value" not in dump
    assert "ghp_test" not in dump
    assert "shh" not in dump
    assert "AGENTKIT_API_KEY" not in dump
    assert "MY_GITHUB_TOKEN" not in dump
    assert "APP_SECRET" not in dump
