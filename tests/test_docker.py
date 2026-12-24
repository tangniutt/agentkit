"""Docker environment support: fake docker executable, no daemon required."""

import json
import os
import shlex
import stat
import time
from pathlib import Path

from conftest import base_env, run_cli, write_stub

FAKE_DOCKER = r'''#!/usr/bin/env bash
LOG="${FAKE_DOCKER_LOG:-/tmp/fake-docker.log}"
printf '%s\n' "$*" >> "$LOG"
sub="${1:-}"; shift || true
case "$sub" in
  run)
    if [ "${FAKE_DOCKER_FAIL_RUN:-0}" = "1" ]; then
      echo "pull access denied for image" >&2
      exit 1
    fi
    echo "${FAKE_DOCKER_CID:-fakecid123}"
    ;;
  exec)
    cwd=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -w) cwd="$2"; shift 2 ;;
        -e) shift 2 ;;
        *) break ;;
      esac
    done
    cid="$1"; shift
    if [ "$#" -ge 3 ] && [ "$1" = "bash" ] && [ "$2" = "-c" ]; then
      cmd="$3"
    else
      cmd="$*"
    fi
    workdir="${FAKE_DOCKER_WORKDIR:-$PWD}"
    (cd "$workdir" && /bin/bash -c "$cmd")
    ;;
  rm|stop|kill)
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
'''


def _fake_docker(tmp_path: Path, cid: str = "fake-cid-1"):
    script = tmp_path / "fake-docker"
    script.write_text(FAKE_DOCKER, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    log = tmp_path / "fake-docker.log"
    workdir = tmp_path / "container-workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    return script, log, workdir


def _start(
    tmp_path: Path,
    repo: Path,
    commands: list[str],
    *,
    environment: dict | None = None,
    extra_args: list[str] | None = None,
    extra_env: dict | None = None,
):
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, commands)
    script, log, workdir = _fake_docker(tmp_path)
    env_overrides = {
        "AGENTKIT_STUB_TRANSCRIPT": str(stub),
        "MSWEA_DOCKER_EXECUTABLE": str(script),
        "FAKE_DOCKER_LOG": str(log),
        "FAKE_DOCKER_WORKDIR": str(workdir),
        "FAKE_DOCKER_CID": "fake-cid-1",
    }
    if extra_env:
        env_overrides.update(extra_env)
    env = base_env(env_overrides)
    args = [
        "run",
        "start",
        "--repo",
        str(repo),
        "--task",
        "fix the issue",
        "--runs-dir",
        str(runs_dir),
        *(extra_args or []),
    ]
    if environment is not None:
        args += ["--environment", json.dumps(environment)]
    rc, out, raw, err = run_cli(args, env=env)
    assert rc == 0, (out, raw, err)
    return out["run_id"], runs_dir, env, script, log, workdir


def _wait_terminal(runs_dir: Path, run_id: str, env: dict, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        rc, out, _, _ = run_cli(
            ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=env, timeout=15
        )
        last = out
        if out and out.get("state") in ("done", "failed"):
            return out
        time.sleep(0.15)
    raise AssertionError(f"run {run_id} did not finish; last={last}")


def test_docker_constructs_environment_with_image_and_cwd(tmp_path, repo):
    env_spec = {"class": "docker", "image": "swebench/instance:latest", "cwd": "/testbed"}
    run_id, runs_dir, env, _script, log, _workdir = _start(
        tmp_path,
        repo,
        ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        environment=env_spec,
    )
    final = _wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "failed" and final["reason"] == "empty_submission"

    run_dir = runs_dir / run_id
    brief = json.loads((run_dir / "brief.json").read_text())
    assert brief["environment"] == env_spec
    status = json.loads((run_dir / "status.json").read_text())
    assert status["container_id"] == "fake-cid-1"
    assert (run_dir / "container_id").read_text().strip() == "fake-cid-1"
    assert (run_dir / "container.json").is_file()

    run_line = log.read_text().splitlines()[0]
    assert "run -d" in run_line
    assert "-w /testbed" in run_line
    assert "swebench/instance:latest" in run_line

    traj = json.loads((run_dir / "trajectory.json").read_text())
    env_info = traj["info"]["config"]["environment"]
    assert env_info["image"] == "swebench/instance:latest"
    assert env_info["cwd"] == "/testbed"
    assert env_info["forward_env"] == []
    # Wrapper defaults pull_timeout generously (vendored 120s is too small
    # for multi-GB eval images); brief spec may still override.
    assert env_info["pull_timeout"] == 1800
    assert traj["info"]["config"]["environment_type"].endswith("DockerEnvironment")
    # Normal completion removes the container.
    assert "rm -f fake-cid-1" in log.read_text()


def test_docker_submission_text_becomes_patch_diff(tmp_path, repo):
    patch = (
        "diff --git a/hello.txt b/hello.txt\n"
        "index 1111111..2222222 100644\n"
        "--- a/hello.txt\n"
        "+++ b/hello.txt\n"
        "@@ -1 +1 @@\n"
        "-hello\n"
        "+goodbye\n"
    )
    commands = [
        "printf '%s' " + shlex.quote(patch) + " > patch.txt",
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT && cat patch.txt",
    ]
    run_id, runs_dir, env, _script, _log, _workdir = _start(
        tmp_path,
        repo,
        commands,
        environment={"class": "docker", "image": "img:1", "cwd": "/testbed"},
    )
    final = _wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "done", final

    run_dir = runs_dir / run_id
    assert (run_dir / "patch.diff").read_text() == patch
    rc, res, _, _ = run_cli(["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 0
    assert res["state"] == "done"
    assert res["files"] == ["hello.txt"]
    assert "hello.txt" in res["diffstat"]


def test_docker_empty_submission_is_empty_submission(tmp_path, repo):
    run_id, runs_dir, env, _script, _log, _workdir = _start(
        tmp_path,
        repo,
        ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        environment={"class": "docker", "image": "img:1", "cwd": "/testbed"},
    )
    final = _wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "failed"
    assert final["reason"] == "empty_submission"
    assert (runs_dir / run_id / "patch.diff").is_file()
    rc, res, _, _ = run_cli(["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 1 and res["reason"] == "empty_submission"


def test_guardian_wall_kill_removes_recorded_container(tmp_path, repo):
    cid = "guardian-cid-9"
    run_id, runs_dir, env, _script, log, _workdir = _start(
        tmp_path,
        repo,
        ["sleep 60", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        environment={"class": "docker", "image": "img:1", "cwd": "/testbed"},
        extra_args=["--wall-minutes", str(2 / 60)],
        extra_env={"FAKE_DOCKER_CID": cid},
    )
    run_dir = runs_dir / run_id
    deadline = time.time() + 10
    while time.time() < deadline and not (run_dir / "container_id").is_file():
        time.sleep(0.05)
    assert (run_dir / "container_id").read_text().strip() == cid

    final = _wait_terminal(runs_dir, run_id, env, timeout=20)
    assert final["state"] == "failed"
    assert final["reason"] == "wall_limit"
    # Wait briefly for the guardian's rm after writing terminal status.
    deadline = time.time() + 5
    while time.time() < deadline and f"rm -f {cid}" not in log.read_text():
        time.sleep(0.05)
    assert f"rm -f {cid}" in log.read_text()


def test_docker_env_scrubbed_and_forward_env_opt_in(tmp_path, repo):
    run_id, runs_dir, env, _script, log, workdir = _start(
        tmp_path,
        repo,
        ["env > env_dump.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        environment={
            "class": "docker",
            "image": "img:1",
            "cwd": "/testbed",
            "forward_env": ["SAFE_FORWARD", "MY_GITHUB_TOKEN"],
        },
        extra_env={
            "AGENTKIT_API_KEY": "sk-docker-secret",
            "MY_GITHUB_TOKEN": "ghp_docker_secret",
            "APP_SECRET": "shh-docker",
            "SAFE_FORWARD": "visible-value",
        },
    )
    final = _wait_terminal(runs_dir, run_id, env)
    assert final["state"] in ("done", "failed")
    dump = (workdir / "env_dump.txt").read_text()
    assert "sk-docker-secret" not in dump
    assert "ghp_docker_secret" not in dump
    assert "shh-docker" not in dump
    for name in ("AGENTKIT_API_KEY", "APP_SECRET"):
        assert name not in dump
    # An explicitly listed non-secret name is forwarded; the secret-looking one
    # is still never forwarded.
    log_text = log.read_text()
    assert "SAFE_FORWARD=visible-value" in log_text
    assert "MY_GITHUB_TOKEN" not in log_text


def test_docker_run_failure_is_env_error_exit_3(tmp_path, repo):
    script, log, workdir = _fake_docker(tmp_path)
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "MSWEA_DOCKER_EXECUTABLE": str(script),
            "FAKE_DOCKER_LOG": str(log),
            "FAKE_DOCKER_WORKDIR": str(workdir),
            "FAKE_DOCKER_FAIL_RUN": "1",
        }
    )
    rc, out, _, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "t",
            "--runs-dir",
            str(runs_dir),
            "--docker-image",
            "does-not-exist:latest",
        ],
        env=env,
    )
    assert rc == 0, (out, err)
    final = _wait_terminal(runs_dir, out["run_id"], env)
    assert final["state"] == "failed"
    assert final["reason"] == "env_error"
    # The explicit environment error maps to CLI exit 3, distinct from model_error.
    rc, res, raw, _ = run_cli(
        ["run", "result", out["run_id"], "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 3, raw
    assert res["reason"] == "env_error"
    assert res["next"].startswith("agentkit run start")


def test_missing_docker_binary_is_start_env_error(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "MSWEA_DOCKER_EXECUTABLE": str(tmp_path / "no-such-docker"),
        }
    )
    rc, out, raw, _ = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "t",
            "--runs-dir",
            str(runs_dir),
            "--environment",
            json.dumps({"class": "docker", "image": "img:1", "cwd": "/testbed"}),
        ],
        env=env,
    )
    assert rc == 3, raw
    assert out["reason"] == "env_error"
    assert len(raw.strip().splitlines()) == 1


def test_local_mode_brief_has_no_environment_key(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, _, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
        env=env,
    )
    assert rc == 0, (out, err)
    run_dir = runs_dir / out["run_id"]
    brief = json.loads((run_dir / "brief.json").read_text())
    assert "environment" not in brief
    final = _wait_terminal(runs_dir, out["run_id"], env)
    assert final["reason"] == "empty_submission"
    assert not (run_dir / "container_id").exists()
