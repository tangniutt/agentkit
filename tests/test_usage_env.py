"""Acceptance 9: usage errors exit 2; missing repo / env errors exit 3."""

from conftest import base_env, run_cli


def test_usage_error_exit_2(tmp_path):
    env = base_env()
    cases = [
        [],
        ["bogus"],
        ["run"],
        ["run", "start"],
        ["run", "start", "--repo", str(tmp_path)],
        ["run", "start", "--repo", str(tmp_path), "--task", "x", "--wall-minutes", "abc"],
        ["run", "status"],
    ]
    for args in cases:
        rc, out, raw, _ = run_cli(args, env=env)
        assert rc == 2, (args, rc, raw)
        assert out is not None and out.get("next"), (args, raw)


def test_missing_repo_exit_3(tmp_path):
    env = base_env()
    missing = tmp_path / "does-not-exist"
    rc, out, raw, _ = run_cli(
        ["run", "start", "--repo", str(missing), "--task", "x", "--runs-dir", str(tmp_path / "runs")],
        env=env,
    )
    assert rc == 3, raw
    assert out["reason"] == "env_error"
    assert out["next"]


def test_not_a_git_repo_exit_3(tmp_path):
    env = base_env()
    plain = tmp_path / "plain"
    plain.mkdir()
    rc, out, raw, _ = run_cli(
        ["run", "start", "--repo", str(plain), "--task", "x", "--runs-dir", str(tmp_path / "runs")],
        env=env,
    )
    assert rc == 3, raw
    assert out["reason"] == "env_error"


def test_disk_full_during_start_exit_3(tmp_path, monkeypatch):
    # shrink free-space threshold so the start path triggers env_error
    import agentkit.cli as cli
    import agentkit.runner as runner
    import agentkit.store as store
    from conftest import make_repo

    repo = make_repo(tmp_path / "repo")
    orig = runner._check_disk

    def boom(runs_dir):
        raise store.EnvError("disk full: simulated")

    monkeypatch.setattr(runner, "_check_disk", boom)
    import io, json
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["run", "start", "--repo", str(repo), "--task", "x", "--runs-dir", str(tmp_path / "runs")])
    out = json.loads(buf.getvalue().strip())
    assert rc == 3
    assert out["reason"] == "env_error"
    assert "disk" in out["error"]
    assert orig is not None
