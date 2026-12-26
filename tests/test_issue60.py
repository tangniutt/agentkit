"""Regression tests for GitHub issue #60 — CLI next commands and pid safety.

Four acceptance items:
1. every generated ``next`` command is copy-paste executable (carries
   ``--runs-dir`` for custom run dirs), and retries preserve ``--base``,
   ``--group`` and exact wall minutes (no rounding);
2. pid safety: status records the worker pid + kernel start time, and
   wall-kill/guardian/cancel verify it before SIGKILL (stale/reused pids
   are never signalled);
3. non-finite numeric parameters (nan/inf/overflow) produce one-line JSON
   usage errors, exit 2, no traceback;
4. ``dashboard --serve`` validates the Host header (DNS rebinding blocked).
"""

from __future__ import annotations

import http.client
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import base_env, run_cli, start_with_stub, wait_terminal, write_stub


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not reached before timeout")


def _synthetic_running(
    runs_dir: Path,
    run_id: str,
    *,
    pid: int,
    pid_start_time: object,
    started_at: float,
    wall_limit_s: int,
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        run_dir / "status.json",
        {
            "run_id": run_id,
            "state": "running",
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": wall_limit_s,
            "reason": None,
            "pid": pid,
            "pid_start_time": pid_start_time,
            "started_at": started_at,
            "last_step_at": None,
        },
    )
    _write_json(
        run_dir / "brief.json",
        {"run_id": run_id, "repo": str(run_dir), "task": "synthetic", "wall_minutes": 1},
    )
    return run_dir


def _flag_value(argv: list[str], flag: str) -> str:
    idx = argv.index(flag)
    return argv[idx + 1]


# ---------------------------------------------------------------------------
# 1. next commands are executable, preserve custom runs-dir + retry options
# ---------------------------------------------------------------------------


def test_next_commands_custom_runs_dir_and_retry_preserves_flags(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    # No-op change -> empty_submission -> failed result exposes the retry next.
    stub = write_stub(
        tmp_path,
        ["echo no changes", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, start, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "make the change",
            "--base",
            "main",
            "--group",
            "g60",
            "--wall-minutes",
            "0.05",
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0, (start, raw, err)
    run_id = start["run_id"]

    # `run start` next is executable against the custom runs dir.
    start_tokens = shlex.split(start["next"])
    assert start_tokens[:3] == ["agentkit", "run", "status"]
    assert start_tokens[3] == run_id
    assert Path(_flag_value(start_tokens, "--runs-dir")).resolve() == runs_dir.resolve()

    wait_terminal(runs_dir, run_id, env)

    # `run status` next carries the custom runs dir too.
    rc_s, status_out, _, _ = run_cli(
        ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=env
    )
    assert rc_s == 1, status_out
    status_tokens = shlex.split(status_out["next"])
    assert status_tokens[:3] == ["agentkit", "run", "result"]
    assert Path(_flag_value(status_tokens, "--runs-dir")).resolve() == runs_dir.resolve()

    # Failed result retry preserves custom runs-dir, --base, --group and the
    # exact wall minutes (0.05 must not be rounded up to 1).
    rc_r, result, raw_r, _ = run_cli(
        ["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env
    )
    assert rc_r == 1, (result, raw_r)
    retry_tokens = shlex.split(result["next"])
    assert retry_tokens[:3] == ["agentkit", "run", "start"]
    assert Path(_flag_value(retry_tokens, "--runs-dir")).resolve() == runs_dir.resolve()
    assert _flag_value(retry_tokens, "--base") == "main"
    assert _flag_value(retry_tokens, "--group") == "g60"
    assert _flag_value(retry_tokens, "--wall-minutes") == "0.05"

    # Every manager-facing next/recommended_next also carries the custom dir.
    card_path = runs_dir / "inbox" / f"{run_id}.json"
    _wait_for(lambda: card_path.is_file(), timeout=15)
    card = json.loads(card_path.read_text(encoding="utf-8"))
    assert Path(_flag_value(shlex.split(card["recommended_next"]), "--runs-dir")).resolve() == runs_dir.resolve()

    terminal_events = [
        json.loads(line)
        for line in (runs_dir / run_id / "events.jsonl").read_text().splitlines()
        if line.strip()
        and json.loads(line).get("kind") == "terminal"
    ]
    assert terminal_events, "terminal event missing"
    assert Path(_flag_value(shlex.split(terminal_events[-1]["next"]), "--runs-dir")).resolve() == runs_dir.resolve()

    rc_sup, sup, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc_sup == 0, sup
    assert Path(_flag_value(shlex.split(sup["next"]), "--runs-dir")).resolve() == runs_dir.resolve()

    rc_ack, ack, _, _ = run_cli(
        ["inbox", "ack", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc_ack == 0, ack
    assert Path(_flag_value(shlex.split(ack["next"]), "--runs-dir")).resolve() == runs_dir.resolve()


# ---------------------------------------------------------------------------
# 2. pid safety
# ---------------------------------------------------------------------------


def test_worker_status_stores_pid_and_process_start_time(tmp_path, repo):
    from agentkit import store as st

    run_id, runs_dir, env = start_with_stub(
        tmp_path,
        repo,
        ["sleep 30", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    status_path = runs_dir / run_id / "status.json"
    status = _wait_for(
        lambda: (
            (s := json.loads(status_path.read_text(encoding="utf-8")))
            if status_path.is_file() and json.loads(status_path.read_text(encoding="utf-8")).get("pid")
            else None
        ),
        timeout=15,
    )
    pid = status["pid"]
    start_time = status.get("pid_start_time")
    assert isinstance(pid, int) and pid > 0
    assert isinstance(start_time, int) and start_time == st.process_start_time(pid)
    assert st.pid_start_matches(pid, start_time)

    rc, out, _, _ = run_cli(
        ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, out
    _wait_for(lambda: not st.pid_alive(pid), timeout=10)


def test_wall_guardian_cancel_never_kill_stale_reused_pid(tmp_path, repo):
    from agentkit import runner
    from agentkit import store as st
    from agentkit.store import RunStore

    runs_dir = tmp_path / "runs"
    innocent = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        actual_start = _wait_for(
            lambda: st.process_start_time(innocent.pid), timeout=5
        )
        stale_start = actual_start + 1  # recorded identity does not match

        # --- cancel: explicit cancel marks the run cancelled, never kills ---
        _synthetic_running(
            runs_dir,
            "r-cancel-reused",
            pid=innocent.pid,
            pid_start_time=stale_start,
            started_at=time.time(),
            wall_limit_s=60,
        )
        rc, out, raw, _ = run_cli(
            ["run", "cancel", "r-cancel-reused", "--runs-dir", str(runs_dir)],
            env=base_env(),
        )
        assert rc == 0, (out, raw)
        assert out["state"] == "failed" and out["reason"] == "cancelled"
        time.sleep(0.15)
        assert innocent.poll() is None, "cancel killed a recycled pid"

        # --- status read at wall expiry must not kill the recycled pid ---
        _synthetic_running(
            runs_dir,
            "r-status-reused",
            pid=innocent.pid,
            pid_start_time=stale_start,
            started_at=time.time() - 120,
            wall_limit_s=1,
        )
        rc, out, raw, _ = run_cli(
            ["run", "status", "r-status-reused", "--runs-dir", str(runs_dir)],
            env=base_env(),
        )
        assert rc == 1, (out, raw)
        assert out["state"] == "failed" and out["reason"] == "wall_limit"
        time.sleep(0.15)
        assert innocent.poll() is None, "status recovery killed a recycled pid"

        # --- guardian wall-kill verifies the start time before SIGKILL ---
        _synthetic_running(
            runs_dir,
            "r-guardian-reused",
            pid=innocent.pid,
            pid_start_time=stale_start,
            started_at=time.time() - 120,
            wall_limit_s=1,
        )
        runner.guardian_main(runs_dir, "r-guardian-reused")
        time.sleep(0.15)
        assert innocent.poll() is None, "guardian killed a recycled pid"
        gstatus = json.loads(
            (runs_dir / "r-guardian-reused" / "status.json").read_text(encoding="utf-8")
        )
        assert gstatus["state"] == "failed" and gstatus["reason"] == "wall_limit"

        # --- reused pid is detected as crash on read, still never killed ---
        _synthetic_running(
            runs_dir,
            "r-reused-live",
            pid=innocent.pid,
            pid_start_time=stale_start,
            started_at=time.time(),
            wall_limit_s=60,
        )
        store = RunStore(runs_dir)
        healed = runner.recover_status(store, "r-reused-live", notify=False)
        assert healed["state"] == "failed" and healed["reason"] == "crash"
        time.sleep(0.15)
        assert innocent.poll() is None, "recovery killed a recycled pid"
    finally:
        innocent.terminate()
        try:
            innocent.wait(timeout=5)
        except subprocess.TimeoutExpired:
            innocent.kill()
            innocent.wait(timeout=5)


# ---------------------------------------------------------------------------
# 3. non-finite numeric parameters -> one-line JSON usage error, exit 2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["nan", "inf", "NaN", "Infinity", "1e999", "1e308"])
def test_nonfinite_wall_minutes_usage_error_exit_2(tmp_path, repo, value):
    runs_dir = tmp_path / "runs"
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "x",
            "--wall-minutes",
            value,
            "--runs-dir",
            str(runs_dir),
        ],
        env=base_env(),
    )
    assert rc == 2, (value, rc, raw, err)
    assert out is not None
    assert out.get("reason") == "env_error"
    assert out.get("next")
    assert len(raw.strip().splitlines()) == 1
    assert "Traceback" not in err


def test_nonfinite_negative_inf_and_port_usage_error(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    for args in (
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "x",
            "--wall-minutes=-inf",
            "--runs-dir",
            str(runs_dir),
        ],
        ["dashboard", "--runs-dir", str(runs_dir), "--serve", "--port", "nan"],
    ):
        rc, out, raw, err = run_cli(args, env=base_env())
        assert rc == 2, (args, rc, raw, err)
        assert out is not None and out.get("next")
        assert "Traceback" not in err


def test_nonfinite_wall_minutes_rejected_in_direct_start_and_queue_brief(tmp_path, repo):
    from agentkit import runner
    from agentkit import supervisor as duty
    from agentkit.store import RunStore, UsageError

    store = RunStore(tmp_path / "runs")
    with pytest.raises(UsageError):
        runner.start_run(
            store,
            repo=str(repo),
            task="x",
            wall_minutes=float("nan"),
        )
    with pytest.raises(UsageError):
        runner.start_run(
            store,
            repo=str(repo),
            task="x",
            wall_minutes=1e308,
        )

    q = tmp_path / "queue" / "001.json"
    q.parent.mkdir(parents=True)
    q.write_text(
        '{"repo": "/tmp", "task": "x", "wall_minutes": NaN}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        duty._load_queue_brief(q)


# ---------------------------------------------------------------------------
# 4. dashboard --serve Host-header validation (DNS rebinding)
# ---------------------------------------------------------------------------


def test_dashboard_serve_rejects_foreign_host_header(tmp_path):
    runs_dir = tmp_path / "runs"
    _write_json(
        runs_dir / "r-done" / "status.json",
        {
            "run_id": "r-done",
            "state": "done",
            "reason": None,
            "step": 1,
            "elapsed_s": 2,
            "group": None,
        },
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agentkit",
            "dashboard",
            "--runs-dir",
            str(runs_dir),
            "--serve",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=base_env(),
    )
    try:
        info = json.loads(proc.stderr.readline().strip())
        port = int(info["port"])

        # A normal loopback Host works and returns the state snapshot.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/state")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        conn.close()
        assert resp.status == 200, body
        assert "r-done" in body

        # DNS-rebinding style Host headers are rejected and leak nothing.
        for bad_host in (
            "evil.example",
            f"evil.example:{port}",
            f"127.0.0.1.evil.example:{port}",
            "localhost.evil.example",
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/state", headers={"Host": bad_host})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            conn.close()
            assert resp.status == 403, (bad_host, resp.status, body)
            assert "r-done" not in body, (bad_host, body)

        # localhost is an accepted loopback alias.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/", headers={"Host": f"localhost:{port}"})
        resp = conn.getresponse()
        page = resp.read().decode("utf-8")
        conn.close()
        assert resp.status == 200 and "agentkit dashboard" in page
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_group_card_recommended_next_includes_custom_runs_dir(tmp_path, repo):
    """Group settlement cards must also emit executable custom-runs-dir next."""
    runs_dir = tmp_path / "runs"
    run_id = "r-grp"
    run_dir = runs_dir / run_id
    _write_json(
        run_dir / "brief.json",
        {
            "run_id": run_id,
            "repo": str(repo),
            "task": "synthetic grouped task",
            "key": run_id,
            "base": "HEAD",
            "wall_minutes": 1,
            "group": "g60-card",
        },
    )
    _write_json(
        run_dir / "status.json",
        {
            "run_id": run_id,
            "state": "done",
            "reason": None,
            "diffstat": "1 file changed",
            "elapsed_s": 1,
            "wall_limit_s": 60,
            "group": "g60-card",
        },
    )
    event = {
        "v": 1,
        "id": f"{run_id}:1",
        "seq": 1,
        "ts": 1.0,
        "run_id": run_id,
        "kind": "terminal",
        "state": "done",
        "reason": None,
        "next": f"agentkit run result {run_id}",
        "paths": {
            "status": str((run_dir / "status.json").resolve()),
            "patch": str((run_dir / "patch.diff").resolve()),
        },
        "diffstat": "1 file changed",
    }
    (run_dir / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True)
    (qdir / "001.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "group": "g60-card",
                "sealed_checks": {
                    "cmd": [sys.executable, "-c", "import sys; sys.exit(0)"],
                    "cwd": "/tmp",
                    "timeout_s": 20,
                },
            }
        ),
        encoding="utf-8",
    )

    rc, out, raw, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (out, raw)
    card = json.loads((runs_dir / "inbox" / f"{run_id}.json").read_text(encoding="utf-8"))
    assert card["kind"] == "group_winner"
    tokens = shlex.split(card["recommended_next"])
    assert tokens[:3] == ["agentkit", "run", "result"]
    assert Path(_flag_value(tokens, "--runs-dir")).resolve() == runs_dir.resolve()
