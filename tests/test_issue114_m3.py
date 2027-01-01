"""Regression tests for issue #114 M3 (wall early-trigger via status mtime).

A worker can corrupt or replace ``status.json`` and set its mtime to an old
value (2025-01-01) or hardlink another run's earlier status over it.  The
manager's recovery-on-read path must never adopt that mtime as the run start
and kill a live worker far before its wall limit.

Manager-owned facts (``brief.json`` ``created_at`` and the run dir) bound the
start time.  The far-future and finished-run checks are retained as B3/B1
regressions even though they were already green on HEAD.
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

from conftest import base_env, run_cli, start_with_stub, wait_terminal, write_stub
from agentkit import runner
from agentkit import store as st

OLD_MTIME = 1735689600.0  # 2025-01-01T00:00:00Z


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


def _start_live_run(
    tmp_path: Path,
    repo: Path,
    *,
    runs_dir: Path,
    name: str,
    wall_minutes: str = "2",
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
            f"live worker for M3 {name}",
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


def _status_tick(runs_dir: Path, run_id: str, env: dict):
    return run_cli(
        ["run", "status", run_id, "--runs-dir", str(runs_dir)],
        env=env,
        timeout=30,
    )


def test_corrupt_status_old_mtime_does_not_early_kill_live_worker(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name="m3-corrupt-old-mtime"
    )
    try:
        status_path = run_dir / "status.json"
        status_path.write_text("{", encoding="utf-8")
        os.utime(status_path, (OLD_MTIME, OLD_MTIME))

        # Let the detached guardian take several ticks with the corrupted file.
        time.sleep(1.0)
        assert st.pid_alive(worker_pid), "guardian killed worker from old status mtime"

        for _ in range(3):
            rc, out, raw, err = _status_tick(runs_dir, run_id, env)
            assert st.pid_alive(worker_pid), (
                f"recovery killed live worker early (rc={rc}, out={out}, err={err})"
            )
            assert out is not None, (rc, raw, err)
            elapsed = out.get("elapsed_s")
            assert isinstance(elapsed, int) and 0 <= elapsed < 60, out
            time.sleep(0.25)
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)


@pytest.mark.parametrize(
    "hardlink_mode", ["foreign_run", "same_run_mtime", "same_run_old_start"]
)
def test_hardlinked_status_old_mtime_does_not_early_kill_live_worker(
    tmp_path, repo, hardlink_mode
):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name=f"m3-hardlink-{hardlink_mode}"
    )
    try:
        status_path = run_dir / "status.json"
        candidate = tmp_path / f"earlier-{hardlink_mode}.json"
        if hardlink_mode == "foreign_run":
            _write_json(
                candidate,
                {
                    "run_id": "r-earlier-run",
                    "state": "running",
                    "started_at": OLD_MTIME,
                    "worker_started_at": OLD_MTIME,
                    "wall_limit_s": 120,
                    "launch_state": "started",
                    "worker_started": True,
                },
            )
        elif hardlink_mode == "same_run_mtime":
            # Same run_id and a launch marker but no worker_started_at, so the
            # legacy fallback uses the status file mtime unless rejected.
            payload = _read_json(status_path)
            payload.pop("worker_started_at", None)
            payload.update(
                state="running",
                launch_state="started",
                worker_started=True,
            )
            _write_json(candidate, payload)
        elif hardlink_mode == "same_run_old_start":
            # Same run_id with forged old clock fields in a hardlinked status:
            # a multiply-linked status must not be trusted for start at all.
            payload = _read_json(status_path)
            payload.update(
                state="running",
                started_at=OLD_MTIME,
                worker_started_at=OLD_MTIME,
                launch_state="started",
                worker_started=True,
            )
            _write_json(candidate, payload)
        else:  # pragma: no cover - defensive
            raise AssertionError(hardlink_mode)
        os.utime(candidate, (OLD_MTIME, OLD_MTIME))
        os.unlink(status_path)
        os.link(candidate, status_path)
        assert status_path.stat().st_nlink > 1

        for _ in range(3):
            rc, out, raw, err = _status_tick(runs_dir, run_id, env)
            assert st.pid_alive(worker_pid), (
                f"hardlinked status killed live worker early "
                f"(mode={hardlink_mode}, rc={rc}, out={out})"
            )
            assert out is not None, (rc, raw, err)
            elapsed = out.get("elapsed_s")
            assert isinstance(elapsed, int) and 0 <= elapsed < 60, out
            time.sleep(0.25)
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)


def test_status_mtime_just_before_created_at_is_clamped_to_manager_bound(
    tmp_path, repo
):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name="m3-just-before-bound"
    )
    try:
        brief = _read_json(run_dir / "brief.json")
        created_at = float(brief["created_at"])
        status_path = run_dir / "status.json"
        status_path.write_text("not-json", encoding="utf-8")
        just_before = created_at - 0.05
        os.utime(status_path, (just_before, just_before))

        rc, out, raw, err = _status_tick(runs_dir, run_id, env)
        assert st.pid_alive(worker_pid), f"status read early-killed worker: {out!r}"
        assert out is not None, (rc, raw, err)
        assert 0 <= int(out.get("elapsed_s", 10**9)) < 60, out
        recovered = _read_json(status_path)
        assert float(recovered["started_at"]) >= created_at - 1e-3, recovered
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)


def test_corrupt_status_old_mtime_with_utimed_brief_and_rundir_does_not_kill(
    tmp_path, repo
):
    """Re-attack: the attacker also utimes brief.json, events and the run dir.

    The bound must come from manager-written content (``created_at``), not from
    any of those editable mtimes.
    """
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name="m3-utime-brief-rundir"
    )
    try:
        status_path = run_dir / "status.json"
        status_path.write_text("{", encoding="utf-8")
        for path in (
            status_path,
            run_dir / "brief.json",
            run_dir / "events.jsonl",
            run_dir / ".agentkit-run",
            run_dir,
        ):
            if path.exists():
                os.utime(path, (OLD_MTIME, OLD_MTIME))

        rc, out, raw, err = _status_tick(runs_dir, run_id, env)
        assert st.pid_alive(worker_pid), (
            f"utimed manager files caused early wall kill: out={out!r} err={err!r}"
        )
        assert out is not None, (rc, raw, err)
        assert 0 <= int(out.get("elapsed_s", 10**9)) < 60, out
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)


def test_corrupt_status_old_mtime_after_manager_files_removed_and_dir_utimed(
    tmp_path, repo
):
    """Re-attack: strip manager timestamp content, remove the marker/events,
    and utime every remaining path.  The manager-embedded run-id epoch still
    bounds the start, so the live worker is not early-killed and elapsed stays
    sane.
    """
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name="m3-utime-all-files"
    )
    try:
        brief_path = run_dir / "brief.json"
        events_path = run_dir / "events.jsonl"
        status_path = run_dir / "status.json"
        brief = _read_json(brief_path)
        brief.pop("created_at", None)
        brief.pop("registered_at", None)
        _write_json(brief_path, brief)
        events_path.write_text("", encoding="utf-8")
        (run_dir / ".agentkit-run").unlink(missing_ok=True)
        status_path.write_text("{", encoding="utf-8")
        for path in (status_path, brief_path, events_path, run_dir):
            os.utime(path, (OLD_MTIME, OLD_MTIME))

        for _ in range(2):
            rc, out, raw, err = _status_tick(runs_dir, run_id, env)
            assert st.pid_alive(worker_pid), (
                f"directory/file utimes caused early wall kill: out={out!r} err={err!r}"
            )
            assert out is not None, (rc, raw, err)
            assert 0 <= int(out.get("elapsed_s", 10**9)) < 60, out
            time.sleep(0.25)
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)


def test_far_future_status_mtime_ignored_and_elapsed_sane(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    run_id, env, run_dir, worker_pid, command_pid = _start_live_run(
        tmp_path, repo, runs_dir=runs_dir, name="m3-far-future-mtime"
    )
    try:
        status_path = run_dir / "status.json"
        status_path.write_text("{", encoding="utf-8")
        far_future = time.time() + 10 * 365 * 86400
        os.utime(status_path, (far_future, far_future))

        rc, out, raw, err = _status_tick(runs_dir, run_id, env)
        assert st.pid_alive(worker_pid), f"far-future mtime killed worker: {out!r}"
        assert out is not None, (rc, raw, err)
        assert 0 <= int(out.get("elapsed_s", 10**9)) < 60, out
    finally:
        _force_kill(worker_pid)
        _force_kill(command_pid)


def test_corrupt_status_old_mtime_does_not_rewrite_done_terminal(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path,
        repo,
        [
            "printf 'def add(a, b):\\n    return a + b\\n\\ndef sub(a, b):\\n    return a - b\\n' > app.py",
            "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
    )
    final = wait_terminal(runs_dir, run_id, env, timeout=30)
    assert final.get("state") == "done", final
    run_dir = runs_dir / run_id
    terminal_before = _read_json(run_dir / "status.json")
    status_path = run_dir / "status.json"
    status_path.write_text("{", encoding="utf-8")
    os.utime(status_path, (OLD_MTIME, OLD_MTIME))

    rc, out, raw, err = _status_tick(runs_dir, run_id, env)
    assert out is not None, (rc, raw, err)
    assert out.get("state") == "done", out
    assert out.get("reason") is None, out
    assert 0 <= int(out.get("elapsed_s", 10**9)) < 60, out
    # The authoritative terminal fact / event journal must remain intact.
    assert terminal_before.get("state") == "done"
    assert (run_dir / "events.jsonl").is_file()
