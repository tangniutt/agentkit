# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Live wiring: the supervisor brake observer must emit into the log brake_report reads.

Context (0.3.33): ``ExternalBrakeObserver`` shipped and its unit behaviour is covered by
``tests/test_external_brake_signals.py``, but a first live claude_code task (tcef62b,
29 rounds) had ZERO ``brake`` / ``core_edit`` events in ``.agentkit/logs/events-tcef62b.jsonl``.

Inventory intent:
- a real dispatch config (``load_config`` on a repo with no ``[worker]`` table) must still
  yield an observer: the thresholds fall back to the same worker defaults the builtin loop
  uses, so the observer is not silently disabled by an empty config section;
- a simulated supervisor loop (watchdog thread polling while an external worker increments
  rounds and writes a core file) must land ``core_edit_observed`` in the exact file
  ``eval.brake_report`` scans (``<root>/.agentkit/logs/events-<tid>.jsonl``);
- the same holds for the record-only ``core_edit_brake`` and for ``brake_observer_started``.

On a pristine 0.3.33 tree the defaults fallback is missing, so the observer factory returns
None and every test below fails on ``assert obs is not None``.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentkit.config import load_config  # noqa: E402
from agentkit.events import EventLog, log_path, read_events  # noqa: E402
from agentkit.tasks import external_brake_observer  # noqa: E402


def _git(wt: Path, *args: str) -> None:
    # The agentkit worker guard exports GIT_CONFIG_* (a hooksPath that refuses commits); the
    # fixture builds its own throwaway repo, so run git without that injected config.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")}
    subprocess.run(["git", "-C", str(wt), *args], check=True, capture_output=True, env=env)


def _repo(tmp_path: Path) -> Path:
    """A tiny real repo: a committed base file plus an (empty) .agentkit state dir."""
    repo = tmp_path / "repo"
    (repo / "agentkit").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / ".agentkit").mkdir()
    (repo / "agentkit" / "base.py").write_text("BASE = 1\n", encoding="utf-8")
    (repo / "tests" / "test_base.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


class FakeExternalWorker:
    """Stand-in for a claude_code backend: only the surface run_task's observer touches."""

    def __init__(self):
        self.rounds = 0


def test_real_dispatch_config_starts_observer(tmp_path):
    """A repo config without a [worker] table must not disable the observer (0.3.33 bug)."""
    repo = _repo(tmp_path)
    (repo / ".agentkit" / "config.toml").write_text("[tasks]\nconcurrency = 1\n", encoding="utf-8")
    cfg = load_config(repo)
    assert "core_edit_steer" not in (cfg.get("worker") or {})  # the empty-section case
    worker = FakeExternalWorker()
    obs = external_brake_observer(repo, "t0abcde", repo, cfg, backend="claude_code",
                                  events=EventLog(repo, "t0abcde", "task"),
                                  rounds=lambda: worker.rounds,
                                  stop=lambda reason: None, goal="edit agentkit/base.py")
    assert obs is not None, "observer disabled by a config that never set [worker] thresholds"
    # The fallback is the same threshold the builtin loop applies by default.
    from agentkit.worker import CORE_EDIT_STEER, CORE_EDIT_STOP

    assert obs.steer_at == CORE_EDIT_STEER
    assert obs.stop_at == CORE_EDIT_STOP


def test_zero_still_disables_observer(tmp_path):
    """An explicit ``0`` is the documented off switch and must keep working."""
    repo = _repo(tmp_path)
    cfg = {"worker": {"core_edit_steer": 0, "core_edit_stop": 0}}
    obs = external_brake_observer(repo, "t0abcde", repo, cfg, backend="claude_code",
                                  events=EventLog(repo, "t0abcde", "task"),
                                  rounds=lambda: 0, goal="")
    assert obs is None


def _run_supervisor_loop(tmp_path: Path, tid: str, *, rounds_limit: int = 30):
    """Simulated supervisor: a watchdog thread polls the observer while an external worker
    advances its round counter; after the loop the task would be verified as usual."""
    repo = _repo(tmp_path)
    cfg = load_config(repo)  # exactly what run_task hands the observer
    worker = FakeExternalWorker()
    events = EventLog(repo, tid, "task")
    stopped = []
    obs = external_brake_observer(repo, tid, repo, cfg, backend="claude_code", events=events,
                                  rounds=lambda: worker.rounds,
                                  stop=lambda reason: stopped.append(reason),
                                  goal="edit agentkit/base.py")
    assert obs is not None
    events.emit("brake_observer_started", step=worker.rounds, component="supervisor",
                core_edit_steer=obs.steer_at, core_edit_stop=obs.stop_at)
    done = threading.Event()

    def watchdog():
        while not done.is_set():
            obs.poll()
            time.sleep(0.02)

    th = threading.Thread(target=watchdog, daemon=True)
    th.start()
    try:
        # First turns: the worker only reads. Then it makes one core (non-test) edit.
        for _ in range(3):
            worker.rounds += 1
            time.sleep(0.05)
        (repo / "agentkit" / "feature.py").write_text("X = 1\n", encoding="utf-8")
        for _ in range(rounds_limit):
            worker.rounds += 1
            time.sleep(0.05)
    finally:
        done.set()
        th.join(timeout=5)
    return repo, tid, stopped


def test_supervisor_loop_emits_core_edit_observed_into_report_log(tmp_path):
    repo, tid, _ = _run_supervisor_loop(tmp_path, "t0abcde")
    path = log_path(repo, tid)
    assert path == repo / ".agentkit" / "logs" / f"events-{tid}.jsonl"
    names = [e["event"] for e in read_events(repo, tid)]
    assert "core_edit_observed" in names, names
    assert names.count("core_edit_observed") == 1
    ev = next(e for e in read_events(repo, tid) if e["event"] == "core_edit_observed")
    assert ev["component"] == "supervisor"
    assert ev["path"].endswith("agentkit/feature.py")


def test_supervisor_loop_counts_into_brake_report(tmp_path):
    """The report must see the supervisor events; they are in the file it already scans."""
    from eval.brake_report import scan

    repo, tid, _ = _run_supervisor_loop(tmp_path, "t0abcde")
    tdir = repo / ".agentkit" / "tasks" / tid
    tdir.mkdir(parents=True)
    (tdir / "task.json").write_text(
        '{"id": "%s", "rounds": 30, "status": "done", "backend": "claude_code"}' % tid,
        encoding="utf-8")
    rep = scan(repo / ".agentkit")
    by_id = {t["id"]: t for t in rep["tasks"]}
    assert tid in by_id, rep
    names = [e["event"] for e in read_events(repo, tid)]
    assert "brake_observer_started" in names


def test_brake_emitted_when_no_core_edit(tmp_path):
    """No core edit at all: the record-only steer brake must land in the same log."""
    repo = _repo(tmp_path)
    cfg = load_config(repo)
    worker = FakeExternalWorker()
    obs = external_brake_observer(repo, "t0abcde", repo, cfg, backend="claude_code",
                                  events=EventLog(repo, "t0abcde", "task"),
                                  rounds=lambda: worker.rounds,
                                  stop=lambda reason: None, goal="edit agentkit/base.py")
    assert obs is not None
    (repo / "tests" / "test_extra.py").write_text("def test_y():\n    pass\n", encoding="utf-8")
    worker.rounds = obs.steer_at - 1
    obs.poll()
    assert "core_edit_brake" not in [e["event"] for e in read_events(repo, "t0abcde")]
    worker.rounds = obs.steer_at
    obs.poll()
    ev = next(e for e in read_events(repo, "t0abcde") if e["event"] == "core_edit_brake")
    assert ev["injected"] is False and ev["midrun_steer_supported"] is False
    assert ev["rounds"] == obs.steer_at
