# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""External-brake steer upgrade: record-only is no longer the only outcome.

An external CLI cannot take a mid-run message, so the brake steer stays
``injected=False`` / ``midrun_steer_supported=False``. But a steer that only
lands in an event log is not a steer: it must be persisted on the task record
so the next segment actually receives it. This file locks that boundary --
and that the upgrade grants no accept/merge/release capability.
"""
from __future__ import annotations

from pathlib import Path

from agentkit import tasks
from agentkit.events import EventLog, read_events


def _repo(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "agentkit").mkdir()
    (wt / "agentkit" / "base.py").write_text("BASE = 1\n", encoding="utf-8")
    return wt


def _observer(tmp_path, wt, queued, *, delivered=False):
    events = EventLog(tmp_path, "t001", "task")
    clock = {"rounds": 0}
    cfg = {"worker": {"core_edit_steer": 15, "core_edit_stop": 25, "test_edit_grace": 5}}
    obs = tasks.ExternalBrakeObserver(
        tmp_path, "t001", wt, cfg, events, rounds=lambda: clock["rounds"],
        stop=lambda reason: None, brake_steer_delivered=delivered,
        queue_steer=(queued.append if queued is not None else None))
    return obs, clock


def test_external_brake_steer_is_queued_for_the_next_segment(tmp_path):
    queued = []
    obs, clock = _observer(tmp_path, _repo(tmp_path), queued)
    clock["rounds"] = 15
    obs.poll()
    assert len(queued) == 1
    assert "core" in queued[0].lower()
    ev = next(e for e in read_events(tmp_path, "t001") if e["event"] == "core_edit_brake")
    assert ev["injected"] is False
    assert ev["midrun_steer_supported"] is False
    assert ev["queued_for_next_segment"] is True
    assert ev["record_only"] is False


def test_external_brake_steer_stays_record_only_when_no_queue_channel(tmp_path):
    """Callers that deliberately have no queue channel keep the honest old record."""
    obs, clock = _observer(tmp_path, _repo(tmp_path), None)
    clock["rounds"] = 15
    obs.poll()
    ev = next(e for e in read_events(tmp_path, "t001") if e["event"] == "core_edit_brake")
    assert ev["record_only"] is True
    assert ev["queued_for_next_segment"] is False
    assert ev["injected"] is False


def test_delivered_brake_steer_is_not_queued_twice(tmp_path):
    queued = []
    obs, clock = _observer(tmp_path, _repo(tmp_path), queued, delivered=True)
    clock["rounds"] = 15
    obs.poll()
    assert queued == []
    assert [e["event"] for e in read_events(tmp_path, "t001")] == []


def test_queued_steer_reaches_the_task_record_without_granting_capability(tmp_path):
    """The manager wiring persists the steer as goal/steering, never as acceptance."""
    wt = _repo(tmp_path)
    t = {"id": "t000001", "status": "running", "goal": "fix add", "steering": [], "backend": "claude_code",
         "checks": ["pytest -q"], "acceptance": {"checks": ["pytest -q"]}}
    tasks.save(tmp_path, t)
    clock = {"rounds": 0}
    obs = tasks.external_brake_observer(
        tmp_path, "t001", wt, {"worker": {"core_edit_steer": 15, "core_edit_stop": 25}},
        backend="claude_code", events=EventLog(tmp_path, "t001", "task"),
        rounds=lambda: clock["rounds"], stop=lambda reason: None,
        queue_steer=lambda text: tasks.steer(tmp_path, "t000001", text))
    clock["rounds"] = 15
    obs.poll()
    fresh = tasks.load(tmp_path, "t000001")
    assert len(fresh["steering"]) == 1 and "STEER:" in fresh["goal"]
    assert fresh["acceptance"] == {"checks": ["pytest -q"]}
    assert "verdict" not in fresh and "accepted" not in fresh and "merged" not in fresh


def test_factory_forwards_the_queue_channel_and_marks_no_new_capability(tmp_path):
    queued = []
    wt = _repo(tmp_path)
    obs = tasks.external_brake_observer(
        tmp_path, "t001", wt, {"worker": {"core_edit_steer": 15, "core_edit_stop": 25}},
        backend="claude_code", events=EventLog(tmp_path, "t001", "task"),
        rounds=lambda: 0, stop=lambda reason: None, queue_steer=queued.append)
    assert obs is not None and callable(obs.queue_steer)
    obs.queue_steer("probe")
    assert queued == ["probe"]
    assert tasks.external_brake_observer(
        tmp_path, "t001", wt, {"worker": {"core_edit_steer": 0, "core_edit_stop": 0}},
        backend="builtin", events=EventLog(tmp_path, "t001", "task"),
        rounds=lambda: 0) is None
