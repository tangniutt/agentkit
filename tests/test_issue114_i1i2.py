"""Regression tests for #114 items I1 (launch timeout) and I2 (pgid identity).

I1: a run whose worker never starts must not remain ``running/starting``
forever.  The guardian must enforce a bounded launch wait without requiring
any ``run status``/recovery read, and the earlier of the launch timeout and
the wall limit must win.

I2: process-group kill authority must require identity verified as this run's.
Forged/reused pgids must never be killpg'd, while an unverifiable pid that is
the caller's own direct child must still be terminated and reaped (waitpid)
rather than left as an orphan/zombie.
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

from conftest import base_env, run_cli, start_with_stub
from agentkit import runner
from agentkit import store as st


REPO_ROOT = Path(__file__).resolve().parent.parent
TERMINAL_FACT = runner.TERMINAL_FACT_NAME


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _wait_for(predicate, timeout: float = 10.0, interval: float = 0.05):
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


def _poll_terminal_fact(run_dir: Path, timeout: float = 6.0) -> dict:
    """Read only the guardian/worker-owned terminal record; never run status."""
    path = run_dir / TERMINAL_FACT
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError) as exc:
            last = repr(exc)
        time.sleep(0.02)
    raise AssertionError(f"no terminal fact in {run_dir} within {timeout}s; last={last!r}")


def _spawn_stranger_group() -> tuple[subprocess.Popen, int]:
    """Spawn an unrelated session leader plus a same-group sleep child."""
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


def _make_synthetic_running(
    runs_dir: Path,
    run_id: str,
    *,
    pid: int | None,
    pid_start_time: object = None,
    wall_limit_s: int = 60,
    started_at: float | None = None,
    launch_state: str = "started",
    worker_started: bool = True,
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    started = now if started_at is None else started_at
    status: dict = {
        "run_id": run_id,
        "state": "running",
        "reason": None,
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": wall_limit_s,
        "pid": pid,
        "pid_start_time": pid_start_time,
        "started_at": started,
        "worker_started_at": started if worker_started else None,
        "launch_state": launch_state,
        "worker_started": worker_started,
        "last_step_at": None,
    }
    _write_json(run_dir / "status.json", status)
    _write_json(
        run_dir / "brief.json",
        {
            "run_id": run_id,
            "repo": str(runs_dir),
            "task": "synthetic issue114 i1/i2",
            "wall_minutes": max(wall_limit_s / 60.0, 0.001),
            "wall_limit_s": wall_limit_s,
        },
    )
    return run_dir


def _spawn_guardian(
    runs_dir: Path, run_id: str, *, wall_s: int, started_at: float
) -> subprocess.Popen:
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
            repr(started_at),
        ],
        cwd=str(REPO_ROOT),
        env=base_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _stop_guardian(proc: subprocess.Popen | None) -> None:
    if proc is not None and proc.poll() is None:
        _force_kill(proc.pid)
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass


# ---------------------------------------------------------------------------
# I1: bounded launch wait
# ---------------------------------------------------------------------------


def test_i1_guardian_launch_stuck_in_starting_times_out_without_status_read(tmp_path):
    """Launch timeout must publish a terminal fact with no status read."""
    runs_dir = tmp_path / "runs"
    rid = "r-i1-launch-timeout"
    started = time.time() - 30.0
    run_dir = _make_synthetic_running(
        runs_dir,
        rid,
        pid=None,
        pid_start_time=None,
        wall_limit_s=3600,
        started_at=started,
        launch_state="starting",
        worker_started=False,
    )
    guardian = _spawn_guardian(runs_dir, rid, wall_s=3600, started_at=started)
    try:
        fact = _poll_terminal_fact(run_dir, timeout=5.0)
        assert fact.get("state") == "failed", fact
        assert runner.is_contract_reason(fact.get("reason")), fact
        detail = fact.get("detail") or (fact.get("status") or {}).get("detail", "")
        assert "launch" in str(detail).lower(), fact
        assert guardian.wait(timeout=5) == 0
    finally:
        _stop_guardian(guardian)


@pytest.mark.parametrize(
    "wall_s,age_s,expected_reason",
    [
        (1, 2.0, "wall_limit"),  # wall is earlier than the launch timeout
        (3600, 30.0, None),  # launch timeout is earlier than the wall
    ],
)
def test_i1_guardian_pending_launch_uses_earlier_bound(
    tmp_path, wall_s, age_s, expected_reason
):
    runs_dir = tmp_path / "runs"
    rid = f"r-i1-bound-{wall_s}"
    started = time.time() - age_s
    run_dir = _make_synthetic_running(
        runs_dir,
        rid,
        pid=None,
        pid_start_time=None,
        wall_limit_s=wall_s,
        started_at=started,
        launch_state="starting",
        worker_started=False,
    )
    guardian = _spawn_guardian(runs_dir, rid, wall_s=wall_s, started_at=started)
    try:
        fact = _poll_terminal_fact(run_dir, timeout=5.0)
        assert fact.get("state") == "failed", fact
        assert runner.is_contract_reason(fact.get("reason")), fact
        if expected_reason is not None:
            assert fact.get("reason") == expected_reason, fact
        else:
            assert fact.get("reason") != "wall_limit", fact
        assert guardian.wait(timeout=5) == 0
    finally:
        _stop_guardian(guardian)


def test_i1_normal_fast_start_control(tmp_path, repo):
    """A normal fast start still completes without a false launch failure."""
    run_id, runs_dir, _env = start_with_stub(
        tmp_path,
        repo,
        ["printf 'control-ok\n' >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    fact = _poll_terminal_fact(runs_dir / run_id, timeout=30.0)
    assert fact.get("state") == "done", fact
    detail = fact.get("detail") or (fact.get("status") or {}).get("detail", "")
    assert "launch" not in str(detail).lower(), fact


# ---------------------------------------------------------------------------
# I2: pgid identity on kill paths
# ---------------------------------------------------------------------------


def test_i2_cancel_forged_stranger_pgid_survives_and_run_terminal(tmp_path):
    """Forged status pgid (stranger session) must not be killed by cancel."""
    runs_dir = tmp_path / "runs"
    stranger, stranger_child = _spawn_stranger_group()
    try:
        rid = "r-i2-cancel-forged"
        run_dir = _make_synthetic_running(
            runs_dir,
            rid,
            pid=stranger.pid,
            pid_start_time=st.process_start_time(stranger.pid),
            wall_limit_s=60,
            started_at=time.time(),
        )
        rc, out, raw, err = run_cli(
            ["run", "cancel", rid, "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc == 0, (rc, raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        assert _poll_terminal_fact(run_dir, timeout=3.0).get("state") == "failed"
        time.sleep(0.2)
        assert stranger.poll() is None, "cancel killed a forged stranger group leader"
        assert st.pid_alive(stranger_child), "cancel killed a forged stranger group member"
    finally:
        _stop_stranger(stranger, stranger_child)


def test_i2_guardian_wall_forged_stranger_pgid_survives_and_terminal(tmp_path):
    """Forged status pgid must not be killed by the guardian wall path."""
    runs_dir = tmp_path / "runs"
    stranger, stranger_child = _spawn_stranger_group()
    guardian: subprocess.Popen | None = None
    try:
        rid = "r-i2-wall-forged"
        started = time.time() - 10.0
        run_dir = _make_synthetic_running(
            runs_dir,
            rid,
            pid=stranger.pid,
            pid_start_time=st.process_start_time(stranger.pid),
            wall_limit_s=1,
            started_at=started,
        )
        guardian = _spawn_guardian(runs_dir, rid, wall_s=1, started_at=started)
        fact = _poll_terminal_fact(run_dir, timeout=5.0)
        assert fact.get("state") == "failed", fact
        assert fact.get("reason") == "wall_limit", fact
        time.sleep(0.2)
        assert stranger.poll() is None, "guardian wall killed a forged stranger leader"
        assert st.pid_alive(stranger_child), "guardian wall killed a forged stranger member"
    finally:
        _stop_guardian(guardian)
        _stop_stranger(stranger, stranger_child)


def test_i2_mismatched_start_identity_not_killpg_and_run_terminal(tmp_path):
    """A start-time mismatch must refuse killpg yet cancel still terminalizes."""
    runs_dir = tmp_path / "runs"
    rid = "r-i2-mismatch"
    run_dir = _make_synthetic_running(
        runs_dir,
        rid,
        pid=None,
        wall_limit_s=60,
        started_at=time.time() - 5.0,
    )
    # A process that is provably tied to the run directory via an inherited fd
    # but whose recorded start time does not match the live incarnation.
    shared = run_dir / "shared-identity"
    shared.write_text("x", encoding="utf-8")
    fd = os.open(shared, os.O_RDONLY)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        pass_fds=(fd,),
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os.close(fd)
    try:
        actual = st.process_start_time(proc.pid)
        assert actual is not None
        recorded = actual + 50_000
        status = _read_json(run_dir / "status.json")
        status.update(pid=proc.pid, pid_start_time=recorded)
        _write_json(run_dir / "status.json", status)

        rc, out, raw, err = run_cli(
            ["run", "cancel", rid, "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc == 0, (rc, raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        assert _poll_terminal_fact(run_dir, timeout=3.0).get("state") == "failed"
        time.sleep(0.2)
        assert proc.poll() is None, "mismatched-start pid was killed via killpg"
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass


def test_i2_unverified_direct_child_not_killpg_and_reaped(tmp_path, monkeypatch):
    """Unverifiable identity: no killpg, but our direct child is reaped."""
    calls: list[tuple[int, int]] = []
    real_killpg = os.killpg

    def spy_killpg(pgid, sig):
        calls.append((pgid, sig))
        return real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", spy_killpg)
    monkeypatch.setattr(st, "process_start_time", lambda _pid: None)

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pid = proc.pid
    try:
        assert runner._kill_worker(pid, 123456) is True
        assert calls == [], f"unverified direct child was killpg'd: {calls!r}"
        _wait_for(lambda: not Path(f"/proc/{pid}").exists(), timeout=2.0)
    finally:
        if Path(f"/proc/{pid}").exists():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            pass


def test_i2_command_timeout_unverified_does_not_killpg_and_reaps_child(
    tmp_path, monkeypatch
):
    """A timed-out command with unverifiable identity must not call killpg."""
    calls: list[tuple[int, int]] = []
    real_killpg = os.killpg

    def spy_killpg(pgid, sig):
        calls.append((pgid, sig))
        return real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", spy_killpg)
    monkeypatch.setattr(st, "process_start_time", lambda _pid: None)
    monkeypatch.setattr(
        st, "sandbox_command", lambda raw, *a, **kw: list(raw)
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    pidfile = tmp_path / "child.pid"
    command = f"echo $$ > {pidfile}; exec sleep 30"
    with pytest.raises(subprocess.TimeoutExpired):
        runner._run_command_reaping(
            command,
            str(tmp_path),
            base_env(),
            timeout=0.2,
            run_dir=str(run_dir),
        )
    assert calls == [], f"unverified command group was killpg'd: {calls!r}"
    pid = int(pidfile.read_text(encoding="utf-8").strip())
    _wait_for(lambda: not Path(f"/proc/{pid}").exists(), timeout=2.0)
