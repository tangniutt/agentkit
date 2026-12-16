# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Brake signals for external (claude_code / codex / ...) backends, supervisor side.

Inventory intent:
- the supervisor observes the worktree diff of an external-backend run and emits
  ``core_edit_observed`` on the first non-test file change (exactly once);
- at ``core_edit_steer`` rounds with no core edit it emits ``core_edit_brake`` and
  marks the event as record-only (external backends cannot take a mid-run message);
- a hard stop happens only when ``core_edit_stop`` is enabled AND a safe kill is
  available; otherwise the event says why the stop was skipped;
- a test-file-only edit is not a core edit and buys ``test_edit_grace`` rounds once;
- an early core edit means no brake at all;
- ``eval.brake_report`` counts the supervisor-emitted events as real brakes.

On pristine 0.3.32 ``agentkit.tasks.ExternalBrakeObserver`` does not exist, so
import collection fails.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentkit.events import EventLog, read_events  # noqa: E402
from agentkit.tasks import ExternalBrakeObserver, external_brake_observer  # noqa: E402


def _git(wt: Path, *args: str) -> None:
    # The agentkit worker guard exports GIT_CONFIG_* (a hooksPath that refuses commits); a test
    # fixture must build its own throwaway repo, so run git without that injected config.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")}
    subprocess.run(["git", "-C", str(wt), *args], check=True, capture_output=True, env=env)


def _repo(tmp_path: Path) -> Path:
    """A tiny real git worktree with one committed base file."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q")
    _git(wt, "config", "user.email", "t@example.com")
    _git(wt, "config", "user.name", "t")
    (wt / "README.md").write_text("base\n", encoding="utf-8")
    (wt / "agentkit").mkdir()
    (wt / "agentkit" / "base.py").write_text("BASE = 1\n", encoding="utf-8")
    (wt / "tests").mkdir()
    (wt / "tests" / "test_base.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "base")
    return wt


def _observer(tmp_path: Path, wt: Path, *, rounds=None, worker=None, stoppable=True):
    root = tmp_path
    events = EventLog(root, "t001", "task")
    clock = {"rounds": 0 if rounds is None else rounds}
    cfg = {"worker": dict({"core_edit_steer": 15, "core_edit_stop": 25, "test_edit_grace": 5},
                          **(worker or {}))}
    stopped = []
    obs = ExternalBrakeObserver(root, "t001", wt, cfg, events,
                                rounds=lambda: clock["rounds"],
                                stop=(lambda reason: stopped.append(reason)) if stoppable else None)
    return obs, clock, stopped, root


def _names(root: Path) -> list[str]:
    return [e["event"] for e in read_events(root, "t001")]


def _event(root: Path, name: str) -> dict:
    for e in read_events(root, "t001"):
        if e["event"] == name:
            return e
    raise AssertionError(f"no {name} event; got {_names(root)}")


# ---------------------------------------------------------------- observation


def test_no_events_before_any_change(tmp_path):
    wt = _repo(tmp_path)
    obs, clock, stopped, root = _observer(tmp_path, wt)
    clock["rounds"] = 3
    obs.poll()
    assert _names(root) == []


def test_first_core_edit_emits_core_edit_observed_once(tmp_path):
    wt = _repo(tmp_path)
    obs, clock, stopped, root = _observer(tmp_path, wt)
    (wt / "agentkit" / "feature.py").write_text("X = 1\n", encoding="utf-8")
    clock["rounds"] = 4
    obs.poll()
    obs.poll()
    assert _names(root).count("core_edit_observed") == 1
    ev = _event(root, "core_edit_observed")
    assert ev["path"].endswith("agentkit/feature.py")
    assert ev["files"] >= 1


def test_core_edit_early_means_no_brake(tmp_path):
    wt = _repo(tmp_path)
    obs, clock, stopped, root = _observer(tmp_path, wt)
    (wt / "agentkit" / "feature.py").write_text("X = 1\n", encoding="utf-8")
    clock["rounds"] = 2
    obs.poll()
    for r in (3, 10, 24, 25, 60):
        clock["rounds"] = r
        obs.poll()
    names = _names(root)
    assert "core_edit_brake" not in names
    assert "core_edit_stop" not in names
    assert stopped == []


def test_test_file_only_edit_is_not_a_core_edit(tmp_path):
    wt = _repo(tmp_path)
    obs, clock, stopped, root = _observer(tmp_path, wt)
    (wt / "tests" / "test_new.py").write_text("def test_y():\n    assert True\n", encoding="utf-8")
    clock["rounds"] = 15
    obs.poll()
    names = _names(root)
    assert "core_edit_observed" not in names
    assert names.count("core_edit_brake") == 1


# ---------------------------------------------------------------- brake events


def test_brake_emitted_at_steer_threshold_and_recorded_only(tmp_path):
    wt = _repo(tmp_path)
    obs, clock, stopped, root = _observer(tmp_path, wt)
    clock["rounds"] = 14
    obs.poll()
    assert "core_edit_brake" not in _names(root)
    clock["rounds"] = 15
    obs.poll()
    ev = _event(root, "core_edit_brake")
    assert ev["rounds"] == 15
    assert ev["limit"] == 15
    # external backends take no mid-run message: the event must say so explicitly
    assert ev["injected"] is False
    assert ev["midrun_steer_supported"] is False
    clock["rounds"] = 16
    obs.poll()
    assert _names(root).count("core_edit_brake") == 1


def test_brake_event_counted_by_brake_report(tmp_path):
    """Requirement 2: the offline report must see the supervisor's real brake counts."""
    from eval.brake_report import scan

    wt = _repo(tmp_path)
    obs, clock, stopped, root = _observer(tmp_path, wt)
    clock["rounds"] = 15
    obs.poll()
    tdir = root / ".agentkit" / "tasks" / "t001"
    tdir.mkdir(parents=True)
    (tdir / "task.json").write_text(json.dumps({"id": "t001", "rounds": 15, "status": "done",
                                                "backend": "claude_code"}), encoding="utf-8")
    rep = scan(root / ".agentkit")
    by_id = {t["id"]: t for t in rep["tasks"]}
    assert by_id["t001"]["brakes"]["core_edit_steer"] == 1


# ---------------------------------------------------------------- hard stop


def test_test_edit_grace_defers_stop_once(tmp_path):
    wt = _repo(tmp_path)
    obs, clock, stopped, root = _observer(tmp_path, wt)
    (wt / "tests" / "test_new.py").write_text("def test_y():\n    assert True\n", encoding="utf-8")
    clock["rounds"] = 25
    obs.poll()
    assert "core_edit_stop" not in _names(root)
    clock["rounds"] = 29
    obs.poll()
    assert stopped == []
    clock["rounds"] = 30  # 25 + grace 5
    obs.poll()
    assert stopped == ["no_core_edit"]
    ev = _event(root, "core_edit_stop")
    assert ev["error_code"] == "AK-WORKER-NO-CORE-EDIT"


def test_no_stop_when_backend_kill_unavailable(tmp_path):
    wt = _repo(tmp_path)
    obs, clock, stopped, root = _observer(tmp_path, wt, stoppable=False)
    clock["rounds"] = 40
    obs.poll()
    ev = _event(root, "core_edit_stop")
    assert ev["stop_skipped"] is True
    assert ev["error_code"] == "AK-WORKER-NO-CORE-EDIT"


def test_no_stop_when_core_edit_stop_disabled(tmp_path):
    wt = _repo(tmp_path)
    obs, clock, stopped, root = _observer(tmp_path, wt, worker={"core_edit_stop": 0})
    clock["rounds"] = 80
    obs.poll()
    names = _names(root)
    assert "core_edit_stop" not in names
    assert "core_edit_brake" in names
    assert stopped == []


# ---------------------------------------------------------------- wiring


def test_observer_is_external_backend_only(tmp_path):
    wt = _repo(tmp_path)
    root = tmp_path
    cfg = {"worker": {"core_edit_steer": 15}}
    assert external_brake_observer(root, "t001", wt, cfg, backend="builtin",
                                   events=EventLog(root, "t001", "task"), rounds=lambda: 0) is None
    obs = external_brake_observer(root, "t001", wt, cfg, backend="claude_code",
                                  events=EventLog(root, "t001", "task"), rounds=lambda: 0)
    assert isinstance(obs, ExternalBrakeObserver)


def test_observer_disabled_when_both_thresholds_zero(tmp_path):
    wt = _repo(tmp_path)
    root = tmp_path
    cfg = {"worker": {"core_edit_steer": 0, "core_edit_stop": 0}}
    assert external_brake_observer(root, "t001", wt, cfg, backend="claude_code",
                                   events=EventLog(root, "t001", "task"), rounds=lambda: 0) is None
