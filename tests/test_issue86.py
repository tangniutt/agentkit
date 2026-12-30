"""Regression tests for GitHub issue #86 (audit round 4).

Covers:
1. bounded status output never truncates the contractual reason enum;
2. guardian and cancel survive corrupt/missing status.json with live workers,
   while staying honest for healthy terminal/running runs;
3. text-only or malformed model replies raise FormatError (not TypeError)
   from the OpenAI-compatible model adapter.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import base_env, run_cli
from agentkit import cli, runner
from agentkit import store as st


KNOWN_REASONS = {
    "step_limit",
    "wall_limit",
    "model_error",
    "crash",
    "empty_submission",
    "needs_input",
    "cancelled",
    "env_error",
}


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - test helper
        return None


def _long_path(root: Path, total: int) -> Path:
    path = root
    while len(str(path)) < total:
        remain = total - len(str(path))
        path = path / ("d" * max(1, min(100, remain)))
    return path / "runs"


def _make_run_dir(
    runs_dir: Path,
    run_id: str,
    *,
    status: object | None = None,
    corrupt: bytes | None = None,
    brief: dict | None = None,
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if brief is None:
        brief = {
            "run_id": run_id,
            "task": "t",
            "repo": str(run_dir),
            "wall_minutes": 1.0,
            "wall_limit_s": 60,
        }
    _write_json(run_dir / "brief.json", brief)
    (run_dir / "events.jsonl").write_text("", encoding="utf-8")
    if corrupt is not None:
        (run_dir / "status.json").write_bytes(corrupt)
    elif status is not None:
        _write_json(run_dir / "status.json", status)
    return run_dir


def _spawn_dummy_worker(
    run_id: str, runs_dir: Path, *, sleep_s: float = 120.0
) -> subprocess.Popen:
    """Spawn a process whose cmdline satisfies ``_find_run_worker_pid``."""
    code = f"import time; time.sleep({sleep_s!r})"
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            code,
            "agentkit.runner",
            "--worker",
            "--runs-dir",
            str(runs_dir),
            "--run-id",
            run_id,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001 - best-effort test cleanup
        pass


def _events_text(run_dir: Path) -> str:
    try:
        return (run_dir / "events.jsonl").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# 1. reason is a contract enum and must never be shortened
# ---------------------------------------------------------------------------


def test_bounded_status_view_never_truncates_reason_enum():
    """A line forced over the soft limit keeps the exact enum and whole next."""
    huge_next = "agentkit run result r-x --runs-dir /" + ("z" * 2000)
    for reason in sorted(KNOWN_REASONS):
        view = {
            "run_id": "r-x",
            "state": "failed",
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
            "reason": reason,
            "detail": "d" * 5000,
            "next": huge_next,
        }
        bounded, line = cli._bounded_status_view(
            dict(view), free_fields=("detail", "reason")
        )
        assert bounded["reason"] == reason, (reason, bounded)
        assert bounded["next"] == huge_next, bounded
        assert line == runner.one_line(bounded)


def test_bounded_status_view_truncation_trigger_preserves_short_enum():
    """Force the exact path where the old code shortened a short enum."""
    # Build a line just over the 800-char limit with the full reason, so a
    # one-character reason would have fit and the old implementation shortened
    # "empty_submission" to an invalid "em..." prefix.
    base = {
        "run_id": "r-edge",
        "state": "failed",
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": 60,
        "reason": "empty_submission",
        "next": "",
    }
    prefix = "agentkit run result r-edge --runs-dir /"
    overhead = len(runner.one_line({**base, "next": prefix}))
    pad = max(1, cli.STATUS_LINE_LIMIT - overhead + 5)
    view = dict(base)
    view["next"] = prefix + ("p" * pad)
    assert len(runner.one_line(view)) > cli.STATUS_LINE_LIMIT
    assert len(runner.one_line({**view, "reason": "e"})) <= cli.STATUS_LINE_LIMIT

    bounded, line = cli._bounded_status_view(view, free_fields=("detail", "reason"))
    assert bounded["reason"] == "empty_submission", bounded
    assert bounded["next"] == view["next"], bounded
    assert line == runner.one_line(bounded)


def test_status_and_result_cli_keep_enum_reason_with_long_path(tmp_path):
    runs_dir = _long_path(tmp_path, 850)
    run_id = "r-long-enum"
    _make_run_dir(
        runs_dir,
        run_id,
        status={
            "run_id": run_id,
            "state": "failed",
            "reason": "empty_submission",
            "step": 0,
            "elapsed_s": 1,
            "wall_limit_s": 60,
            "detail": "x" * 500,
        },
    )
    for cmd in ("status", "result"):
        rc, out, raw, err = run_cli(
            ["run", cmd, run_id, "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc == 1, (cmd, raw, err)
        assert out is not None, (cmd, raw, err)
        assert out.get("reason") == "empty_submission", (cmd, out)
        assert isinstance(out.get("next"), str) and out["next"], (cmd, out)
        assert len(raw.strip().splitlines()) == 1, (cmd, raw)


def test_bounded_status_view_short_line_unchanged_honest_control():
    view = {
        "run_id": "r-short",
        "state": "failed",
        "step": 1,
        "elapsed_s": 2,
        "wall_limit_s": 60,
        "reason": "crash",
        "next": "agentkit run status r-short",
    }
    original = dict(view)
    bounded, line = cli._bounded_status_view(dict(view))
    assert bounded == original, bounded
    assert line == runner.one_line(original)
    assert len(line) <= cli.STATUS_LINE_LIMIT


# ---------------------------------------------------------------------------
# 2. corrupt status.json: supervision and cancellation must stay live
# ---------------------------------------------------------------------------


def test_guardian_corrupt_status_kills_wall_exceeded_live_worker(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-guardian-wall-corrupt"
    brief = {
        "run_id": run_id,
        "task": "t",
        "repo": str(tmp_path),
        "wall_minutes": 0.05,
        "wall_limit_s": 3,
    }
    run_dir = _make_run_dir(
        runs_dir, run_id, corrupt=b'{"state": "running", broken', brief=brief
    )
    old = time.time() - 120
    os.utime(run_dir / "events.jsonl", (old, old))
    os.utime(run_dir / "status.json", (old, old))
    proc = _spawn_dummy_worker(run_id, runs_dir)
    try:
        rc = runner.guardian_main(runs_dir, run_id)
        assert rc == 0
        assert proc.wait(timeout=5) is not None
        status = _read_json(run_dir / "status.json")
        assert isinstance(status, dict), status
        assert status.get("state") == "failed", status
        assert status.get("reason") == "wall_limit", status
        assert "wall_limit" in _events_text(run_dir)
    finally:
        _stop_proc(proc)


def test_guardian_corrupt_status_adopts_worker_and_reports_crash_when_gone(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-guardian-adopt-corrupt"
    run_dir = _make_run_dir(
        runs_dir, run_id, corrupt=b"\x00not-json", brief={
            "run_id": run_id,
            "task": "t",
            "repo": str(tmp_path),
            "wall_minutes": 60.0,
            "wall_limit_s": 3600,
        },
    )
    proc = _spawn_dummy_worker(run_id, runs_dir, sleep_s=0.5)
    try:
        rc = runner.guardian_main(runs_dir, run_id)
        assert rc == 0
        status = _read_json(run_dir / "status.json")
        assert isinstance(status, dict), status
        assert status.get("state") == "failed", status
        assert status.get("reason") == "crash", status
        assert "crash" in _events_text(run_dir)
    finally:
        _stop_proc(proc)


def test_guardian_corrupt_status_no_worker_writes_crash_terminal(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-guardian-no-worker"
    run_dir = _make_run_dir(runs_dir, run_id, corrupt=b"{invalid")
    rc = runner.guardian_main(runs_dir, run_id)
    assert rc == 0
    status = _read_json(run_dir / "status.json")
    assert isinstance(status, dict), status
    assert status.get("state") == "failed", status
    assert status.get("reason") == "crash", status
    assert "crash" in _events_text(run_dir)


def test_guardian_healthy_terminal_status_exits_promptly_honest_control(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-guardian-terminal"
    t = time.time()
    run_dir = _make_run_dir(
        runs_dir,
        run_id,
        status={
            "run_id": run_id,
            "state": "done",
            "reason": None,
            "started_at": t - 1,
            "finished_at": t,
            "wall_limit_s": 60,
        },
    )
    start = time.monotonic()
    rc = runner.guardian_main(runs_dir, run_id)
    elapsed = time.monotonic() - start
    assert rc == 0
    assert elapsed < 2.0, elapsed
    assert _read_json(run_dir / "status.json").get("state") == "done"


def test_cancel_corrupt_status_live_worker_gets_killed(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-cancel-corrupt-live"
    run_dir = _make_run_dir(runs_dir, run_id, corrupt=b'{"state":"running",')
    proc = _spawn_dummy_worker(run_id, runs_dir)
    try:
        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc == 0, (raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        assert proc.wait(timeout=5) is not None
        status = _read_json(run_dir / "status.json")
        assert isinstance(status, dict), status
        assert status.get("state") == "failed", status
        assert status.get("reason") == "cancelled", status
        assert "cancelled" in _events_text(run_dir)
    finally:
        _stop_proc(proc)


def test_cancel_corrupt_status_no_worker_is_loud(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-cancel-corrupt-dead"
    run_dir = _make_run_dir(runs_dir, run_id, corrupt=b"{not valid json")
    rc, out, raw, err = run_cli(
        ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    status = _read_json(run_dir / "status.json")
    terminal_crash = (
        isinstance(status, dict)
        and status.get("state") == "failed"
        and status.get("reason") == "crash"
    )
    assert rc != 0 or terminal_crash, (rc, out, raw, err, status)


def test_cancel_healthy_running_run_still_works_honest_control(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-cancel-healthy-running"
    proc = _spawn_dummy_worker(run_id, runs_dir)
    try:
        t = time.time()
        run_dir = _make_run_dir(
            runs_dir,
            run_id,
            status={
                "run_id": run_id,
                "state": "running",
                "step": 0,
                "elapsed_s": 0,
                "wall_limit_s": 60,
                "reason": None,
                "pid": proc.pid,
                "pid_start_time": st.process_start_time(proc.pid),
                "started_at": t,
                "worker_started_at": t,
                "launch_state": "started",
                "worker_started": True,
            },
        )
        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc == 0, (raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        assert proc.wait(timeout=5) is not None
        status = _read_json(run_dir / "status.json")
        assert status.get("state") == "failed" and status.get("reason") == "cancelled"
    finally:
        _stop_proc(proc)


def test_cancel_already_terminal_run_stays_idempotent_honest_control(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-cancel-terminal"
    t = time.time()
    run_dir = _make_run_dir(
        runs_dir,
        run_id,
        status={
            "run_id": run_id,
            "state": "failed",
            "reason": "crash",
            "started_at": t - 1,
            "finished_at": t,
            "wall_limit_s": 60,
        },
    )
    rc, out, raw, err = run_cli(
        ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (raw, err)
    assert out is not None and out.get("state") == "failed", out
    assert out.get("reason") == "crash", out
    status = _read_json(run_dir / "status.json")
    assert status.get("state") == "failed" and status.get("reason") == "crash"


# ---------------------------------------------------------------------------
# 3. model reply parsing: FormatError, never duplicate-kwarg TypeError
# ---------------------------------------------------------------------------


def _fake_model(finish_reason: str, message: dict):
    model = runner._MinimalOpenAIModel(
        model_name="fake-model",
        api_base="http://127.0.0.1:9",
        api_key="fake-key",
        context_window=4096,
        format_error_template="finish_reason={{ finish_reason }} error={{ error }}",
    )
    response = {"choices": [{"finish_reason": finish_reason, "message": message}]}
    model._chat = lambda messages, tools=None: response
    return model


def test_query_text_only_reply_raises_format_error_not_type_error():
    from minisweagent.exceptions import FormatError

    model = _fake_model(
        "stop", {"role": "assistant", "content": "no tool call here"}
    )
    with pytest.raises(FormatError) as excinfo:
        model.query([{"role": "user", "content": "do it"}])
    content = excinfo.value.messages[0].get("content", "")
    assert "finish_reason=stop" in content, content


def test_query_malformed_tool_call_raises_format_error_with_finish_reason():
    from minisweagent.exceptions import FormatError

    model = _fake_model(
        "tool_calls",
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "bash", "arguments": "{not-json"},
                }
            ],
        },
    )
    with pytest.raises(FormatError) as excinfo:
        model.query([{"role": "user", "content": "do it"}])
    content = excinfo.value.messages[0].get("content", "")
    assert "finish_reason=tool_calls" in content, content


def test_query_valid_tool_call_parses_actions_honest_control():
    model = _fake_model(
        "tool_calls",
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "arguments": json.dumps({"command": "echo hi"}),
                    },
                }
            ],
        },
    )
    out = model.query([{"role": "user", "content": "do it"}])
    assert out["extra"]["actions"] == [{"command": "echo hi", "tool_call_id": "call_1"}], out
