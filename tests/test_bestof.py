"""Integration tests for examples/bestof.py using AGENTKIT_STUB_TRANSCRIPT.

The stub transcript is supplied through one environment variable to every
agentkit subprocess started by the driver, so the attempts in a single driver
invocation are intentionally identical.  That is enough to verify deterministic
acceptance and attempt ordering; mixed pass/fail verdicts are covered by
pointing one prefixed key at an already-finished run (the idempotency contract)
while a later attempt runs with the passing stub.
"""

from __future__ import annotations

import json
import shlex
import stat
import subprocess
import sys
from pathlib import Path

from conftest import NEXT, base_env, run_cli, wait_terminal, write_stub

BESTOF = NEXT / "examples" / "bestof.py"
TASK = "make the requested change"

PASSING_COMMANDS = [
    "printf 'def add(a, b):\\n    return a + b\\n\\ndef marker():\\n    return \"bestof-ok\"\\n' > app.py",
    "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
]
PASSING_CHECK = (
    f"{shlex.quote(sys.executable)} -c "
    + shlex.quote("import app; assert app.marker() == 'bestof-ok'")
)


def _run_bestof(args: list[str], env: dict | None = None, timeout: float = 90):
    proc = subprocess.run(
        [sys.executable, str(BESTOF), *args],
        capture_output=True,
        text=True,
        env=env or base_env(),
        cwd=str(NEXT),
        timeout=timeout,
    )
    raw = proc.stdout.strip()
    parsed = None
    if raw:
        assert len(raw.splitlines()) == 1, f"expected single-line JSON, got: {raw!r}"
        parsed = json.loads(raw)
    return proc.returncode, parsed, raw, proc.stderr


def _base_args(repo: Path, runs_dir: Path, n: int, checks: list[str]) -> list[str]:
    args = [
        "--repo",
        str(repo),
        "--task",
        TASK,
        "--n",
        str(n),
        "--poll-seconds",
        "0.05",
        "--runs-dir",
        str(runs_dir),
    ]
    for check in checks:
        args += ["--check", check]
    return args


def test_winner_is_lowest_passing_attempt(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, PASSING_COMMANDS)
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})

    rc, out, raw, err = _run_bestof(_base_args(repo, runs_dir, 2, [PASSING_CHECK]), env=env)
    assert rc == 0, (raw, err)
    assert set(out) == {"winner_run_id", "patch", "attempts", "next"}
    assert out["winner_run_id"] == out["attempts"][0]["run_id"]
    assert out["patch"] and Path(out["patch"]).is_file()
    assert out["next"].startswith("git -C ")
    assert len(out["attempts"]) == 2
    for attempt in out["attempts"]:
        assert set(attempt) == {"run_id", "state", "reason", "verdict"}
        assert attempt["state"] == "done"
        assert attempt["reason"] is None
        assert attempt["verdict"] == "pass"


def test_mixed_attempts_pick_first_passing_in_attempt_order(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    failing_stub = write_stub(
        tmp_path,
        [
            "printf 'def add(a, b):\\n    return a + b\\n\\ndef marker():\\n    return \"wrong\"\\n' > app.py",
            "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
        name="failing-stub.json",
    )
    failing_env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(failing_stub)})

    # Pre-seed key attempt-0 with a completed run whose patch will fail the
    # acceptance check.  The driver's key attempt-1 then starts fresh with the
    # passing stub below, letting us verify ordering and verdict selection.
    rc, started, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            TASK,
            "--key",
            "mix-0",
            "--runs-dir",
            str(runs_dir),
        ],
        env=failing_env,
    )
    assert rc == 0, (raw, err)
    final = wait_terminal(runs_dir, started["run_id"], failing_env)
    assert final["state"] == "done", final

    passing_stub = write_stub(tmp_path, PASSING_COMMANDS, name="passing-stub.json")
    passing_env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(passing_stub)})
    args = _base_args(repo, runs_dir, 2, [PASSING_CHECK])
    args += ["--key-prefix", "mix"]

    rc, out, raw, err = _run_bestof(args, env=passing_env)
    assert rc == 0, (raw, err)
    assert [a["verdict"] for a in out["attempts"]] == ["fail", "pass"]
    assert out["attempts"][0]["run_id"] == started["run_id"]
    assert out["winner_run_id"] == out["attempts"][1]["run_id"]
    assert out["winner_run_id"] != out["attempts"][0]["run_id"]


def test_none_pass_exits_1_with_null_winner(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, PASSING_COMMANDS)
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    failing_check = f"{shlex.quote(sys.executable)} -c 'raise SystemExit(1)'"

    rc, out, raw, err = _run_bestof(_base_args(repo, runs_dir, 2, [failing_check]), env=env)
    assert rc == 1, (raw, err)
    assert out["winner_run_id"] is None
    assert out["patch"] is None
    assert out["next"]
    assert len(out["attempts"]) == 2
    for attempt in out["attempts"]:
        assert attempt["state"] == "done"
        assert attempt["reason"] is None
        assert attempt["verdict"] == "fail"


def test_failed_empty_attempts_recorded_not_judged(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        ["echo no changes here", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})

    rc, out, raw, err = _run_bestof(_base_args(repo, runs_dir, 2, [PASSING_CHECK]), env=env)
    assert rc == 1, (raw, err)
    assert out["winner_run_id"] is None
    assert out["patch"] is None
    assert len(out["attempts"]) == 2
    for attempt in out["attempts"]:
        assert set(attempt) == {"run_id", "state", "reason", "verdict"}
        assert attempt["run_id"]
        assert attempt["state"] == "failed"
        assert attempt["reason"] == "empty_submission"
        assert attempt["verdict"] is None
    assert len({a["run_id"] for a in out["attempts"]}) == 2


def test_usage_error_exits_2_with_one_json_line(tmp_path, repo):
    env = base_env()
    rc, out, raw, _ = _run_bestof(
        ["--repo", str(repo), "--task", TASK, "--n", "0", "--check", "true"],
        env=env,
    )
    assert rc == 2, raw
    assert out is not None and out["reason"] == "env_error" and out["next"]

    rc, out, raw, _ = _run_bestof(
        [
            "--repo",
            str(repo),
            "--task",
            TASK,
            "--n",
            "1",
            "--check",
            "true",
            "--environment",
            "{not-json",
        ],
        env=env,
    )
    assert rc == 2, raw
    assert out is not None and out["next"]


def test_all_start_failures_exit_3(tmp_path, repo):
    # Make the runs directory impossible to create so every agentkit CLI
    # `run start` invocation fails.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    runs_dir = blocker / "runs"
    stub = write_stub(tmp_path, PASSING_COMMANDS)
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})

    rc, out, raw, _ = _run_bestof(_base_args(repo, runs_dir, 2, [PASSING_CHECK]), env=env)
    assert rc == 3, raw
    assert out is not None
    assert out["reason"] == "env_error"
    assert out["next"]


FAKE_DOCKER = r'''#!/usr/bin/env bash
LOG="${FAKE_DOCKER_LOG:-/tmp/fake-docker.log}"
printf '%s\n' "$*" >> "$LOG"
sub="${1:-}"; shift || true
case "$sub" in
  run) echo "${FAKE_DOCKER_CID:-fakecid123}" ;;
  exec)
    while [ $# -gt 0 ]; do
      case "$1" in
        -w) shift 2 ;;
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
    (cd "$FAKE_DOCKER_WORKDIR" && /bin/bash -c "$cmd")
    ;;
  rm|stop|kill) exit 0 ;;
  *) exit 0 ;;
esac
'''


def test_environment_passthrough_docker_mode(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    script = tmp_path / "fake-docker"
    script.write_text(FAKE_DOCKER, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    workdir = tmp_path / "container-workdir"
    workdir.mkdir()
    log = tmp_path / "fake-docker.log"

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
    stub = write_stub(tmp_path, commands)
    env = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "MSWEA_DOCKER_EXECUTABLE": str(script),
            "FAKE_DOCKER_LOG": str(log),
            "FAKE_DOCKER_WORKDIR": str(workdir),
            "FAKE_DOCKER_CID": "bestof-cid-1",
        }
    )
    env_spec = {"class": "docker", "image": "img:1", "cwd": "/testbed"}
    args = _base_args(repo, runs_dir, 1, ["grep -q goodbye hello.txt"])
    args += ["--environment", json.dumps(env_spec)]

    rc, out, raw, err = _run_bestof(args, env=env)
    assert rc == 0, (raw, err)
    assert out["winner_run_id"] == out["attempts"][0]["run_id"]
    run_dir = runs_dir / out["winner_run_id"]
    brief = json.loads((run_dir / "brief.json").read_text())
    assert brief["environment"] == env_spec
    assert "run -d" in log.read_text()
    assert "rm -f bestof-cid-1" in log.read_text()
