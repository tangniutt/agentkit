"""Regression tests for GitHub issue #99 (CLI / status corruption).

Covers:
1. guardian/cancel survive corrupt or unwritable status.json and still enforce
   the wall clock / expose a terminal state through status and list;
2. cancel never rewrites an already-terminal run after status.json corruption;
3. the reason contract normalizes every non-enum value to crash and preserves it in detail;
4. a same-id run copy in another runs directory, or a symlinked status file,
   must not let cancel kill another directory's worker.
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


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - test helper
        return None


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


def _stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001 - best-effort cleanup
        pass


def _make_run_dir(
    runs_dir: Path,
    run_id: str,
    *,
    brief: dict | None = None,
    events: str = "",
    status: object | None = None,
    corrupt: bytes | None = None,
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if brief is None:
        brief = {
            "run_id": run_id,
            "task": "t",
            "repo": str(run_dir),
            "wall_minutes": 0.05,
            "wall_limit_s": 3,
        }
    _write_json(run_dir / "brief.json", brief)
    (run_dir / "events.jsonl").write_text(events, encoding="utf-8")
    if corrupt is not None:
        (run_dir / "status.json").write_bytes(corrupt)
    elif status is not None:
        _write_json(run_dir / "status.json", status)
    return run_dir


def _spawn_dummy_worker(run_id: str, runs_dir: Path, *, sleep_s: float = 120.0) -> subprocess.Popen:
    """A worker-shaped process that names both its run id and its runs dir."""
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


def _spawn_guardian(runs_dir: Path, run_id: str) -> subprocess.Popen:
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
        ],
        env=base_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _running_status(run_id: str, pid: int, wall_s: int = 3600) -> dict:
    t = time.time()
    return {
        "run_id": run_id,
        "state": "running",
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": wall_s,
        "reason": None,
        "pid": pid,
        "pid_start_time": st.process_start_time(pid),
        "started_at": t,
        "worker_started_at": t,
        "launch_state": "started",
        "worker_started": True,
    }


def _terminal_event(run_id: str, state: str, reason: str | None) -> str:
    event = {
        "v": 1,
        "id": f"{run_id}:1",
        "seq": 1,
        "ts": round(time.time(), 3),
        "run_id": run_id,
        "kind": "terminal",
        "state": state,
        "reason": reason,
        "next": f"agentkit run status {run_id}",
        "paths": {},
        "diffstat": "",
    }
    return json.dumps(event, separators=(",", ":")) + "\n"


# ---------------------------------------------------------------------------
# 1. status path corruption: directory / symlink / missing / unknown state
# ---------------------------------------------------------------------------


def test_guardian_survives_status_directory_and_wall_kills_live_worker(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-guardian-status-dir"
    run_dir = _make_run_dir(runs_dir, run_id, brief={
        "run_id": run_id,
        "task": "t",
        "repo": str(tmp_path),
        "wall_minutes": 0.05,
        "wall_limit_s": 3,
    })
    old = time.time() - 10
    os.utime(run_dir / "events.jsonl", (old, old))
    (run_dir / "status.json").unlink(missing_ok=True)
    (run_dir / "status.json").mkdir()
    # A non-empty corrupt directory must still be displaced so terminal status
    # can be published as a regular file.
    (run_dir / "status.json" / "junk").write_text("not status", encoding="utf-8")
    proc = _spawn_dummy_worker(run_id, runs_dir)
    guardian = None
    try:
        guardian = _spawn_guardian(runs_dir, run_id)
        rc = guardian.wait(timeout=10)
        assert rc == 0, guardian.stderr.read() if guardian.stderr else ""
        assert proc.wait(timeout=5) is not None
        status_path = run_dir / "status.json"
        assert status_path.is_file() and not status_path.is_symlink()
        status = _read_json(status_path)
        assert isinstance(status, dict), status
        assert status.get("state") == "failed", status
        assert status.get("reason") == "wall_limit", status
        assert 0 <= int(status.get("elapsed_s", 0) or 0) < 600, status

        rc_list, listed, raw, err = run_cli(
            ["run", "list", "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc_list == 0, (raw, err)
        item = next((x for x in listed.get("runs", []) if x.get("run_id") == run_id), None)
        assert item is not None and item.get("state") == "failed", listed

        rc_st, out, raw, err = run_cli(
            ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc_st == 1, (raw, err)
        assert out is not None and out.get("state") == "failed", out
        assert out.get("reason") == "wall_limit", out
    finally:
        _stop_proc(proc)
        if guardian is not None:
            _stop_proc(guardian)


def test_guardian_status_symlink_devnull_does_not_instant_wall_kill(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-guardian-status-devnull"
    run_dir = _make_run_dir(runs_dir, run_id, brief={
        "run_id": run_id,
        "task": "t",
        "repo": str(tmp_path),
        "wall_minutes": 60.0,
        "wall_limit_s": 3600,
    })
    # Empty events mtime is "now"; the only old timestamp must not come from
    # following status.json to /dev/null.
    (run_dir / "status.json").unlink(missing_ok=True)
    (run_dir / "status.json").symlink_to("/dev/null")
    proc = _spawn_dummy_worker(run_id, runs_dir)
    guardian = None
    try:
        guardian = _spawn_guardian(runs_dir, run_id)

        def _recovered_running():
            if guardian.poll() is not None:
                return "guardian-exited"
            status = _read_json(run_dir / "status.json")
            if isinstance(status, dict) and status.get("state") == "running":
                return status
            return None

        observed = _wait_for(_recovered_running, timeout=5.0)
        assert isinstance(observed, dict), observed
        time.sleep(0.5)
        assert proc.poll() is None, "symlink to /dev/null caused an instant wall kill"
        status = _read_json(run_dir / "status.json")
        assert isinstance(status, dict) and status.get("state") == "running", status
        elapsed = int(status.get("elapsed_s", 0) or 0)
        assert 0 <= elapsed < 300, status

        proc.kill()
        proc.wait(timeout=5)
        rc = guardian.wait(timeout=10)
        assert rc == 0
        final = _read_json(run_dir / "status.json")
        assert isinstance(final, dict) and final.get("state") == "failed", final
        assert int(final.get("elapsed_s", 0) or 0) < 300, final
    finally:
        _stop_proc(proc)
        if guardian is not None:
            _stop_proc(guardian)


@pytest.mark.parametrize(
    "kind",
    ["truncated", "empty", "deleted", "perm000", "unknown-state"],
)
def test_guardian_corrupt_status_variants_stay_terminal_safe(tmp_path, kind):
    runs_dir = tmp_path / "runs"
    run_id = f"r-guardian-{kind}"
    run_dir = _make_run_dir(runs_dir, run_id, brief={
        "run_id": run_id,
        "task": "t",
        "repo": str(tmp_path),
        "wall_minutes": 0.05,
        "wall_limit_s": 3,
    })
    status_path = run_dir / "status.json"
    if kind == "truncated":
        status_path.write_text('{"state":"running",', encoding="utf-8")
    elif kind == "empty":
        status_path.write_bytes(b"")
    elif kind == "deleted":
        status_path.unlink(missing_ok=True)
    elif kind == "perm000":
        status_path.write_text('{"state":"running"}', encoding="utf-8")
        status_path.chmod(0)
    elif kind == "unknown-state":
        _write_json(status_path, {"run_id": run_id, "state": "mystery"})
    old = time.time() - 10
    os.utime(run_dir / "events.jsonl", (old, old))
    proc = _spawn_dummy_worker(run_id, runs_dir)
    guardian = None
    try:
        guardian = _spawn_guardian(runs_dir, run_id)
        rc = guardian.wait(timeout=10)
        assert rc == 0, guardian.stderr.read() if guardian.stderr else ""
        assert proc.wait(timeout=5) is not None
        status = _read_json(status_path)
        assert isinstance(status, dict), status
        assert status.get("state") == "failed", status
        assert status.get("reason") == "wall_limit", status
        assert int(status.get("elapsed_s", 0) or 0) < 600, status
    finally:
        try:
            status_path.chmod(0o600)
        except OSError:
            pass
        _stop_proc(proc)
        if guardian is not None:
            _stop_proc(guardian)


def test_unknown_state_no_worker_is_terminal_on_status_and_list(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-unknown-no-worker"
    _make_run_dir(
        runs_dir,
        run_id,
        status={"run_id": run_id, "state": "mystery", "reason": "nonsense"},
    )
    rc, out, raw, err = run_cli(
        ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 1, (raw, err)
    assert out is not None and out.get("state") == "failed", out
    assert out.get("reason") == "crash", out
    rc_list, listed, raw, err = run_cli(
        ["run", "list", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc_list == 0, (raw, err)
    item = next((x for x in listed.get("runs", []) if x.get("run_id") == run_id), None)
    assert item is not None and item.get("state") == "failed", listed


@pytest.mark.parametrize("status_kind", ["directory", "devnull-symlink"])
def test_cancel_status_dir_or_symlink_live_worker_returns_zero(tmp_path, status_kind):
    runs_dir = tmp_path / "runs"
    run_id = f"r-cancel-{status_kind}"
    run_dir = _make_run_dir(runs_dir, run_id)
    status_path = run_dir / "status.json"
    if status_kind == "directory":
        status_path.unlink(missing_ok=True)
        status_path.mkdir()
    else:
        status_path.unlink(missing_ok=True)
        status_path.symlink_to("/dev/null")
    proc = _spawn_dummy_worker(run_id, runs_dir)
    try:
        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc == 0, (raw, err)
        assert out is not None and out.get("reason") == "cancelled", out
        assert proc.wait(timeout=5) is not None
        status = _read_json(status_path)
        assert isinstance(status, dict), status
        assert status.get("state") == "failed" and status.get("reason") == "cancelled", status
        rc_list, listed, raw, err = run_cli(
            ["run", "list", "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc_list == 0, (raw, err)
        item = next((x for x in listed.get("runs", []) if x.get("run_id") == run_id), None)
        assert item is not None and item.get("state") == "failed", listed
    finally:
        _stop_proc(proc)


# ---------------------------------------------------------------------------
# 2. cancel must never rewrite an already-terminal corrupted run
# ---------------------------------------------------------------------------


def _assert_cancel_does_not_rewrite_terminal(
    tmp_path: Path, run_id: str, terminal_state: str, reason: str | None
) -> None:
    runs_dir = tmp_path / "runs"
    run_dir = _make_run_dir(
        runs_dir,
        run_id,
        events=_terminal_event(run_id, terminal_state, reason),
        corrupt=b'{"state": "' + terminal_state.encode() + b'", broken',
    )
    if terminal_state == "done":
        (run_dir / "patch.diff").write_text(
            "diff --git a/hello.txt b/hello.txt\n--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-hello\n+hello2\n",
            encoding="utf-8",
        )
    status_path = run_dir / "status.json"
    before = status_path.read_bytes()
    rc, out, raw, err = run_cli(
        ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert status_path.read_bytes() == before, (rc, raw, err)
    assert rc == 0, (rc, out, raw, err)
    assert out is not None, (raw, err)
    assert out.get("state") == terminal_state, out
    if terminal_state == "failed":
        assert out.get("reason") == reason, out


def test_cancel_done_with_corrupt_status_does_not_rewrite_terminal(tmp_path):
    _assert_cancel_does_not_rewrite_terminal(
        tmp_path, "r-done-corrupt-cancel", "done", None
    )


def test_cancel_failed_with_corrupt_status_does_not_rewrite_terminal(tmp_path):
    _assert_cancel_does_not_rewrite_terminal(
        tmp_path, "r-failed-corrupt-cancel", "failed", "wall_limit"
    )


def test_cancel_done_with_status_directory_does_not_rewrite_terminal(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-done-status-dir-cancel"
    run_dir = _make_run_dir(
        runs_dir,
        run_id,
        events=_terminal_event(run_id, "done", None),
    )
    (run_dir / "patch.diff").write_text(
        "diff --git a/hello.txt b/hello.txt\n--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-hello\n+hello2\n",
        encoding="utf-8",
    )
    status_path = run_dir / "status.json"
    status_path.unlink(missing_ok=True)
    status_path.mkdir()
    rc, out, raw, err = run_cli(
        ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (rc, out, raw, err)
    assert out is not None and out.get("state") == "done", out
    assert status_path.is_dir(), "cancel rewrote a terminal status directory"


# ---------------------------------------------------------------------------
# 3. reason contract: exact documented enum; unknown -> crash + detail
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["future-code", "future.code", "future:code"])
def test_future_reason_codes_with_punctuation_are_not_truncated(reason):
    base = {
        "run_id": "r-edge",
        "state": "failed",
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": 60,
        "reason": reason,
        "next": "",
    }
    prefix = "agentkit run result r-edge --runs-dir /"
    one_char = {**base, "next": prefix, "reason": "e", "detail": None}
    pad = max(1, cli.STATUS_LINE_LIMIT - len(runner.one_line(one_char)))
    view = dict(base)
    view["next"] = prefix + ("p" * pad)
    view["detail"] = "d" * 5000
    assert len(runner.one_line({**view, "reason": "e", "detail": None})) <= cli.STATUS_LINE_LIMIT
    assert len(runner.one_line({**view, "detail": None})) > cli.STATUS_LINE_LIMIT

    bounded, line = cli._bounded_status_view(view, free_fields=("detail", "reason"))
    assert bounded["reason"] == "crash", bounded
    assert bounded["next"] == view["next"], bounded
    assert line == runner.one_line(bounded)


@pytest.mark.parametrize(
    ("raw_reason", "expected", "expected_rc"),
    [
        ("  WALL_LIMIT  ", "wall_limit", 1),
        ("Crash", "crash", 1),
        ("  ENV_ERROR ", "env_error", 3),
    ],
)
def test_reason_case_and_whitespace_are_normalized(tmp_path, raw_reason, expected, expected_rc):
    runs_dir = tmp_path / "runs"
    run_id = "r-reason-normalize"
    _make_run_dir(
        runs_dir,
        run_id,
        status={
            "run_id": run_id,
            "state": "failed",
            "reason": raw_reason,
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
        },
    )
    rc, out, raw, err = run_cli(
        ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == expected_rc, (raw, err)
    assert out is not None and out.get("reason") == expected, out


def test_short_unknown_reason_normalizes_to_crash_with_original_detail(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-reason-unknown-short"
    original = "not a contract reason!"
    _make_run_dir(
        runs_dir,
        run_id,
        status={
            "run_id": run_id,
            "state": "failed",
            "reason": original,
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
        },
    )
    rc, out, raw, err = run_cli(
        ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 1, (raw, err)
    assert out is not None and out.get("reason") == "crash", out
    assert original in str(out.get("detail", "")), out


def test_very_long_unknown_reason_is_never_emitted_as_reason(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-reason-unknown-long"
    original = "x" * 5000
    _make_run_dir(
        runs_dir,
        run_id,
        status={
            "run_id": run_id,
            "state": "failed",
            "reason": original,
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
        },
    )
    rc, out, raw, err = run_cli(
        ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 1, (raw, err)
    assert out is not None and out.get("reason") == "crash", out
    assert out.get("reason") in st.REASONS, out
    assert str(out.get("detail", "")).startswith("x" * 20), out
    assert len(raw.strip().splitlines()) == 1


# ---------------------------------------------------------------------------
# 4. cross-directory worker adoption via same id / symlinked status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("copy_state", ["missing", "truncated"])
def test_cancel_same_id_copy_does_not_kill_other_dirs_worker(tmp_path, copy_state):
    victim_runs = tmp_path / "victim" / "runs"
    copy_runs = tmp_path / "copy" / "runs"
    run_id = f"r-cross-dir-{copy_state}"
    victim_dir = _make_run_dir(victim_runs, run_id)
    proc = _spawn_dummy_worker(run_id, victim_runs)
    _write_json(victim_dir / "status.json", _running_status(run_id, proc.pid))
    victim_before = (victim_dir / "status.json").read_bytes()

    copy_dir = copy_runs / run_id
    copy_dir.mkdir(parents=True, exist_ok=True)
    _write_json(copy_dir / "brief.json", {
        "run_id": run_id,
        "task": "t",
        "repo": str(tmp_path),
        "wall_minutes": 1.0,
        "wall_limit_s": 60,
    })
    (copy_dir / "events.jsonl").write_text("", encoding="utf-8")
    if copy_state == "truncated":
        (copy_dir / "status.json").write_text('{"state":"running",', encoding="utf-8")
    try:
        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(copy_runs)], env=base_env()
        )
        assert proc.poll() is None, ("copy cancel killed victim worker", rc, raw, err)
        assert (victim_dir / "status.json").read_bytes() == victim_before
    finally:
        _stop_proc(proc)


def test_cancel_symlinked_status_does_not_kill_victim_run(tmp_path):
    victim_runs = tmp_path / "victim" / "runs"
    copy_runs = tmp_path / "copy" / "runs"
    run_id = "r-symlink-victim"
    victim_dir = _make_run_dir(victim_runs, run_id)
    victim_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _write_json(victim_dir / "status.json", _running_status(run_id, victim_proc.pid))
    victim_before = (victim_dir / "status.json").read_bytes()
    copy_dir = copy_runs / run_id
    copy_dir.mkdir(parents=True, exist_ok=True)
    _write_json(copy_dir / "brief.json", {
        "run_id": run_id,
        "task": "t",
        "repo": str(tmp_path),
        "wall_minutes": 1.0,
        "wall_limit_s": 60,
    })
    (copy_dir / "events.jsonl").write_text("", encoding="utf-8")
    (copy_dir / "status.json").symlink_to(victim_dir / "status.json")
    try:
        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(copy_runs)], env=base_env()
        )
        assert victim_proc.poll() is None, ("cancel killed symlink victim", rc, raw, err)
        assert (victim_dir / "status.json").read_bytes() == victim_before
    finally:
        _stop_proc(victim_proc)


# ---------------------------------------------------------------------------
# Re-attack: alternate bypasses for each of the four findings
# ---------------------------------------------------------------------------


def test_guardian_status_symlink_to_zero_mtime_file_no_instant_kill(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-guardian-zero-mtime-link"
    run_dir = _make_run_dir(runs_dir, run_id, brief={
        "run_id": run_id,
        "task": "t",
        "repo": str(tmp_path),
        "wall_minutes": 60.0,
        "wall_limit_s": 3600,
    })
    target = tmp_path / "empty-zero-mtime"
    target.write_bytes(b"")
    os.utime(target, (0, 0))
    (run_dir / "status.json").unlink(missing_ok=True)
    (run_dir / "status.json").symlink_to(target)
    proc = _spawn_dummy_worker(run_id, runs_dir)
    guardian = None
    try:
        guardian = _spawn_guardian(runs_dir, run_id)

        def _recovered_running():
            if guardian.poll() is not None:
                return "guardian-exited"
            status = _read_json(run_dir / "status.json")
            if isinstance(status, dict) and status.get("state") == "running":
                return status
            return None

        observed = _wait_for(_recovered_running, timeout=5.0)
        assert isinstance(observed, dict), observed
        time.sleep(0.4)
        assert proc.poll() is None, "epoch mtime symlink caused instant wall kill"
        status = _read_json(run_dir / "status.json")
        assert isinstance(status, dict) and status.get("state") == "running", status
        assert int(status.get("elapsed_s", 0) or 0) < 300, status
        proc.kill()
        proc.wait(timeout=5)
        assert guardian.wait(timeout=10) == 0
        final = _read_json(run_dir / "status.json")
        assert isinstance(final, dict) and final.get("state") == "failed", final
    finally:
        _stop_proc(proc)
        if guardian is not None:
            _stop_proc(guardian)


def test_cancel_done_corrupt_status_with_patch_only_does_not_rewrite(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-done-patch-only-cancel"
    run_dir = _make_run_dir(
        runs_dir,
        run_id,
        corrupt=b"not-json",
    )
    (run_dir / "patch.diff").write_text(
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n",
        encoding="utf-8",
    )
    before = (run_dir / "status.json").read_bytes()
    rc, out, raw, err = run_cli(
        ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (rc, out, raw, err)
    assert out is not None and out.get("state") == "done", out
    assert (run_dir / "status.json").read_bytes() == before


def test_cancel_done_status_directory_with_patch_only_does_not_rewrite(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-done-dir-patch-only"
    run_dir = _make_run_dir(runs_dir, run_id)
    (run_dir / "patch.diff").write_text(
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n",
        encoding="utf-8",
    )
    status_path = run_dir / "status.json"
    status_path.unlink(missing_ok=True)
    status_path.mkdir()
    rc, out, raw, err = run_cli(
        ["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (rc, out, raw, err)
    assert out is not None and out.get("state") == "done", out
    assert status_path.is_dir()


@pytest.mark.parametrize("cmd", ["status", "result"])
def test_non_string_and_punctuated_reasons_normalize_via_status_and_result(tmp_path, cmd):
    runs_dir = tmp_path / "runs"
    run_id = f"r-reason-{cmd}-variants"
    _make_run_dir(
        runs_dir,
        run_id,
        status={
            "run_id": run_id,
            "state": "failed",
            "reason": ["not", "a", "string"],
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
        },
    )
    rc, out, raw, err = run_cli(
        ["run", cmd, run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 1, (raw, err)
    assert out is not None and out.get("reason") == "crash", out
    assert "not" in str(out.get("detail", "")), out

    # Punctuation does not make an undocumented code part of the contract:
    # it normalizes to crash with the original retained in detail.
    _write_json(runs_dir / run_id / "status.json", {
        "run_id": run_id,
        "state": "failed",
        "reason": "  Future-Code.V2:Beta  ",
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": 60,
    })
    rc2, out2, raw2, err2 = run_cli(
        ["run", cmd, run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc2 == 1, (raw2, err2)
    assert out2 is not None and out2.get("reason") == "crash", out2
    assert "Future-Code.V2:Beta" in str(out2.get("detail", "")), out2


def test_reason_identifier_helper_bounds_and_punctuation():
    assert not cli._is_contract_reason("future-code")
    assert not cli._is_contract_reason("future.code")
    assert not cli._is_contract_reason("future:code")
    assert not cli._is_contract_reason("done")
    assert not cli._is_contract_reason("pwned")
    assert not cli._is_contract_reason("\uff43\uff52\uff41\uff53\uff48")
    assert cli._is_contract_reason("  WALL_LIMIT  ")
    for code in sorted(st.REASONS):
        assert cli._is_contract_reason(code), code
    assert not cli._is_contract_reason("x" * 65)
    assert not cli._is_contract_reason("free text reason")


def test_cancel_symlink_status_with_local_worker_preserves_victim(tmp_path):
    victim_runs = tmp_path / "victim" / "runs"
    copy_runs = tmp_path / "copy" / "runs"
    run_id = "r-symlink-local-worker"
    victim_dir = _make_run_dir(victim_runs, run_id)
    victim_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _write_json(victim_dir / "status.json", _running_status(run_id, victim_proc.pid))
    victim_before = (victim_dir / "status.json").read_bytes()

    copy_dir = copy_runs / run_id
    copy_dir.mkdir(parents=True, exist_ok=True)
    _write_json(copy_dir / "brief.json", {
        "run_id": run_id,
        "task": "t",
        "repo": str(tmp_path),
        "wall_minutes": 1.0,
        "wall_limit_s": 60,
    })
    (copy_dir / "events.jsonl").write_text("", encoding="utf-8")
    (copy_dir / "status.json").symlink_to(victim_dir / "status.json")
    local_proc = _spawn_dummy_worker(run_id, copy_runs)
    try:
        rc, out, raw, err = run_cli(
            ["run", "cancel", run_id, "--runs-dir", str(copy_runs)], env=base_env()
        )
        assert rc == 0, (rc, out, raw, err)
        assert local_proc.wait(timeout=5) is not None, "local copy worker not cancelled"
        assert victim_proc.poll() is None, "cancel killed the symlink victim"
        assert (victim_dir / "status.json").read_bytes() == victim_before
        assert out is not None and out.get("reason") == "cancelled", out
        copy_status = _read_json(copy_dir / "status.json")
        assert isinstance(copy_status, dict) and copy_status.get("reason") == "cancelled"
    finally:
        _stop_proc(local_proc)
        _stop_proc(victim_proc)


def test_guardian_symlink_devnull_enforces_wall_not_57y(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-guardian-devnull-wall"
    run_dir = _make_run_dir(runs_dir, run_id, brief={
        "run_id": run_id,
        "task": "t",
        "repo": str(tmp_path),
        "wall_minutes": 0.05,
        "wall_limit_s": 3,
    })
    old = time.time() - 10
    os.utime(run_dir / "events.jsonl", (old, old))
    (run_dir / "status.json").unlink(missing_ok=True)
    (run_dir / "status.json").symlink_to("/dev/null")
    proc = _spawn_dummy_worker(run_id, runs_dir)
    guardian = None
    try:
        guardian = _spawn_guardian(runs_dir, run_id)
        assert guardian.wait(timeout=10) == 0
        assert proc.wait(timeout=5) is not None
        status_path = run_dir / "status.json"
        assert status_path.is_file() and not status_path.is_symlink()
        status = _read_json(status_path)
        assert isinstance(status, dict), status
        assert status.get("state") == "failed" and status.get("reason") == "wall_limit", status
        assert int(status.get("elapsed_s", 0) or 0) < 600, status
    finally:
        _stop_proc(proc)
        if guardian is not None:
            _stop_proc(guardian)


def test_status_directory_no_worker_heals_crash_for_status_and_list(tmp_path):
    runs_dir = tmp_path / "runs"
    run_id = "r-status-dir-no-worker"
    run_dir = _make_run_dir(runs_dir, run_id)
    status_path = run_dir / "status.json"
    status_path.unlink(missing_ok=True)
    status_path.mkdir()
    rc, out, raw, err = run_cli(
        ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 1, (raw, err)
    assert out is not None and out.get("state") == "failed", out
    assert out.get("reason") == "crash", out
    rc_list, listed, raw, err = run_cli(
        ["run", "list", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc_list == 0, (raw, err)
    item = next((x for x in listed.get("runs", []) if x.get("run_id") == run_id), None)
    assert item is not None and item.get("state") == "failed", listed
