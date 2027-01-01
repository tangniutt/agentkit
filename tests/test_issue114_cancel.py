"""Regression tests for issue #114 slice B2 (worker self-defense, cancel side).

A worker-writable status.json claiming a terminal state must never make
``run cancel`` skip killing live worker/command/holder processes.  The terminal
state may decide the return value, but never whether live processes are reaped,
and the forged state is not proof of death.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import base_env, run_cli, write_stub

from agentkit import runner
from agentkit import store as st


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            value = predicate()
        except Exception:  # noqa: BLE001 - polling helper
            value = None
        last = value
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not reached before timeout; last={last!r}")


def _force_kill(pid: int | None) -> None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return
    for fn in (
        lambda: os.killpg(pid, signal.SIGKILL),
        lambda: os.kill(pid, signal.SIGKILL),
    ):
        try:
            fn()
        except OSError:
            pass


def _env_names(pid: int) -> set[str]:
    env = st.process_environ(pid) or {}
    return set(env)


def _start_blocking_run(tmp_path: Path, repo: Path) -> tuple[str, Path, dict, Path]:
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, ["sleep 60"], name="b2-blocking.json")
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "block in a live command",
            "--wall-minutes",
            "5",
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0 and out is not None, (rc, raw, err)
    return out["run_id"], runs_dir, env, runs_dir / out["run_id"]


def _wait_live_worker_and_command(run_id: str, run_dir: Path) -> tuple[int, int]:
    worker_pid = _wait_for(
        lambda: runner._find_run_worker_pid(run_id, run_dir), timeout=20
    )
    status = _wait_for(
        lambda: (
            data
            if (data := _read_json(run_dir / "status.json")).get("state") == "running"
            and data.get("pid") == worker_pid
            else None
        ),
        timeout=20,
    )
    assert status["pid"] == worker_pid
    command_pid = _wait_for(
        lambda: (
            pid
            if (pid := _read_json(run_dir / "active-command.json").get("pid"))
            and st.pid_alive(pid)
            else None
        ),
        timeout=20,
    )
    return worker_pid, command_pid


def _spawn_fake_holder(run_dir: Path) -> subprocess.Popen:
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(120)",
            "agentkit.runner",
            "--holder",
            "--runs-dir",
            str(run_dir.parent),
            "--run-id",
            run_dir.name,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _write_json(
        run_dir / "holder.json",
        {
            "pid": proc.pid,
            "pid_start_time": st.process_start_time(proc.pid),
            "port": 1,
        },
    )
    return proc


@pytest.mark.parametrize("forged_state", ["done", "failed"])
def test_cancel_kills_live_processes_despite_forged_terminal_status(
    tmp_path, repo, forged_state
):
    run_id, runs_dir, env, run_dir = _start_blocking_run(tmp_path, repo)
    worker_pid = command_pid = None
    holder: subprocess.Popen | None = None
    group_pids: set[int] = set()
    try:
        worker_pid, command_pid = _wait_live_worker_and_command(run_id, run_dir)
        group_pids = set(st.live_process_group_members(command_pid))
        assert command_pid in group_pids
        holder = _spawn_fake_holder(run_dir)
        assert holder.poll() is None, "fake holder did not stay alive"

        # Worker-controlled status.json now claims the run already finished.
        forged = _read_json(run_dir / "status.json")
        forged.update(
            state=forged_state,
            reason="wall_limit" if forged_state == "failed" else None,
            finished_at=time.time(),
        )
        _write_json(run_dir / "status.json", forged)

        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env
        )

        assert rc == 0, (rc, raw, err)
        assert out is not None, (raw, err)
        assert out.get("state") == "failed" and out.get("reason") == "cancelled", (
            "forged terminal status must not be accepted as proof of death",
            out,
        )
        # Verification is immediate: cancel must not return before death.
        assert not st.pid_alive(worker_pid), ("worker survived cancel", worker_pid)
        assert not st.pid_alive(command_pid), ("command session survived cancel", command_pid)
        for pid in group_pids:
            assert not st.pid_alive(pid), ("command group member survived", pid)
        assert holder.poll() is not None, "holder survived cancel"
        assert not st.pid_alive(holder.pid), "holder survived cancel"
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)
        for pid in group_pids:
            _force_kill(pid)
        if holder is not None:
            _force_kill(holder.pid)
            try:
                holder.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass


def test_cancel_no_start_time_forged_terminal_still_kills_live_processes(
    tmp_path, repo
):
    """No-start-time legacy identity plus forged terminal status must not skip kill."""
    run_id, runs_dir, env, run_dir = _start_blocking_run(tmp_path, repo)
    worker_pid = command_pid = None
    holder: subprocess.Popen | None = None
    group_pids: set[int] = set()
    try:
        worker_pid, command_pid = _wait_live_worker_and_command(run_id, run_dir)
        group_pids = set(st.live_process_group_members(command_pid))
        assert command_pid in group_pids
        holder = _spawn_fake_holder(run_dir)
        assert holder.poll() is None, "fake holder did not stay alive"

        # Forge a terminal status and strip every recorded worker start-time
        # identity so the legacy/no-start-time path is exercised as well.
        forged = _read_json(run_dir / "status.json")
        for key in ("pid_start_time", "pid_start_ticks", "process_start_time"):
            forged.pop(key, None)
        forged.update(state="done", reason=None, finished_at=time.time())
        _write_json(run_dir / "status.json", forged)

        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env
        )

        assert rc == 0, (rc, raw, err)
        assert out is not None, (raw, err)
        assert out.get("state") == "failed" and out.get("reason") == "cancelled", (
            "forged terminal status without start time must not skip kill",
            out,
        )
        assert not st.pid_alive(worker_pid), ("worker survived cancel", worker_pid)
        assert not st.pid_alive(command_pid), ("command session survived cancel", command_pid)
        for pid in group_pids:
            assert not st.pid_alive(pid), ("command group member survived", pid)
        assert holder.poll() is not None, "holder survived cancel"
        assert not st.pid_alive(holder.pid), "holder survived cancel"
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)
        for pid in group_pids:
            _force_kill(pid)
        if holder is not None:
            _force_kill(holder.pid)
            try:
                holder.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass


def test_worker_and_command_env_exclude_run_dir_and_run_id(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        ["env > env_dump.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="b2-env.json",
    )
    env = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "AGENTKIT_RUN_DIR": "/tmp/manager-marker-must-not-leak",
            "AGENTKIT_RUN_ID": "manager-marker-must-not-leak",
        }
    )
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "dump env",
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0 and out is not None, (rc, raw, err)
    run_id = out["run_id"]
    run_dir = runs_dir / run_id

    # The worker process itself must not carry the private markers.
    worker_pid = _wait_for(
        lambda: runner._find_run_worker_pid(run_id, run_dir), timeout=20
    )
    names = _env_names(worker_pid)
    assert "AGENTKIT_RUN_DIR" not in names, "AGENTKIT_RUN_DIR leaked into worker env"
    assert "AGENTKIT_RUN_ID" not in names, "AGENTKIT_RUN_ID leaked into worker env"

    deadline = time.time() + 20
    while time.time() < deadline:
        status = _read_json(run_dir / "status.json")
        if status.get("state") in ("done", "failed"):
            break
        time.sleep(0.1)
    assert status.get("state") == "done", status
    dump = (run_dir.parent / "worktrees" / run_id / "env_dump.txt").read_text(
        encoding="utf-8"
    )
    dumped = {line.split("=", 1)[0] for line in dump.splitlines() if "=" in line}
    assert "PATH" in dumped
    assert "AGENTKIT_RUN_DIR" not in dumped, "worker bash saw AGENTKIT_RUN_DIR"
    assert "AGENTKIT_RUN_ID" not in dumped, "worker bash saw AGENTKIT_RUN_ID"
