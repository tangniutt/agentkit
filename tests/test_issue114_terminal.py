"""Regression tests for issue #114 slice B1 (terminal authority).

Item 1 (S1): a finished run whose status.json is replaced by a parseable
non-terminal projection must keep its first terminal state/reason through
``run status`` and ``run cancel``; no second terminal event is appended and
cancel returns the existing terminal state with rc=0.

Item 2 (M4): a failed run must stay failed (original reason) when worker
telemetry is forged afterwards: an appended done event plus patch.diff and a
corrupt status, a forged terminal event with another reason, or a parseable
status.json claiming done.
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

from agentkit import runner, supervisor
from agentkit import store as st
from agentkit.store import RunStore


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, sort_keys=True), encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=5)
    return proc.pid


def _stale_running(run_id: str, pid: int, *, full: bool) -> dict:
    t = time.time()
    base = {
        "run_id": run_id,
        "state": "running",
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": 3600,
        "reason": None,
        "pid": pid,
        "pid_start_time": None,
        "started_at": t,
        "worker_started_at": t,
        "launch_state": "started",
        "worker_started": True,
    }
    if full:
        return base
    return {"run_id": run_id, "state": "running", "pid": pid}


def _make_finished_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_id: str,
    *,
    state: str,
    reason: str | None,
) -> tuple[Path, Path, dict]:
    runs_dir = tmp_path / "runs"
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        run_dir / "brief.json",
        {
            "run_id": run_id,
            "task": "t",
            "repo": str(tmp_path),
            "wall_minutes": 1,
            "wall_limit_s": 3600,
        },
    )
    (run_dir / "events.jsonl").write_text("", encoding="utf-8")
    stale = _stale_running(run_id, _dead_pid(), full=True)
    _write_json(run_dir / "status.json", stale)
    # The lifecycle finalizer is the authoritative terminal publisher; keep
    # its detached supervisor hook out of the unit-test process.
    monkeypatch.setattr(runner, "_invoke_supervisor", lambda store: None)
    runner._finalize(
        RunStore(runs_dir),
        run_id,
        state,
        reason,
        "done" if state == "done" else "failed",
        reason,
    )
    # Avoid the bounded duty-settle courtesy wait on every status read.
    _write_json(run_dir / "supervisor-state.json", {"acked_id": f"{run_id}:ack"})
    return runs_dir, run_dir, stale


def _terminal_events(run_dir: Path) -> list[dict]:
    out = []
    for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("kind") == "terminal":
            out.append(event)
    return out


def _invoke(command: str, runs_dir: Path, run_id: str):
    return run_cli(
        ["run", command, run_id, "--runs-dir", str(runs_dir)], env=base_env()
    )


@pytest.mark.parametrize("state,reason", [("done", None), ("failed", "wall_limit")])
@pytest.mark.parametrize("snapshot_kind", ["minimal-running", "whole-running", "queued", "unknown"])
@pytest.mark.parametrize("command", ["status", "cancel"])
def test_nonterminal_status_rewrite_does_not_rewrite_terminal_run(
    tmp_path, monkeypatch, state, reason, snapshot_kind, command
):
    run_id = f"r114-s1-{state}-{snapshot_kind}-{command}"
    runs_dir, run_dir, stale = _make_finished_run(
        tmp_path, monkeypatch, run_id, state=state, reason=reason
    )
    if snapshot_kind == "minimal-running":
        tampered = _stale_running(run_id, _dead_pid(), full=False)
    elif snapshot_kind == "whole-running":
        tampered = dict(stale)
    elif snapshot_kind == "queued":
        tampered = dict(stale)
        tampered["state"] = "queued"
    else:
        tampered = dict(stale)
        tampered["state"] = "unknown"
    _write_json(run_dir / "status.json", tampered)
    status_before = (run_dir / "status.json").read_bytes()
    terminals_before = _terminal_events(run_dir)

    rc, out, raw, err = _invoke(command, runs_dir, run_id)

    assert out is not None, (rc, raw, err)
    assert out.get("state") == state, (rc, out, raw, err)
    if state == "failed":
        assert out.get("reason") == reason, (rc, out, raw, err)
    if command == "cancel":
        assert rc == 0, (rc, out, raw, err)
    else:
        assert rc == (0 if state == "done" else 1), (rc, out, raw, err)
    assert len(_terminal_events(run_dir)) == len(terminals_before), (
        "a second terminal event was appended",
        terminals_before,
        _terminal_events(run_dir),
    )
    assert (run_dir / "status.json").read_bytes() == status_before, (
        f"run {command} rewrote status.json for an already-terminal run"
    )


@pytest.mark.parametrize(
    "forgery",
    ["done-event-patch-corrupt", "forged-terminal-reason", "parseable-done-status"],
)
@pytest.mark.parametrize("command", ["status", "cancel"])
def test_forged_worker_telemetry_cannot_promote_failed_run(
    tmp_path, monkeypatch, forgery, command
):
    run_id = f"r114-m4-{forgery}-{command}"
    original_reason = "wall_limit"
    runs_dir, run_dir, _stale = _make_finished_run(
        tmp_path, monkeypatch, run_id, state="failed", reason=original_reason
    )
    events_path = run_dir / "events.jsonl"

    if forgery == "done-event-patch-corrupt":
        with events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": "done"}) + "\n")
        (run_dir / "patch.diff").write_text(
            "diff --git a/hello.txt b/hello.txt\n"
            "--- a/hello.txt\n+++ b/hello.txt\n"
            "@@ -1 +1 @@\n-hello\n+forged\n",
            encoding="utf-8",
        )
        (run_dir / "status.json").write_bytes(b'{"state": "failed", "broken')
    elif forgery == "forged-terminal-reason":
        with events_path.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "kind": "terminal",
                        "state": "failed",
                        "reason": "model_error",
                    }
                )
                + "\n"
            )
        (run_dir / "status.json").write_bytes(b"not-json")
    else:
        bad = _read_json(run_dir / "status.json")
        bad.update(state="done", reason=None, finished_at=time.time())
        _write_json(run_dir / "status.json", bad)

    rc, out, raw, err = _invoke(command, runs_dir, run_id)

    assert out is not None, (rc, raw, err)
    assert out.get("state") == "failed", (rc, out, raw, err)
    assert out.get("reason") == original_reason, (rc, out, raw, err)
    if command == "cancel":
        assert rc == 0, (rc, out, raw, err)
    else:
        assert rc == 1, (rc, out, raw, err)


# ---------------------------------------------------------------------------
# Alternate attacks (M4): no sidecar and supervisor drain path.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["status", "cancel"])
@pytest.mark.parametrize("forged_kind", ["done-event", "terminal-different-reason"])
def test_legacy_first_terminal_event_wins_over_appended_forgery(
    tmp_path, command, forged_kind
):
    """Without a sidecar, the first terminal event is still the first fact."""
    runs_dir = tmp_path / "runs"
    run_id = f"r114-m4-legacy-{forged_kind}-{command}"
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        run_dir / "brief.json",
        {"run_id": run_id, "task": "t", "repo": str(tmp_path), "wall_minutes": 1},
    )
    (run_dir / "status.json").write_bytes(b"not-json")
    first = {
        "v": 1,
        "id": f"{run_id}:1",
        "seq": 1,
        "ts": time.time(),
        "run_id": run_id,
        "kind": "terminal",
        "state": "failed",
        "reason": "wall_limit",
    }
    if forged_kind == "done-event":
        forged = {"kind": "done"}
    else:
        forged = {
            "v": 1,
            "id": f"{run_id}:99",
            "seq": 99,
            "ts": time.time(),
            "run_id": run_id,
            "kind": "terminal",
            "state": "failed",
            "reason": "model_error",
        }
    (run_dir / "events.jsonl").write_text(
        json.dumps(first) + "\n" + json.dumps(forged) + "\n", encoding="utf-8"
    )
    (run_dir / "patch.diff").write_text(
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n",
        encoding="utf-8",
    )

    rc, out, raw, err = _invoke(command, runs_dir, run_id)

    assert out is not None, (rc, raw, err)
    assert out.get("state") == "failed", (rc, out, raw, err)
    assert out.get("reason") == "wall_limit", (rc, out, raw, err)
    if command == "cancel":
        assert rc == 0, (rc, out, raw, err)
    else:
        assert rc == 1, (rc, out, raw, err)


def test_supervisor_drain_respects_terminal_fact_over_forged_done_status(
    tmp_path, monkeypatch
):
    run_id = "r114-m4-supervisor-fact"
    runs_dir, run_dir, _stale = _make_finished_run(
        tmp_path, monkeypatch, run_id, state="failed", reason="wall_limit"
    )
    (run_dir / "supervisor-state.json").unlink(missing_ok=True)
    bad = _read_json(run_dir / "status.json")
    bad.update(state="done", reason=None, finished_at=time.time())
    _write_json(run_dir / "status.json", bad)
    with (run_dir / "events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "done"}) + "\n")
    (run_dir / "patch.diff").write_text(
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n",
        encoding="utf-8",
    )

    inbox_dir = tmp_path / "inbox"
    summary, rc = supervisor.supervise_once(RunStore(runs_dir), inbox=inbox_dir)

    assert rc == 0, summary
    result = next(
        (r for r in summary.get("results", []) if r.get("run_id") == run_id), None
    )
    assert result is not None, summary
    assert result.get("action") == supervisor.ACTION_ESCALATE, result
    card_path = result.get("card")
    assert isinstance(card_path, str), result
    card = _read_json(Path(card_path))
    assert card.get("reason") == "wall_limit", card
    assert card.get("kind") == "terminal", card



# ---------------------------------------------------------------------------
# S2 (B3): guardian wall clock must not trust worker-writable status.json
# ---------------------------------------------------------------------------

_S2_WALL_S = 7
_S2_TERMINAL_REASONS = ("wall_limit", "timed_out")


def _s2_wait_for(predicate, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
        except Exception:  # noqa: BLE001 - polling helper
            value = None
        last = value
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not reached before timeout; last={last!r}")


def _s2_force_kill(pid: int | None) -> None:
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


def _s2_wait_live_worker_and_command(run_id: str, run_dir: Path) -> tuple[int, int]:
    worker_pid = _s2_wait_for(
        lambda: runner._find_run_worker_pid(run_id, run_dir), timeout=20
    )
    status = _s2_wait_for(
        lambda: (
            data
            if (data := _read_json(run_dir / "status.json")).get("state") == "running"
            and data.get("pid") == worker_pid
            else None
        ),
        timeout=20,
    )
    assert status["pid"] == worker_pid
    command_pid = _s2_wait_for(
        lambda: (
            pid
            if (pid := _read_json(run_dir / "active-command.json").get("pid"))
            and st.pid_alive(pid)
            else None
        ),
        timeout=20,
    )
    return worker_pid, command_pid


def _s2_spawn_fake_holder(run_dir: Path) -> subprocess.Popen:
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


@pytest.mark.parametrize("forgery", ["wall", "started", "done"])
def test_guardian_ignores_forged_status_wall_start_and_done_while_worker_live(
    tmp_path, repo, forgery
):
    """Guardian wall clock and terminal decisions come from manager-owned facts.

    Worker-writable status.json cannot disable the wall (wall_limit_s huge, or
    started_at/worker_started_at far in the future) and cannot make the guardian
    exit early by claiming state=done while the worker is still alive.
    """
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, ["sleep 60"], name=f"s2-{forgery}.json")
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "guardian wall clock authority",
            "--wall-minutes",
            str(_S2_WALL_S / 60.0),
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
        timeout=30,
    )
    assert rc == 0 and out is not None, (rc, raw, err)
    run_id = out["run_id"]
    run_dir = runs_dir / run_id
    worker_pid = command_pid = None
    holder: subprocess.Popen | None = None
    try:
        worker_pid, command_pid = _s2_wait_live_worker_and_command(run_id, run_dir)
        holder = _s2_spawn_fake_holder(run_dir)
        assert holder.poll() is None

        forged = _read_json(run_dir / "status.json")
        if forgery == "wall":
            forged["wall_limit_s"] = 999999
        elif forgery == "started":
            forged["started_at"] = time.time() + 250
            forged["worker_started_at"] = time.time() + 250
        else:
            forged.update(state="done", reason=None, finished_at=time.time())
        _write_json(run_dir / "status.json", forged)
        forged_at = time.monotonic()

        def _observed_terminal():
            # Forged state=done in status.json is itself the attack; only the
            # authoritative terminal fact (or a real failed projection after a
            # wall kill) proves the guardian enforced the wall.
            fact = runner._read_terminal_fact(run_dir, run_id)
            if isinstance(fact, dict) and fact.get("state") in ("done", "failed"):
                return {
                    "kind": "fact",
                    "state": fact.get("state"),
                    "reason": fact.get("reason"),
                }
            data = _read_json(run_dir / "status.json")
            if isinstance(data, dict) and data.get("state") == "failed":
                return {
                    "kind": "status",
                    "state": data.get("state"),
                    "reason": data.get("reason"),
                }
            return None

        observed = _s2_wait_for(
            _observed_terminal, timeout=_S2_WALL_S + 8.0, interval=0.05
        )
        elapsed = time.monotonic() - forged_at
        assert elapsed >= _S2_WALL_S - 2.5, (
            "guardian exited or killed early instead of enforcing the real wall",
            forgery,
            elapsed,
            observed,
        )
        assert elapsed <= _S2_WALL_S + 6.0, (
            "guardian wall kill was not near the real wall",
            forgery,
            elapsed,
            observed,
        )
        assert observed.get("state") == "failed", observed
        assert observed.get("reason") in _S2_TERMINAL_REASONS, observed
        fact = runner._read_terminal_fact(run_dir, run_id)
        assert isinstance(fact, dict), (forgery, observed)
        assert fact.get("state") == "failed", (forgery, fact)
        assert fact.get("reason") in _S2_TERMINAL_REASONS, (forgery, fact)
        fact_status = fact.get("status")
        assert isinstance(fact_status, dict), (forgery, fact)
        assert int(fact_status.get("wall_limit_s", 0) or 0) == _S2_WALL_S, (
            forgery,
            "terminal fact retained a forged wall_limit_s",
            fact,
        )
        final_status = _read_json(run_dir / "status.json")
        assert int(final_status.get("wall_limit_s", 0) or 0) == _S2_WALL_S, (
            forgery,
            "status retained a forged wall_limit_s",
            final_status,
        )
        assert abs(float(final_status.get("started_at", 0)) - time.time()) < 120, (
            forgery,
            "status retained a future/forged started_at",
            final_status,
        )
        assert not st.pid_alive(worker_pid), (
            forgery,
            "worker survived wall kill",
            worker_pid,
        )
        assert not st.pid_alive(command_pid), (
            forgery,
            "command survived wall kill",
            command_pid,
        )
        assert holder.poll() is not None and not st.pid_alive(holder.pid), (
            forgery,
            "holder survived wall kill",
            holder.pid,
        )
    finally:
        _s2_force_kill(worker_pid)
        _s2_force_kill(command_pid)
        if holder is not None:
            _s2_force_kill(holder.pid)
