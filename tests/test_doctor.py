"""`agentkit doctor`: one-line local setup diagnosis for managers."""

import json
import os

from conftest import base_env, run_cli

CHECK_NAMES = ["python", "runs_dir", "model_env", "git"]


def _doctor_env(extra=None):
    env = base_env()
    for name in ("AGENTKIT_MODEL", "AGENTKIT_API_BASE", "AGENTKIT_API_KEY"):
        env.pop(name, None)
    env.update(
        {
            "AGENTKIT_MODEL": "test-model",
            "AGENTKIT_API_BASE": "http://127.0.0.1:9/v1",
            "AGENTKIT_API_KEY": "sk-doctor-test-secret",
        }
    )
    if extra:
        env.update(extra)
    return env


def _by_name(report):
    return {check["name"]: check for check in report["checks"]}


def test_doctor_ok_shape_and_creates_runs_dir(tmp_path):
    runs_dir = tmp_path / "runs"
    assert not runs_dir.exists()

    rc, report, raw, err = run_cli(
        ["doctor", "--runs-dir", str(runs_dir)], env=_doctor_env()
    )

    assert rc == 0, (raw, err)
    assert set(report) == {"ok", "checks"}
    assert report["ok"] is True
    assert [c["name"] for c in report["checks"]] == CHECK_NAMES
    for check in report["checks"]:
        assert set(check) == {"name", "ok", "detail"}
        assert isinstance(check["ok"], bool)
        assert isinstance(check["detail"], str) and check["detail"]
    assert _by_name(report)["model_env"]["ok"] is True
    assert runs_dir.is_dir()
    # only creating runs_dir is permitted; do not create worktrees/etc.
    assert list(runs_dir.iterdir()) == []
    assert len(raw.strip().splitlines()) == 1


def test_doctor_missing_api_key_exits_one(tmp_path):
    env = _doctor_env()
    env.pop("AGENTKIT_API_KEY")
    rc, report, raw, _ = run_cli(
        ["doctor", "--runs-dir", str(tmp_path / "runs")], env=env
    )
    assert rc == 1
    assert report["ok"] is False
    model = _by_name(report)["model_env"]
    assert model["ok"] is False
    assert "AGENTKIT_API_KEY" in model["detail"]


def test_doctor_blank_env_values_count_as_missing(tmp_path):
    env = _doctor_env(
        {"AGENTKIT_MODEL": "   ", "AGENTKIT_API_BASE": "", "AGENTKIT_API_KEY": "k"}
    )
    rc, report, _, _ = run_cli(["doctor", "--runs-dir", str(tmp_path / "runs")], env=env)
    assert rc == 1
    model = _by_name(report)["model_env"]
    assert model["ok"] is False
    assert "AGENTKIT_MODEL" in model["detail"]
    assert "AGENTKIT_API_BASE" in model["detail"]


def test_doctor_never_prints_api_key(tmp_path):
    secret = "sk-UNIQUE-DOCTOR-SECRET-0123456789"
    env = _doctor_env({"AGENTKIT_API_KEY": secret})
    rc, report, raw, err = run_cli(
        ["doctor", "--runs-dir", str(tmp_path / "runs")], env=env
    )
    assert rc == 0
    assert report["ok"] is True
    assert secret not in raw
    assert secret not in err
    assert secret not in json.dumps(report)


def test_doctor_uses_agentkit_runs_dir_default(tmp_path):
    runs_dir = tmp_path / "from-env"
    env = _doctor_env({"AGENTKIT_RUNS_DIR": str(runs_dir)})
    rc, report, raw, _ = run_cli(["doctor"], env=env)
    assert rc == 0, raw
    assert runs_dir.is_dir()
    runs = _by_name(report)["runs_dir"]
    assert runs["ok"] is True
    assert str(runs_dir) in runs["detail"]


def test_doctor_unwritable_runs_dir(tmp_path):
    runs_dir = tmp_path / "locked"
    runs_dir.mkdir()
    runs_dir.chmod(0o500)
    try:
        rc, report, raw, _ = run_cli(
            ["doctor", "--runs-dir", str(runs_dir)], env=_doctor_env()
        )
    finally:
        runs_dir.chmod(0o700)
    assert rc == 1
    runs = _by_name(report)["runs_dir"]
    assert runs["ok"] is False
    assert "--runs-dir" in runs["detail"]


def test_doctor_runs_dir_is_a_file(tmp_path):
    path = tmp_path / "not-a-dir"
    path.write_text("x", encoding="utf-8")
    rc, report, _, _ = run_cli(
        ["doctor", "--runs-dir", str(path)], env=_doctor_env()
    )
    assert rc == 1
    runs = _by_name(report)["runs_dir"]
    assert runs["ok"] is False
    assert "not a directory" in runs["detail"]


def test_doctor_malformed_runs_dir_parent(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    rc, report, _, _ = run_cli(
        ["doctor", "--runs-dir", str(blocker / "child")], env=_doctor_env()
    )
    assert rc == 1
    runs = _by_name(report)["runs_dir"]
    assert runs["ok"] is False
    assert "cannot create runs_dir" in runs["detail"]


def test_doctor_missing_git(tmp_path):
    no_git = tmp_path / "empty-bin"
    no_git.mkdir()
    env = _doctor_env({"PATH": str(no_git)})
    rc, report, raw, _ = run_cli(
        ["doctor", "--runs-dir", str(tmp_path / "runs")], env=env
    )
    assert rc == 1
    git = _by_name(report)["git"]
    assert git["ok"] is False
    assert "PATH" in git["detail"]
    assert _by_name(report)["runs_dir"]["ok"] is True
