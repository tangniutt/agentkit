"""Regression tests for GitHub issue #65 (after #60-#64).

Covers the critical process-supervision regressions, dashboard bind hosts,
api-key-fd input validation, best-of numeric validation, status truncation,
run-id validation, retry commands without jq, and the nohup policy.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import (
    NEXT,
    VENDOR,
    base_env,
    make_repo,
    run_cli,
    start_with_stub,
    wait_terminal,
    write_stub,
)

FAKE_KEY = "sk-test-FAKE-issue65-0123456789abcdef"


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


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


def _pid_alive(pid: int | None) -> bool:
    from agentkit import store as st

    return st.pid_alive(pid)


def _find_worker_pids(run_id: str) -> list[int]:
    """Return live processes whose argv is our worker for *run_id*."""
    found: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for name in entries:
        if not name.isdigit():
            continue
        try:
            raw = Path(f"/proc/{name}/cmdline").read_bytes()
        except OSError:
            continue
        args = [p.decode("utf-8", errors="replace") for p in raw.split(b"\0") if p]
        if "--worker" not in args or "--run-id" not in args:
            continue
        try:
            rid = args[args.index("--run-id") + 1]
        except (ValueError, IndexError):
            continue
        if rid == run_id:
            found.append(int(name))
    return found


def _session_leader_with_same_group_child(tmp_path: Path):
    """Start a session leader that forks a same-pgid child and then exits."""
    child_pid_file = tmp_path / "same_group_child.pid"
    code = (
        "import os, pathlib, time\n"
        f"p = pathlib.Path({str(child_pid_file)!r})\n"
        "r, w = os.pipe()\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    os.close(r)\n"
        "    os.write(w, b'x')\n"
        "    os.close(w)\n"
        "    p.write_text(str(os.getpid()))\n"
        "    time.sleep(60)\n"
        "    os._exit(0)\n"
        "os.close(w)\n"
        "os.read(r, 1)\n"
        "os.close(r)\n"
        "os._exit(0)\n"
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", code],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    from agentkit import store as st

    start_time = st.process_start_time(leader.pid)
    leader.wait(timeout=5)
    child_pid = _wait_for(
        lambda: int(child_pid_file.read_text()) if child_pid_file.is_file() else None,
        timeout=5,
    )
    assert st.pid_alive(child_pid), "same-group child did not stay alive"
    return leader.pid, start_time, child_pid


def _synthetic_running(
    runs_dir: Path,
    run_id: str,
    *,
    pid: int,
    pid_start_time: object = ...,
    started_at: float | None = None,
    wall_limit_s: int = 60,
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    status = {
        "run_id": run_id,
        "state": "running",
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": wall_limit_s,
        "reason": None,
        "pid": pid,
        "started_at": time.time() if started_at is None else started_at,
        "last_step_at": None,
    }
    if pid_start_time is not ...:
        status["pid_start_time"] = pid_start_time
    _write_json(run_dir / "status.json", status)
    _write_json(
        run_dir / "brief.json",
        {"run_id": run_id, "repo": str(run_dir), "task": "synthetic", "wall_minutes": 1},
    )
    return run_dir


# ---------------------------------------------------------------------------
# 1. Dead worker: clean up surviving same-process-group children
# ---------------------------------------------------------------------------


def test_cancel_reaps_same_pgid_child_after_worker_death(tmp_path):
    from agentkit import store as st

    runs_dir = tmp_path / "runs"
    leader_pid, start_time, child_pid = _session_leader_with_same_group_child(tmp_path)
    try:
        assert not st.pid_alive(leader_pid)
        _synthetic_running(
            runs_dir,
            "r-pg-cancel",
            pid=leader_pid,
            pid_start_time=start_time,
        )
        rc, out, raw, err = run_cli(
            ["run", "cancel", "r-pg-cancel", "--runs-dir", str(runs_dir)],
            env=base_env(),
        )
        assert rc == 0, (raw, err)
        assert out["state"] == "failed" and out["reason"] == "cancelled"
        _wait_for(lambda: not st.pid_alive(child_pid), timeout=5)
        assert not st.pid_alive(child_pid), "same-pgid child survived cancel"
    finally:
        try:
            if _pid_alive(child_pid):
                os.kill(child_pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            st.kill_process_group(leader_pid)
        except Exception:
            pass


def test_wall_recovery_reaps_same_pgid_child_after_worker_death(tmp_path):
    from agentkit import store as st

    runs_dir = tmp_path / "runs"
    leader_pid, start_time, child_pid = _session_leader_with_same_group_child(tmp_path)
    try:
        _synthetic_running(
            runs_dir,
            "r-pg-wall",
            pid=leader_pid,
            pid_start_time=start_time,
            started_at=time.time() - 120,
            wall_limit_s=1,
        )
        rc, out, raw, err = run_cli(
            ["run", "status", "r-pg-wall", "--runs-dir", str(runs_dir)],
            env=base_env(),
        )
        assert rc == 1, (raw, err)
        assert out["state"] == "failed" and out["reason"] == "wall_limit"
        _wait_for(lambda: not st.pid_alive(child_pid), timeout=5)
        assert not st.pid_alive(child_pid), "same-pgid child survived wall recovery"
    finally:
        try:
            if _pid_alive(child_pid):
                os.kill(child_pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            st.kill_process_group(leader_pid)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 2. Dashboard non-loopback bind accepts real machine IPs / --allow-host
# ---------------------------------------------------------------------------


def _non_loopback_ipv4(value: object) -> str | None:
    """Return a compressed non-loopback IPv4 literal, or None."""
    try:
        ip = ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return None
    if ip.version == 4 and not ip.is_loopback:
        return ip.compressed
    return None


def _machine_ipv4() -> str | None:
    """Best-effort machine IPv4; never let unresolvable hostnames crash tests.

    Hostname resolution can raise ``socket.gaierror`` (an ``OSError``) on
    containers whose hostname is absent from DNS / /etc/hosts.  Fall through to
    the UDP route probe; if that also fails or only yields loopback, return
    ``None`` so callers exercise the explicit ``--allow-host`` path instead of
    silently skipping it.
    """
    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = ""
    if hostname:
        try:
            infos = socket.getaddrinfo(hostname, None)
        except OSError:
            infos = []
        for info in infos:
            candidate = _non_loopback_ipv4(info[4][0])
            if candidate is not None:
                return candidate

    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("192.0.2.1", 9))
        candidate = _non_loopback_ipv4(sock.getsockname()[0])
        if candidate is not None:
            return candidate
    except OSError:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    return None


def _start_dashboard(runs_dir: Path, *extra: str):
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agentkit",
            "dashboard",
            "--runs-dir",
            str(runs_dir),
            "--serve",
            "--port",
            "0",
            *extra,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=base_env(),
    )
    ready, _, _ = select.select([proc.stderr], [], [], 10)
    if not ready:
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError("dashboard did not announce its port")
    line = proc.stderr.readline().strip()
    info = json.loads(line)
    return proc, int(info["port"])


def _stop_dashboard(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _get_with_host(port: int, host: str) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/api/state", headers={"Host": f"{host}:{port}"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        return resp.status, body
    finally:
        conn.close()


def test_dashboard_wildcard_bind_allows_machine_ip_and_explicit_host(tmp_path):
    runs_dir = tmp_path / "runs"
    _write_json(
        runs_dir / "r-dash" / "status.json",
        {"run_id": "r-dash", "state": "done", "reason": None, "step": 1, "elapsed_s": 1},
    )
    machine_ip = _machine_ipv4()
    proc, port = _start_dashboard(
        runs_dir, "--host", "0.0.0.0", "--allow-host", "dashboard.example"
    )
    try:
        if machine_ip is not None:
            status, body = _get_with_host(port, machine_ip)
            assert status == 200 and "r-dash" in body, (status, body)
        else:
            # No interface IP could be determined; wildcard bind still must not
            # accept an unrelated non-loopback Host.
            status, _ = _get_with_host(port, "192.0.2.1")
            assert status == 403
        status, _ = _get_with_host(port, "localhost")
        assert status == 200
        # Explicit --allow-host remains exercised even when machine IP is unknown.
        status, _ = _get_with_host(port, "dashboard.example")
        assert status == 200
        status, _ = _get_with_host(port, "evil.example")
        assert status == 403
    finally:
        _stop_dashboard(proc)


def test_dashboard_loopback_bind_stays_strict(tmp_path):
    runs_dir = tmp_path / "runs"
    _write_json(
        runs_dir / "r-dash" / "status.json",
        {"run_id": "r-dash", "state": "done", "reason": None, "step": 1, "elapsed_s": 1},
    )
    machine_ip = _machine_ipv4()
    # If no machine IP could be determined, still probe a fixed non-loopback
    # literal: a loopback bind must reject it too.
    bad_ips = [machine_ip] if machine_ip is not None else ["192.0.2.1"]
    proc, port = _start_dashboard(runs_dir, "--host", "127.0.0.1")
    try:
        status, _ = _get_with_host(port, "localhost")
        assert status == 200
        for bad_host in (*bad_ips, "evil.example"):
            status, body = _get_with_host(port, bad_host)
            assert status == 403, (bad_host, status, body)
            assert "r-dash" not in body
    finally:
        _stop_dashboard(proc)


# ---------------------------------------------------------------------------
# 3. Manager SIGKILL at worker spawn: guardian exists, key durable, no duplicate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["immediate", "after_worker_pid"])
def test_kill_manager_at_worker_spawn_no_orphan_and_rerun_no_duplicate(
    tmp_path, repo, mode
):
    from agentkit import store as st

    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, ["sleep 60"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    key = f"k65-spawn-{mode}"
    driver = (
        "import json, os, signal, sys, time\n"
        f"sys.path.insert(0, {str(NEXT)!r})\n"
        f"sys.path.insert(0, {str(VENDOR)!r})\n"
        "from agentkit import runner\n"
        "orig = runner._spawn_worker\n"
        f"wait_pid = {mode == 'after_worker_pid'!r}\n"
        "def spawn(store, run_id, **kw):\n"
        "    proc = orig(store, run_id, **kw)\n"
        "    if wait_pid:\n"
        "        path = store.run_dir(run_id) / 'status.json'\n"
        "        deadline = time.time() + 5\n"
        "        while time.time() < deadline:\n"
        "            try:\n"
        "                data = json.loads(path.read_text())\n"
        "                if data.get('pid'):\n"
        "                    break\n"
        "            except Exception:\n"
        "                pass\n"
        "            time.sleep(0.01)\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        "    return proc\n"
        "runner._spawn_worker = spawn\n"
        "from agentkit import cli\n"
        "raise SystemExit(cli.main(sys.argv[1:]))\n"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            driver,
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "make change",
            "--key",
            key,
            "--wall-minutes",
            "0.05",
            "--runs-dir",
            str(runs_dir),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stderr)

    run_id = _wait_for(
        lambda: (json.loads((runs_dir / "keys.json").read_text()) or {}).get(key)
        if (runs_dir / "keys.json").is_file()
        else None,
        timeout=10,
    )
    assert isinstance(run_id, str) and run_id

    def _terminal():
        try:
            status = json.loads((runs_dir / run_id / "status.json").read_text())
        except Exception:
            return None
        return status if status.get("state") in ("done", "failed") else None

    final = _wait_for(_terminal, timeout=15)
    assert final["reason"] == "wall_limit", final
    pid = final.get("pid")
    assert isinstance(pid, int)
    _wait_for(lambda: not st.pid_alive(pid), timeout=5)
    assert not st.pid_alive(pid), "worker survived guardian wall kill"
    _wait_for(lambda: not _find_worker_pids(run_id), timeout=5)
    assert not _find_worker_pids(run_id), "worker orphan survived killed manager"

    # Same-key rerun must return the existing run and spawn no second worker.
    rc, rerun, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "make change",
            "--key",
            key,
            "--wall-minutes",
            "0.05",
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0, (raw, err)
    assert rerun["run_id"] == run_id
    time.sleep(0.3)
    assert not _find_worker_pids(run_id)
    run_dirs = [
        p
        for p in runs_dir.iterdir()
        if p.is_dir() and p.name != "worktrees" and (p / "status.json").is_file()
    ]
    assert [p.name for p in run_dirs] == [run_id]


# ---------------------------------------------------------------------------
# 4. Status >800 chars: truncate other fields, never the executable next
# ---------------------------------------------------------------------------


def test_status_line_over_800_keeps_full_next_command(tmp_path):
    runs_dir = tmp_path / ("d" * 220) / "runs"
    run_id = "r-long-status"
    long_reason = "r" * 600
    _write_json(
        runs_dir / run_id / "status.json",
        {
            "run_id": run_id,
            "state": "failed",
            "reason": long_reason,
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
        },
    )
    rc, out, raw, err = run_cli(
        ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 1, (raw, err)
    line = raw.strip()
    assert len(line) <= 800, len(line)
    expected_next = f"agentkit run result {run_id} --runs-dir {runs_dir}"
    assert out["next"] == expected_next
    assert "--runs-dir" in out["next"]
    assert out["next"].endswith(str(runs_dir))
    # Issue #99: unknown non-enum reasons normalize to crash and retain the
    # original value in detail (which remains a bounded free-text field).
    assert out["reason"] == "crash"
    assert out["reason"] != long_reason and len(out["reason"]) < len(long_reason)
    assert set(out) == {
        "run_id",
        "state",
        "step",
        "elapsed_s",
        "wall_limit_s",
        "reason",
        "next",
        "detail",
    }
    assert out["detail"].startswith(long_reason[:100])


# ---------------------------------------------------------------------------
# 5. supervise --api-key-fd input validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["1", "0", "2", "-1", "9999999999999999999999999999999999999999999999"],
)
def test_supervise_bad_api_key_fd_is_usage_error(tmp_path, value):
    runs_dir = tmp_path / "runs"
    rc, out, raw, err = run_cli(
        [
            "supervise",
            "--once",
            "--runs-dir",
            str(runs_dir),
            "--api-key-fd",
            value,
        ],
        env=base_env(),
    )
    assert rc == 2, (value, rc, raw, err)
    assert out is not None and out.get("reason") == "env_error" and out.get("next")
    assert len(raw.strip().splitlines()) == 1
    assert "Traceback" not in err


def test_supervise_accepts_valid_inherited_pipe_fd(tmp_path):
    runs_dir = tmp_path / "runs"
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, FAKE_KEY.encode("utf-8"))
    finally:
        os.close(write_fd)
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentkit",
                "supervise",
                "--once",
                "--runs-dir",
                str(runs_dir),
                "--api-key-fd",
                str(read_fd),
            ],
            pass_fds=(read_fd,),
            capture_output=True,
            text=True,
            env=base_env(),
            timeout=15,
        )
    finally:
        try:
            os.close(read_fd)
        except OSError:
            pass
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert len(proc.stdout.strip().splitlines()) == 1
    assert json.loads(proc.stdout)["ok"] is True
    assert FAKE_KEY not in proc.stdout and FAKE_KEY not in proc.stderr


# ---------------------------------------------------------------------------
# 6. bestof numeric validation before any run starts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "option,value",
    [
        ("--poll-seconds", "nan"),
        ("--poll-seconds", "inf"),
        ("--poll-seconds", "-inf"),
        ("--poll-seconds", "1e999"),
        ("--poll-seconds", "0"),
        ("--poll-seconds", "-1"),
        ("--wall-minutes", "nan"),
        ("--wall-minutes", "inf"),
        ("--wall-minutes", "1e999"),
        ("--wall-minutes", "1e308"),
        ("--wall-minutes", "0"),
    ],
)
def test_bestof_nonfinite_numeric_rejected_before_start(tmp_path, repo, option, value):
    runs_dir = tmp_path / "runs"
    proc = subprocess.run(
        [
            sys.executable,
            str(NEXT / "examples" / "bestof.py"),
            "--repo",
            str(repo),
            "--task",
            "t",
            "--n",
            "1",
            "--check",
            "true",
            "--runs-dir",
            str(runs_dir),
            option,
            value,
        ],
        capture_output=True,
        text=True,
        env=base_env(),
        cwd=str(NEXT),
        timeout=15,
    )
    assert proc.returncode == 2, (option, value, proc.returncode, proc.stdout, proc.stderr)
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1, proc.stdout
    out = json.loads(lines[0])
    assert out.get("reason") == "env_error" and out.get("next")
    assert "Traceback" not in proc.stderr
    assert not runs_dir.exists(), "validation happened after starting a run"


# ---------------------------------------------------------------------------
# 7a. nohup/background process policy: killed at command end and cancel
# ---------------------------------------------------------------------------


def test_nohup_background_process_is_killed_at_command_end(tmp_path, repo):
    bg_file = tmp_path / "bg.pid"
    cmd = f"nohup sleep 30 >/dev/null 2>&1 & echo $! > {shlex.quote(str(bg_file))}"
    run_id, runs_dir, env = start_with_stub(
        tmp_path, repo, [cmd, "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
    )
    try:
        wait_terminal(runs_dir, run_id, env, timeout=20)
        bg_pid = int(bg_file.read_text())
        _wait_for(lambda: not _pid_alive(bg_pid), timeout=5)
        assert not _pid_alive(bg_pid), "nohup child survived command completion"
    finally:
        if bg_file.is_file():
            try:
                os.kill(int(bg_file.read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass


def test_cancel_kills_active_command_session_and_nohup_child(tmp_path, repo):
    bg_file = tmp_path / "bg-cancel.pid"
    cmd = (
        f"nohup sleep 30 >/dev/null 2>&1 & echo $! > {shlex.quote(str(bg_file))}; "
        "sleep 30"
    )
    run_id, runs_dir, env = start_with_stub(tmp_path, repo, [cmd])
    bg_pid = None
    try:
        _wait_for(lambda: bg_file.is_file() and bg_file.read_text().strip(), timeout=15)
        bg_pid = int(bg_file.read_text())
        assert _pid_alive(bg_pid)
        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env
        )
        assert rc == 0, (raw, err)
        assert out["state"] == "failed" and out["reason"] == "cancelled"
        _wait_for(lambda: not _pid_alive(bg_pid), timeout=5)
        assert not _pid_alive(bg_pid), "nohup child survived cancel"
    finally:
        if bg_pid:
            try:
                os.kill(bg_pid, signal.SIGKILL)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 7b. Missing worker start time / unreadable /proc still kills the worker
# ---------------------------------------------------------------------------


def test_cancel_and_wall_kill_without_start_time_still_kills_worker(tmp_path):
    from agentkit import store as st

    runs_dir = tmp_path / "runs"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            "--worker",
            "--runs-dir",
            str(runs_dir),
            "--run-id",
            "r-legacy-cancel",
        ],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _synthetic_running(runs_dir, "r-legacy-cancel", pid=proc.pid)
        rc, out, raw, err = run_cli(
            ["run", "cancel", "r-legacy-cancel", "--runs-dir", str(runs_dir)],
            env=base_env(),
        )
        assert rc == 0, (raw, err)
        _wait_for(lambda: not st.pid_alive(proc.pid), timeout=5)
        assert not st.pid_alive(proc.pid), "cancel left a no-start-time worker alive"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    proc2 = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            "--worker",
            "--runs-dir",
            str(runs_dir),
            "--run-id",
            "r-legacy-wall",
        ],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _synthetic_running(
            runs_dir,
            "r-legacy-wall",
            pid=proc2.pid,
            started_at=time.time() - 120,
            wall_limit_s=1,
        )
        rc, out, raw, err = run_cli(
            ["run", "status", "r-legacy-wall", "--runs-dir", str(runs_dir)],
            env=base_env(),
        )
        assert rc == 1, (raw, err)
        assert out["reason"] == "wall_limit"
        _wait_for(lambda: not st.pid_alive(proc2.pid), timeout=5)
        assert not st.pid_alive(proc2.pid), "wall recovery left a no-start-time worker alive"
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait(timeout=5)


def test_kill_worker_still_works_when_proc_start_time_unreadable(tmp_path, monkeypatch):
    from agentkit import runner
    from agentkit import store as st

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        monkeypatch.setattr(st, "process_start_time", lambda _pid: None)
        assert runner._kill_worker(proc.pid, 123456) is True
        _wait_for(lambda: not _pid_alive(proc.pid), timeout=5)
        assert not _pid_alive(proc.pid)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# 7c. AGENTKIT_RUNS_DIR + explicit default --runs-dir keeps the flag in next
# ---------------------------------------------------------------------------


def test_next_keeps_explicit_default_runs_dir_when_env_differs(tmp_path):
    home = tmp_path / "home"
    explicit = home / ".agentkit" / "runs"
    env_dir = tmp_path / "env-runs"
    run_id = "r-dirflag"
    _write_json(
        explicit / run_id / "status.json",
        {
            "run_id": run_id,
            "state": "failed",
            "reason": "crash",
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
        },
    )
    _write_json(
        explicit / run_id / "brief.json",
        {
            "run_id": run_id,
            "repo": str(tmp_path),
            "task": "t",
            "base": "HEAD",
            "wall_minutes": 1,
        },
    )
    env = base_env({"HOME": str(home), "AGENTKIT_RUNS_DIR": str(env_dir)})
    rc, out, raw, err = run_cli(
        ["run", "status", run_id, "--runs-dir", str(explicit)], env=env
    )
    assert rc == 1, (raw, err)
    tokens = shlex.split(out["next"])
    assert tokens[:3] == ["agentkit", "run", "result"]
    idx = tokens.index("--runs-dir")
    assert Path(tokens[idx + 1]).resolve() == explicit.resolve()
    # And the emitted next command is directly executable with the same env:
    # without the flag it would look in AGENTKIT_RUNS_DIR instead.
    rc2, out2, raw2, err2 = run_cli(tokens[1:], env=env)
    assert rc2 == 1, (raw2, err2)
    assert out2["run_id"] == run_id and out2["reason"] == "crash"
    # Failed result's retry next must also preserve the explicit runs dir.
    assert Path(shlex.split(out2["next"])[shlex.split(out2["next"]).index("--runs-dir") + 1]).resolve() == explicit.resolve()


# ---------------------------------------------------------------------------
# 7d. Run id format validation (no path traversal across runs dirs)
# ---------------------------------------------------------------------------


def test_run_commands_reject_path_traversal_run_ids(tmp_path):
    runs_dir = tmp_path / "runs"
    outside_run = runs_dir / "other" / "secret"
    _write_json(
        outside_run / "status.json",
        {
            "run_id": "secret",
            "state": "running",
            "reason": None,
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
            "pid": None,
        },
    )
    before = (outside_run / "status.json").read_text(encoding="utf-8")
    bad_ids = ["../other/secret", str(outside_run), "..", "a/b", "a\\b"]
    for cmd in ("status", "result", "cancel"):
        for bad in bad_ids:
            rc, out, raw, err = run_cli(
                ["run", cmd, bad, "--runs-dir", str(runs_dir)], env=base_env()
            )
            assert rc == 2, (cmd, bad, rc, raw, err)
            assert out is not None and out.get("reason") == "env_error" and out.get("next")
            assert len(raw.strip().splitlines()) == 1
            assert "Traceback" not in err
    assert (outside_run / "status.json").read_text(encoding="utf-8") == before

    # A valid-looking id that is a symlink must not escape the runs dir either.
    link = runs_dir / "r-linked"
    os.symlink(outside_run, link)
    rc, out, raw, err = run_cli(
        ["run", "status", "r-linked", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 2, (rc, raw, err)
    assert out is not None and out.get("reason") == "env_error"
    assert (outside_run / "status.json").read_text(encoding="utf-8") == before

    # inbox ack is also a run-id path operation and must reject traversal.
    card = runs_dir / "other" / "secret.json"
    _write_json(card, {"run_id": "secret", "kind": "terminal"})
    rc, out, raw, err = run_cli(
        ["inbox", "ack", "../other/secret", "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert rc == 2, (raw, err)
    assert card.is_file(), "traversal inbox ack removed an out-of-inbox card"


# ---------------------------------------------------------------------------
# 7e. Retry command needs no jq and preserves the task's trailing newline
# ---------------------------------------------------------------------------


def test_failed_retry_command_no_jq_and_preserves_task_newline(tmp_path, repo):
    task = "make the change\n\n"
    stub = write_stub(
        tmp_path,
        ["echo no change", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    runs_dir = tmp_path / "runs"
    rc, started, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            task,
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0, (raw, err)
    run_id = started["run_id"]
    wait_terminal(runs_dir, run_id, env, timeout=20)

    rc, result, raw, err = run_cli(
        ["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 1, (raw, err)
    nxt = result["next"]
    assert "jq" not in nxt
    assert "--task-brief" in nxt
    tokens = shlex.split(nxt)
    assert tokens[:3] == ["agentkit", "run", "start"]

    # Execute the retry next with a PATH that has git but deliberately no jq.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    git_path = shutil.which("git")
    assert git_path, "git is required for this test"
    os.symlink(git_path, fake_bin / "git")
    retry_env = dict(env)
    retry_env["PATH"] = str(fake_bin)
    proc = subprocess.run(
        [sys.executable, "-m", "agentkit", *tokens[1:]],
        capture_output=True,
        text=True,
        env=retry_env,
        cwd=str(NEXT),
        timeout=20,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    retried = json.loads(proc.stdout.strip())
    retry_id = retried["run_id"]
    assert retry_id != run_id
    wait_terminal(runs_dir, retry_id, env, timeout=20)
    retry_brief = json.loads(
        (runs_dir / retry_id / "brief.json").read_text(encoding="utf-8")
    )
    assert retry_brief["task"] == task
