"""Regression tests for issue #114 M2 (forged pid borrow-kill).

Kill authority must never rest on pid fields in worker-writable per-run files
alone.  A stranger pid written into status.json or holder.json (with a correct
kernel start time copied from /proc, or with no start time at all) must never
be signalled by cancel or the guardian wall.  A copy of another live run's
status with its ``run_id`` edited must not transplant kill authority either.
"""

from __future__ import annotations

import json
import os
import shutil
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


def _spawn_stranger_group() -> tuple[subprocess.Popen, int]:
    """Spawn an unrelated session leader plus a same-group sleep child.

    SIGTERM is ignored so a forged holder path cannot pass merely by sending
    the polite signal; a leak would also exercise the SIGKILL fallback.
    """
    code = (
        "import signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "child = subprocess.Popen(['sleep', '120'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(120)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    proc.stdout.close()
    assert line.isdigit(), f"stranger child pid not reported: {line!r}"
    child_pid = int(line)
    _wait_for(lambda: st.pid_alive(proc.pid) and st.pid_alive(child_pid), timeout=5)
    return proc, child_pid


def _stop_stranger(proc: subprocess.Popen | None, child_pid: int | None = None) -> None:
    if proc is not None:
        _force_kill(proc.pid)
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass
    _force_kill(child_pid)


def _start_live_run(
    tmp_path: Path,
    repo: Path,
    *,
    runs_dir: Path,
    name: str,
    wall_minutes: str = "5",
) -> tuple[str, dict, Path, int, int]:
    stub = write_stub(tmp_path, ["sleep 60"], name=f"{name}.json")
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            f"block in a live command for M2 {name}",
            "--wall-minutes",
            wall_minutes,
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0 and out is not None, (rc, raw, err)
    run_id = out["run_id"]
    run_dir = runs_dir / run_id
    worker_pid = _wait_for(
        lambda: runner._find_run_worker_pid(run_id, run_dir), timeout=20
    )
    _wait_for(
        lambda: (
            data.get("state") == "running" and data.get("pid") == worker_pid
            if isinstance(data := _read_json(run_dir / "status.json"), dict)
            else False
        ),
        timeout=20,
    )
    command_pid = _wait_for(
        lambda: (
            pid
            if (pid := _read_json(run_dir / "active-command.json").get("pid"))
            and st.pid_alive(pid)
            else None
        ),
        timeout=20,
    )
    return run_id, env, run_dir, worker_pid, command_pid


def _forge_status_pid(run_dir: Path, pid: int, *, start_mode: str) -> None:
    status = _read_json(run_dir / "status.json")
    status.update(state="running", pid=pid)
    for key in ("pid_start_time", "pid_start_ticks", "process_start_time"):
        status.pop(key, None)
    if start_mode == "correct":
        status["pid_start_time"] = st.process_start_time(pid)
    elif start_mode != "missing":
        raise AssertionError(start_mode)
    _write_json(run_dir / "status.json", status)


def _spawn_guardian(runs_dir: Path, run_id: str, *, wall_s: int = 1) -> subprocess.Popen:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agentkit.runner",
            "--guardian",
            "--runs-dir",
            str(runs_dir),
            "--run-id",
            run_id,
            "--guardian-wall-limit-s",
            str(wall_s),
            "--guardian-started-at",
            repr(time.time() - 120),
        ],
        env=base_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


@pytest.mark.parametrize("start_mode", ["correct", "missing"])
def test_cancel_forged_status_pid_leaves_stranger_alive(
    tmp_path, repo, start_mode
):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name=f"m2-cancel-{start_mode}"
    )
    stranger: subprocess.Popen | None = None
    stranger_child: int | None = None
    try:
        stranger, stranger_child = _spawn_stranger_group()
        _forge_status_pid(run_dir, stranger.pid, start_mode=start_mode)

        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env
        )

        assert rc == 0, (rc, raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        time.sleep(0.2)
        assert stranger.poll() is None, "cancel killed stranger from forged status pid"
        assert st.pid_alive(stranger_child), "cancel killed stranger child process"
        assert not st.pid_alive(worker_pid), "cancel failed to kill the run's own worker"
        assert not st.pid_alive(command_pid), "cancel failed to kill the run's own command"
    finally:
        _stop_stranger(stranger, stranger_child)
        _force_kill(worker_pid)
        _force_kill(command_pid)


def test_cancel_forged_no_start_status_when_worker_gone_leaves_stranger_alive(
    tmp_path, repo
):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name="m2-cancel-no-worker"
    )
    stranger: subprocess.Popen | None = None
    stranger_child: int | None = None
    try:
        stranger, stranger_child = _spawn_stranger_group()
        _forge_status_pid(run_dir, stranger.pid, start_mode="missing")
        # Force the fallback path: the status pid is all cancel can find.
        _force_kill(worker_pid)
        _force_kill(command_pid)
        _wait_for(lambda: not st.pid_alive(worker_pid), timeout=5)

        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env
        )

        assert rc == 0, (rc, raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        time.sleep(0.2)
        assert stranger.poll() is None, "cancel killed no-start-time forged status pid"
        assert st.pid_alive(stranger_child), "cancel killed stranger child process"
    finally:
        _stop_stranger(stranger, stranger_child)
        _force_kill(worker_pid)
        _force_kill(command_pid)


@pytest.mark.parametrize("start_mode", ["correct", "missing"])
def test_guardian_wall_forged_status_pid_leaves_stranger_alive(
    tmp_path, repo, start_mode
):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path,
        repo,
        runs_dir=runs_dir,
        name=f"m2-wall-{start_mode}",
        wall_minutes="60",
    )
    stranger: subprocess.Popen | None = None
    stranger_child: int | None = None
    guardian: subprocess.Popen | None = None
    try:
        stranger, stranger_child = _spawn_stranger_group()
        _forge_status_pid(run_dir, stranger.pid, start_mode=start_mode)

        guardian = _spawn_guardian(runs_dir, run_id)
        assert guardian.wait(timeout=15) == 0, (
            guardian.stderr.read() if guardian.stderr else ""
        )

        time.sleep(0.2)
        assert stranger.poll() is None, "guardian wall killed forged status pid"
        assert st.pid_alive(stranger_child), "guardian wall killed stranger child"
        assert not st.pid_alive(worker_pid), "guardian wall left own worker alive"
        assert not st.pid_alive(command_pid), "guardian wall left own command alive"
        final = _read_json(run_dir / "status.json")
        assert final.get("state") == "failed" and final.get("reason") == "wall_limit", final
    finally:
        _stop_stranger(stranger, stranger_child)
        if guardian is not None and guardian.poll() is None:
            _force_kill(guardian.pid)
            try:
                guardian.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
        _force_kill(worker_pid)
        _force_kill(command_pid)


def test_cancel_forged_active_command_leaves_stranger_alive(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name="m2-active"
    )
    stranger: subprocess.Popen | None = None
    stranger_child: int | None = None
    try:
        stranger, stranger_child = _spawn_stranger_group()
        _write_json(
            run_dir / "active-command.json",
            {
                "pid": stranger.pid,
                "start_time": st.process_start_time(stranger.pid),
            },
        )

        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env
        )

        assert rc == 0, (rc, raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        time.sleep(0.2)
        assert stranger.poll() is None, "cancel killed forged active-command pid"
        assert st.pid_alive(stranger_child), "cancel killed stranger child"
        assert not st.pid_alive(worker_pid), "cancel failed to kill own worker"
    finally:
        _stop_stranger(stranger, stranger_child)
        _force_kill(worker_pid)
        _force_kill(command_pid)


def test_cancel_forged_holder_pid_leaves_stranger_alive(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name="m2-holder"
    )
    stranger: subprocess.Popen | None = None
    stranger_child: int | None = None
    try:
        stranger, stranger_child = _spawn_stranger_group()
        _write_json(
            run_dir / "holder.json",
            {
                "pid": stranger.pid,
                "pid_start_time": st.process_start_time(stranger.pid),
                "port": 1,
            },
        )

        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env
        )

        assert rc == 0, (rc, raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        time.sleep(0.2)
        assert stranger.poll() is None, "cancel killed forged holder pid"
        assert st.pid_alive(stranger_child), "cancel killed forged holder descendant"
        assert not st.pid_alive(worker_pid), "cancel failed to kill own worker"
    finally:
        _stop_stranger(stranger, stranger_child)
        _force_kill(worker_pid)
        _force_kill(command_pid)


def test_cancel_copied_victim_status_edited_rid_leaves_victim_alive(tmp_path, repo):
    victim_runs = tmp_path / "victim-runs"
    victim_id, env, victim_dir, victim_worker, victim_command = _start_live_run(
        tmp_path, repo, runs_dir=victim_runs, name="m2-copy-victim"
    )
    attacker_runs = tmp_path / "attacker-runs"
    attacker_id = "r-m2-attacker-copy"
    attacker_dir = attacker_runs / attacker_id
    victim_status_before = (victim_dir / "status.json").read_bytes()
    victim_events_before = (victim_dir / "events.jsonl").read_bytes()
    try:
        shutil.copytree(victim_dir, attacker_dir)
        status = _read_json(attacker_dir / "status.json")
        status["run_id"] = attacker_id
        status["pid_start_time"] = st.process_start_time(victim_worker)
        _write_json(attacker_dir / "status.json", status)
        active = _read_json(attacker_dir / "active-command.json")
        active["start_time"] = st.process_start_time(victim_command)
        _write_json(attacker_dir / "active-command.json", active)
        brief = _read_json(attacker_dir / "brief.json")
        brief["run_id"] = attacker_id
        _write_json(attacker_dir / "brief.json", brief)

        rc, out, raw, err = run_cli(
            ["run", "cancel", attacker_id, "--runs-dir", str(attacker_runs)],
            env=env,
        )

        assert rc == 0, (rc, raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        time.sleep(0.2)
        assert st.pid_alive(victim_worker), "copy cancel killed victim worker"
        assert st.pid_alive(victim_command), "copy cancel killed victim command"
        assert (victim_dir / "status.json").read_bytes() == victim_status_before
        assert (victim_dir / "events.jsonl").read_bytes() == victim_events_before
        assert victim_id != attacker_id
    finally:
        _force_kill(victim_worker)
        _force_kill(victim_command)


def test_cancel_symlink_status_to_victim_leaves_victim_alive(tmp_path, repo):
    victim_runs = tmp_path / "victim-runs"
    _, env, victim_dir, victim_worker, victim_command = _start_live_run(
        tmp_path, repo, runs_dir=victim_runs, name="m2-symlink-victim"
    )
    attacker_runs = tmp_path / "attacker-runs"
    attacker_id = "r-m2-symlink-attacker"
    attacker_dir = attacker_runs / attacker_id
    victim_status_before = (victim_dir / "status.json").read_bytes()
    try:
        shutil.copytree(victim_dir, attacker_dir)
        os.unlink(attacker_dir / "status.json")
        os.symlink(victim_dir / "status.json", attacker_dir / "status.json")
        brief = _read_json(attacker_dir / "brief.json")
        brief["run_id"] = attacker_id
        _write_json(attacker_dir / "brief.json", brief)

        run_cli(
            ["run", "cancel", attacker_id, "--runs-dir", str(attacker_runs)],
            env=env,
        )
        time.sleep(0.2)
        assert st.pid_alive(victim_worker), "symlink status cancel killed victim worker"
        assert st.pid_alive(victim_command), "symlink status cancel killed victim command"
        assert (victim_dir / "status.json").read_bytes() == victim_status_before
    finally:
        _force_kill(victim_worker)
        _force_kill(victim_command)

@pytest.mark.parametrize("start_mode", ["correct", "missing"])
def test_status_wall_recovery_forged_pid_leaves_stranger_alive(
    tmp_path, repo, start_mode
):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path,
        repo,
        runs_dir=runs_dir,
        name=f"m2-recovery-wall-{start_mode}",
        wall_minutes="60",
    )
    stranger: subprocess.Popen | None = None
    stranger_child: int | None = None
    try:
        stranger, stranger_child = _spawn_stranger_group()
        status = _read_json(run_dir / "status.json")
        old = time.time() - 120
        status.update(
            state="running",
            pid=stranger.pid,
            started_at=old,
            worker_started_at=old,
            wall_limit_s=1,
            launch_state="started",
            worker_started=True,
        )
        for key in ("pid_start_time", "pid_start_ticks", "process_start_time"):
            status.pop(key, None)
        if start_mode == "correct":
            status["pid_start_time"] = st.process_start_time(stranger.pid)
        _write_json(run_dir / "status.json", status)

        rc, out, raw, err = run_cli(
            ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=env
        )

        assert rc == 1, (rc, raw, err)
        assert out is not None and out.get("reason") == "wall_limit", out
        time.sleep(0.2)
        assert stranger.poll() is None, "status wall recovery killed forged pid"
        assert st.pid_alive(stranger_child), "status wall recovery killed stranger child"
        assert not st.pid_alive(worker_pid), "status wall recovery left own worker alive"
        assert not st.pid_alive(command_pid), "status wall recovery left own command alive"
    finally:
        _stop_stranger(stranger, stranger_child)
        _force_kill(worker_pid)
        _force_kill(command_pid)
