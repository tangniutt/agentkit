"""Regression tests for issue #114 slices L3 (cancel mid-start) and L4
(worker restart of terminal runs).

L3: if a terminal fact lands while ``run start`` is still in flight, the start
result must reflect the on-disk terminal state instead of returning
``state: "running"``.  A normal start without cancellation still returns
running.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import base_env, write_stub

from agentkit import runner
from agentkit.store import RunStore


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, sort_keys=True), encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class _FakeProc:
    pid = 999_999
    ak_worker_pid = 999_999

    def poll(self):
        return None


def test_start_result_matches_cancel_landing_before_worker_spawn(
    tmp_path, repo, monkeypatch
):
    """Cancel wins after the run dir is visible but before the worker spawns."""
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    started = threading.Event()
    release = threading.Event()
    seen: dict[str, str] = {}
    result_box: dict[str, object] = {}

    def _fake_ensure(store_arg, run_id, **kwargs):
        seen["run_id"] = run_id
        started.set()
        if not release.wait(10):
            raise RuntimeError("timed out waiting for simulated cancel")
        fact = runner._read_terminal_fact(store_arg.run_dir(run_id), run_id)
        if fact is not None:
            return runner._terminal_status_from_fact(
                fact, runner._read_status_safe(store_arg.run_dir(run_id), run_id)
            )
        return kwargs.get("status") or {}

    monkeypatch.setattr(runner, "_ensure_worker_started", _fake_ensure)
    monkeypatch.setattr(runner, "_invoke_supervisor", lambda store_arg: None)

    def _start():
        try:
            result_box["result"] = runner.start_run(
                store,
                repo=str(repo),
                task="cancel lands before worker spawn",
                wall_minutes=1,
                stub_transcript=str(
                    write_stub(tmp_path, ["sleep 0"], name="l3-before.json")
                ),
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced by assertion
            result_box["error"] = exc

    thread = threading.Thread(target=_start, daemon=True)
    thread.start()
    assert started.wait(10), "start_run never reached the spawn window"
    run_id = seen["run_id"]
    cancel_view, cancel_rc = runner.cancel_run(store, run_id)
    assert cancel_rc == 0, cancel_view
    release.set()
    thread.join(timeout=15)
    assert not thread.is_alive(), "start_run did not return after cancel"
    assert "error" not in result_box, result_box.get("error")

    result, rc = result_box["result"]  # type: ignore[misc]
    assert rc == 0, result
    run_dir = store.run_dir(run_id)
    on_disk = _read_json(run_dir / "status.json")
    assert on_disk["state"] == "failed", on_disk
    assert on_disk["reason"] == "cancelled", on_disk
    assert result["state"] == on_disk["state"], (result, on_disk)
    assert result["state"] != "running"


def test_start_result_matches_cancel_landing_during_worker_spawn(
    tmp_path, repo, monkeypatch
):
    """Cancel lands while start is inside the spawn path."""
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    spawned: list[str] = []

    def _fake_guardian(store_arg, run_id, brief):
        return _FakeProc()

    def _fake_spawn_worker(store_arg, run_id, **kwargs):
        spawned.append(run_id)
        view, cancel_rc = runner.cancel_run(store_arg, run_id)
        assert cancel_rc == 0, view
        return _FakeProc()

    monkeypatch.setattr(runner, "_spawn_guardian", _fake_guardian)
    monkeypatch.setattr(runner, "_spawn_worker", _fake_spawn_worker)
    monkeypatch.setattr(runner, "_invoke_supervisor", lambda store_arg: None)

    result, rc = runner.start_run(
        store,
        repo=str(repo),
        task="cancel lands during worker spawn",
        wall_minutes=1,
        stub_transcript=str(write_stub(tmp_path, ["sleep 0"], name="l3-spawn.json")),
    )

    assert rc == 0, result
    assert spawned, "test never entered worker spawn"
    run_dir = store.run_dir(result["run_id"])
    on_disk = _read_json(run_dir / "status.json")
    assert on_disk["state"] == "failed", on_disk
    assert on_disk["reason"] == "cancelled", on_disk
    assert result["state"] == on_disk["state"], (result, on_disk)
    assert result["state"] != "running"


def test_start_result_running_without_cancel_control(tmp_path, repo, monkeypatch):
    """A normal start with no terminal fact still returns running."""
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)

    def _noop_ensure(store_arg, run_id, **kwargs):
        return runner._read_status_safe(store_arg.run_dir(run_id), run_id)

    monkeypatch.setattr(runner, "_ensure_worker_started", _noop_ensure)

    result, rc = runner.start_run(
        store,
        repo=str(repo),
        task="normal start control",
        wall_minutes=1,
        stub_transcript=str(write_stub(tmp_path, ["sleep 0"], name="l3-control.json")),
    )

    assert rc == 0, result
    run_dir = store.run_dir(result["run_id"])
    on_disk = _read_json(run_dir / "status.json")
    assert on_disk["state"] == "running", on_disk
    assert result["state"] == "running", result
    assert runner._read_terminal_fact(run_dir, result["run_id"]) is None


# ---------------------------------------------------------------------------
# L4: a manually restarted worker must never re-run a terminal run
# ---------------------------------------------------------------------------


def _events(run_dir: Path) -> list[dict]:
    path = run_dir / "events.jsonl"
    out: list[dict] = []
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            out.append(event)
    return out


def _corrupt_status_to_running(run_dir: Path, run_id: str) -> None:
    status = _read_json(run_dir / "status.json")
    status.update(
        {
            "run_id": run_id,
            "state": "running",
            "reason": None,
            "pid": None,
            "finished_at": None,
        }
    )
    status.pop("elapsed_s", None)
    _write_json(run_dir / "status.json", status)


def _make_guard_run(tmp_path: Path, run_id: str, evidence: str) -> tuple[Path, Path]:
    """Build a non-terminal-looking run dir carrying optional terminal proof."""
    runs_dir = tmp_path / "runs"
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    _write_json(
        run_dir / "brief.json",
        {
            "run_id": run_id,
            "task": "t",
            "repo": str(tmp_path),
            "worktree": str(tmp_path),
            "base_sha": "0" * 40,
            "wall_minutes": 1,
            "wall_limit_s": 3600,
        },
    )
    _write_json(
        run_dir / "status.json",
        {
            "run_id": run_id,
            "state": "running",
            "step": 0,
            "wall_limit_s": 3600,
            "reason": None,
            "started_at": now,
            "key_mode": "none",
        },
    )
    events: list[dict] = [{"seq": 1, "ts": now, "kind": "started", "reason": None}]
    if evidence == "terminal-fact":
        _write_json(
            run_dir / "terminal.json",
            {
                "v": 1,
                "kind": "terminal",
                "run_id": run_id,
                "state": "done",
                "reason": None,
                "ts": now,
                "status": {"run_id": run_id, "state": "done", "reason": None},
            },
        )
    elif evidence == "events-terminal-done":
        events.append({"seq": 2, "ts": now, "kind": "terminal", "state": "done", "reason": None})
    elif evidence == "events-done":
        events.append({"seq": 2, "ts": now, "kind": "done", "reason": None})
    elif evidence == "events-failed":
        events.append({"seq": 2, "ts": now, "kind": "failed", "reason": "boom"})
    elif evidence == "events-cancelled":
        events.append({"seq": 2, "ts": now, "kind": "cancelled", "reason": "cancelled"})
    elif evidence != "none":
        raise AssertionError(f"unknown evidence kind: {evidence}")
    (run_dir / "events.jsonl").write_text(
        "".join(json.dumps(e, sort_keys=True) + "\n" for e in events),
        encoding="utf-8",
    )
    return runs_dir, run_dir


class _ReachedWorker(BaseException):
    """Sentinel proving worker_main got past the terminal guard."""


@pytest.mark.parametrize(
    "evidence",
    [
        "terminal-fact",
        "events-terminal-done",
        "events-done",
        "events-failed",
        "events-cancelled",
    ],
)
def test_worker_main_refuses_durable_terminal_evidence(
    tmp_path, monkeypatch, evidence
):
    run_id = f"r114-l4-{evidence}"
    runs_dir, run_dir = _make_guard_run(tmp_path, run_id, evidence)
    before_events = _events(run_dir)
    before_status = (run_dir / "status.json").read_bytes()
    called: list[bool] = []

    def _fake_build_model(*args, **kwargs):
        called.append(True)
        raise _ReachedWorker()

    monkeypatch.setattr(runner, "build_model", _fake_build_model)
    # worker_main normally makes the calling process a child subreaper.  This
    # is an in-process unit test, so keep that global process state out of the
    # pytest parent (and out of later tests that inspect child zombies).
    monkeypatch.setattr(runner.st, "set_child_subreaper", lambda *a, **k: None)

    try:
        rc = runner.worker_main(runs_dir, run_id)
    except _ReachedWorker:
        pytest.fail("worker_main entered model setup despite durable terminal evidence")

    assert not called, "terminal worker re-entered the agent/model path"
    assert rc != 0, "terminal worker restart must be refused (non-zero)"
    after_events = _events(run_dir)
    assert after_events == before_events
    assert not any(
        e.get("kind") in ("submitted", "done")
        for e in after_events[len(before_events):]
    )
    # The guard must not rewrite the corrupted status projection either.
    assert (run_dir / "status.json").read_bytes() == before_status


def test_worker_main_non_terminal_control_reaches_worker_path(tmp_path, monkeypatch):
    run_id = "r114-l4-control"
    runs_dir, run_dir = _make_guard_run(tmp_path, run_id, "none")
    called: list[bool] = []

    def _fake_build_model(*args, **kwargs):
        called.append(True)
        raise _ReachedWorker()

    monkeypatch.setattr(runner, "build_model", _fake_build_model)
    monkeypatch.setattr(runner.st, "set_child_subreaper", lambda *a, **k: None)

    with pytest.raises(_ReachedWorker):
        runner.worker_main(runs_dir, run_id)

    assert called, "non-terminal run was wrongly refused by worker_main"


def test_manual_worker_cli_refuses_terminal_run_and_appends_no_events(tmp_path, repo):
    """Exact L4 reproduction: corrupt a done run's status, restart --worker."""
    from conftest import NEXT, base_env, start_with_stub, wait_terminal

    run_id, runs_dir, env = start_with_stub(
        tmp_path,
        repo,
        [
            "printf 'changed\\n' >> hello.txt",
            "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
    )
    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "done", final
    run_dir = runs_dir / run_id
    before = _events(run_dir)
    assert any(e.get("kind") in ("terminal", "done") for e in before), before

    # Corrupt status back to non-terminal and remove the immutable terminal
    # fact: the terminal event record is now the only durable proof.  A buggy
    # worker guard that only checks status.json will run the agent again.
    _corrupt_status_to_running(run_dir, run_id)
    (run_dir / "terminal.json").unlink(missing_ok=True)
    status_before = (run_dir / "status.json").read_bytes()

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "agentkit.runner",
            "--worker",
            "--runs-dir",
            str(runs_dir),
            "--run-id",
            run_id,
        ],
        env=env,
        cwd=str(NEXT),
        capture_output=True,
        text=True,
        timeout=30,
        # The manual worker is the exact L4 reproduction; keep it in its own
        # session so this test also works against the buggy pre-fix worker
        # (which otherwise reaps every process in its caller's session).
        start_new_session=True,
    )

    after = _events(run_dir)
    assert after == before, (proc.returncode, proc.stdout, proc.stderr, after[len(before):])
    assert proc.returncode != 0, (proc.returncode, proc.stdout, proc.stderr)
    assert "terminal" in (proc.stdout + proc.stderr).lower(), (proc.stdout, proc.stderr)
    assert (run_dir / "status.json").read_bytes() == status_before


def test_manual_worker_does_not_kill_callers_process_group(tmp_path):
    """A worker launched outside a new session must not reap its caller's session."""
    run_id = "r114-l4-session"
    runs_dir = tmp_path / "runs"
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    stub = write_stub(
        tmp_path,
        ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="l4-session.json",
    )
    now = time.time()
    _write_json(
        run_dir / "brief.json",
        {
            "run_id": run_id,
            "task": "t",
            "repo": str(worktree),
            "worktree": str(worktree),
            "base_sha": "0" * 40,
            "wall_minutes": 1,
            "wall_limit_s": 3600,
            "stub_transcript": str(stub),
        },
    )
    _write_json(
        run_dir / "status.json",
        {
            "run_id": run_id,
            "state": "running",
            "step": 0,
            "wall_limit_s": 3600,
            "reason": None,
            "started_at": now,
            "started_at_marker": now,
            "launch_state": "started",
            "worker_started": True,
            "key_mode": "none",
        },
    )
    (run_dir / "events.jsonl").write_text("", encoding="utf-8")

    marker = tmp_path / "caller-survived.txt"
    probe = r'''
import os
import subprocess
import sys
import time
from pathlib import Path

runs_dir, run_id, marker, python_exe = sys.argv[1:5]
sibling = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
worker = subprocess.run(
    [python_exe, "-m", "agentkit.runner", "--worker", "--runs-dir", runs_dir, "--run-id", run_id],
    timeout=25,
)
alive = sibling.poll() is None
Path(marker).write_text(
    f"worker_rc={worker.returncode} sibling_alive={alive} sid={os.getsid(0)} pid={os.getpid()}",
    encoding="utf-8",
)
try:
    sibling.kill()
    sibling.wait(timeout=5)
except OSError:
    pass
'''
    helper = subprocess.Popen(
        [
            sys.executable,
            "-c",
            probe,
            str(runs_dir),
            run_id,
            str(marker),
            sys.executable,
        ],
        env=base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)}),
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, stderr = helper.communicate(timeout=28)
    except subprocess.TimeoutExpired:
        helper.kill()
        stdout, stderr = helper.communicate()
        pytest.fail(f"session probe hung: stdout={stdout!r} stderr={stderr!r}")

    assert marker.exists(), (
        "worker killed its caller's process group/session",
        helper.returncode,
        stdout,
        stderr,
    )
    info = marker.read_text(encoding="utf-8")
    assert helper.returncode == 0, (helper.returncode, info, stdout, stderr)
    assert "sibling_alive=True" in info, info
