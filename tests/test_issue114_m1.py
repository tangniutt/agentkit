"""Regression tests for issue #114 M1 (cross-directory copy kill authority).

A plain ``cp -r`` of a live run directory into another runs dir must not
transplant kill authority.  Cancel through the copy must leave the source
run's live worker and active command alone, and must never mark the source
run terminal.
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


def _terminal_events(run_dir: Path) -> list[dict]:
    out = []
    path = run_dir / "events.jsonl"
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("kind") == "terminal":
            out.append(event)
    return out


def _start_live_run(tmp_path: Path, repo: Path, run_id_seed: str):
    runs_dir = tmp_path / "runs-a"
    stub = write_stub(tmp_path, ["sleep 60"], name=f"{run_id_seed}.json")
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "block in a live command for M1 copy test",
            "--wall-minutes",
            "5",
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
    return runs_dir, run_dir, env, run_id, worker_pid, command_pid


def _copy_run_dir(src: Path, dst_runs: Path) -> Path:
    dst_runs.mkdir(parents=True, exist_ok=True)
    dst = dst_runs / src.name
    # Literal plain cp -r, as described by issue #114 M1.
    subprocess.run(["cp", "-r", str(src), str(dst)], check=True)
    return dst


def _assert_source_untouched(
    run_dir: Path,
    status_before: bytes,
    events_before: bytes,
    worker_pid: int,
    command_pid: int,
    run_id: str,
) -> None:
    time.sleep(0.15)
    assert st.pid_alive(worker_pid), "copy cancel killed source worker"
    assert runner._find_run_worker_pid(run_id, run_dir) == worker_pid
    assert st.pid_alive(command_pid), "copy cancel killed source active command"
    assert (run_dir / "status.json").read_bytes() == status_before, (
        "copy cancel rewrote source status.json"
    )
    assert (run_dir / "events.jsonl").read_bytes() == events_before, (
        "copy cancel appended to source events.jsonl"
    )
    assert _terminal_events(run_dir) == [], "copy cancel terminalised source run"


def test_cancel_copied_live_run_leaves_source_worker_and_command_alive(tmp_path, repo):
    runs_a, run_dir_a, env, run_id, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, "m1-live"
    )
    runs_b = tmp_path / "runs-b"
    status_before = (run_dir_a / "status.json").read_bytes()
    events_before = (run_dir_a / "events.jsonl").read_bytes()
    try:
        copy_dir = _copy_run_dir(run_dir_a, runs_b)
        assert (copy_dir / "status.json").is_file()
        assert (copy_dir / "active-command.json").is_file()

        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_b)], env=env
        )

        assert rc == 0, (rc, raw, err)
        assert out is not None, (raw, err)
        assert out.get("state") == "failed" and out.get("reason") == "cancelled"
        _assert_source_untouched(
            run_dir_a, status_before, events_before, worker_pid, command_pid, run_id
        )
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)


@pytest.mark.parametrize("status_damage", ["missing", "truncated"])
def test_cancel_status_damaged_copy_leaves_source_command_alive(
    tmp_path, repo, status_damage
):
    runs_a, run_dir_a, env, run_id, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, f"m1-damaged-{status_damage}"
    )
    runs_b = tmp_path / "runs-b"
    status_before = (run_dir_a / "status.json").read_bytes()
    events_before = (run_dir_a / "events.jsonl").read_bytes()
    try:
        copy_dir = _copy_run_dir(run_dir_a, runs_b)
        status_copy = copy_dir / "status.json"
        if status_damage == "missing":
            status_copy.unlink()
        else:
            status_copy.write_text('{"state":"running",', encoding="utf-8")
        assert (copy_dir / "active-command.json").is_file()

        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_b)], env=env
        )

        assert out is not None, (rc, raw, err)
        _assert_source_untouched(
            run_dir_a, status_before, events_before, worker_pid, command_pid, run_id
        )
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)


def _make_reattack_copy(src: Path, dst_runs: Path, mode: str) -> Path:
    dst_runs.mkdir(parents=True, exist_ok=True)
    dst = dst_runs / src.name
    if mode in ("hardlink", "symlink-files"):
        subprocess.run(["cp", "-r", str(src), str(dst)], check=True)
        for name in ("status.json", "active-command.json", "holder.json"):
            source = src / name
            if not source.is_file():
                continue
            target = dst / name
            target.unlink()
            if mode == "hardlink":
                os.link(source, target)
            else:
                os.symlink(source, target)
    elif mode == "symlink-dir":
        os.symlink(src, dst)
    elif mode == "edited-run-id":
        subprocess.run(["cp", "-r", str(src), str(dst)], check=True)
        status = _read_json(dst / "status.json")
        status["run_id"] = status.get("run_id", "") + "-edited"
        _write_json(dst / "status.json", status)
    else:  # pragma: no cover - defensive test helper
        raise AssertionError(mode)
    return dst


@pytest.mark.parametrize(
    "copy_mode", ["hardlink", "symlink-files", "symlink-dir", "edited-run-id"]
)
def test_cancel_reattack_copy_variants_leave_source_alive(
    tmp_path, repo, copy_mode
):
    runs_a, run_dir_a, env, run_id, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, f"m1-reattack-{copy_mode}"
    )
    runs_b = tmp_path / "runs-b"
    status_before = (run_dir_a / "status.json").read_bytes()
    events_before = (run_dir_a / "events.jsonl").read_bytes()
    try:
        _make_reattack_copy(run_dir_a, runs_b, copy_mode)

        run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_b)], env=env
        )

        _assert_source_untouched(
            run_dir_a, status_before, events_before, worker_pid, command_pid, run_id
        )
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)
