# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Fixture-event tests for ``eval.brake_live_stats`` (no model, no network)."""
from __future__ import annotations

import json

from eval import brake_live_stats as bls


def _write_task(root, tid, *, status="done", rounds=30, verdict=None, backend="claude_code"):
    tdir = root / "tasks" / tid
    tdir.mkdir(parents=True)
    (tdir / "task.json").write_text(json.dumps({
        "id": tid, "status": status, "rounds": rounds, "backend": backend, "goal": "x",
    }), encoding="utf-8")
    if verdict:
        (tdir / "report.json").write_text(json.dumps({"verdict": verdict}), encoding="utf-8")


def _write_events(root, tid, records):
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(dict(rec, run_id=rec.get("run_id", tid))) for rec in records]
    (logs / f"events-{tid}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _start(step=0, steer=15, stop=25):
    return {"ts": 1.0, "step": step, "component": "supervisor",
            "event": "brake_observer_started", "core_edit_steer": steer,
            "core_edit_stop": stop, "midrun_steer_supported": False}


def _observed(step):
    return {"ts": 2.0, "step": step, "component": "supervisor",
            "event": "core_edit_observed", "path": "agentkit/x.py", "files": 1,
            "why": "first non-test change"}


def _brake(step=15, rounds=15, limit=15):
    return {"ts": 3.0, "step": step, "component": "supervisor", "event": "core_edit_brake",
            "rounds": rounds, "limit": limit, "injected": False,
            "midrun_steer_supported": False, "record_only": True}


def _stop(step=25, rounds=25, limit=25):
    return {"ts": 4.0, "step": step, "component": "supervisor", "event": "core_edit_stop",
            "error_code": "AK-WORKER-NO-CORE-EDIT", "rounds": rounds, "limit": limit,
            "grace": 0, "stop_skipped": False}


def _resume(step=25):
    return {"ts": 5.0, "step": step, "component": "task", "event": "resumed", "resume": 1}


def test_full_lifecycle_scanned(tmp_path):
    """Stop -> resume -> core edit -> pass is a false fire, with every field filled."""
    _write_task(tmp_path / ".agentkit", "t1", status="done", rounds=40, verdict="pass")
    _write_events(tmp_path / ".agentkit", "t1", [
        _start(0), _observed(10), _brake(), _stop(), _resume(25),
        _start(25), _observed(34),
    ])
    data = bls.scan(tmp_path / ".agentkit")
    t = data["tasks"][0]
    assert t["id"] == "t1"
    assert t["observer_started"] is True
    assert len(t["dispatches"]) == 2
    assert t["core_edit_observed_round"] == 10          # first dispatch, offset from step 0
    assert t["core_edit_after_resume"] is True          # second dispatch saw its edit at 34-25
    assert t["dispatches"][1]["core_edit_round"] == 9
    assert t["brake_round"] == 15 and t["brake_record_only"] is True
    assert t["stop_round"] == 25 and t["stop_code"] == "AK-WORKER-NO-CORE-EDIT"
    assert t["resumed_after_stop"] is True
    assert t["stopped_then"] == "completed"
    assert t["false_fire"] is True
    assert data["false_fire"]["false_fire_rate"] == 1.0
    assert data["aggregate"]["hard_stops"] == 1


def test_stop_without_resume_is_abandoned(tmp_path):
    _write_task(tmp_path / ".agentkit", "t2", status="failed", rounds=25, verdict="fail")
    _write_events(tmp_path / ".agentkit", "t2", [_start(), _observed(5), _stop()])
    t = bls.scan(tmp_path / ".agentkit")["tasks"][0]
    assert t["stopped_then"] == "abandoned"
    assert t["false_fire"] is False


def test_unobserved_task_has_no_counts(tmp_path):
    """A task without ``brake_observer_started`` predates the observer: not recorded, not clean."""
    _write_task(tmp_path / ".agentkit", "t3", status="done", rounds=9, verdict="pass")
    _write_events(tmp_path / ".agentkit", "t3", [{"event": "worker_end", "step": 9}])
    data = bls.scan(tmp_path / ".agentkit")
    t = data["tasks"][0]
    assert t["observer_started"] is False
    assert t["stop_round"] is None and t["brake_round"] is None
    assert any("not recorded" in c for c in data["caveats"])


def test_sensitivity_replays_core_edit_round(tmp_path):
    """An edit at round 12 would have been steered by 10 and stopped by 10, not by 12/20."""
    _write_task(tmp_path / ".agentkit", "t4", status="done", rounds=40, verdict="pass")
    _write_events(tmp_path / ".agentkit", "t4", [_start(), _observed(12)])
    tasks = bls.scan(tmp_path / ".agentkit")["tasks"]
    rows = {(r["steer"], r["stop"]): r for r in bls.threshold_sensitivity(
        tasks, grid=((10, 10), (12, 20), (15, 25)))}
    assert rows[(10, 10)]["would_steer"] == ["t4"]
    assert rows[(10, 10)]["would_stop"] == ["t4"]
    assert rows[(12, 20)]["would_steer"] == ["t4"] and rows[(12, 20)]["would_stop"] == []
    assert rows[(15, 25)]["would_steer"] == [] and rows[(15, 25)]["would_stop"] == []


def test_sensitivity_marks_censored_stop_as_unknown(tmp_path):
    """A stop at 25 with no observed edit: candidate stop 30 is unknown, not 'no'."""
    _write_task(tmp_path / ".agentkit", "t5", status="failed", rounds=25, verdict="fail")
    _write_events(tmp_path / ".agentkit", "t5", [_start(), _stop()])
    tasks = bls.scan(tmp_path / ".agentkit")["tasks"]
    rows = {r["stop"]: r for r in bls.threshold_sensitivity(
        tasks, grid=((15, 25), (15, 30)))}
    assert rows[25]["would_stop"] == ["t5"]
    assert rows[30]["would_stop"] == []
    assert rows[30]["unknown"] == ["t5"]


def test_verdict_keeps_defaults_with_one_stop(tmp_path):
    _write_task(tmp_path / ".agentkit", "t6", status="failed", rounds=25, verdict="fail")
    _write_events(tmp_path / ".agentkit", "t6", [_start(), _observed(8), _brake(), _stop()])
    v = bls.scan(tmp_path / ".agentkit")["verdict"]
    assert v["current"] == "15/25"
    assert v["recommendation"] == "keep 15/25"
    assert v["numbers"]["hard_stops"] == 1
    assert any("below 5" in r for r in v["reasons"])


def test_foreign_run_id_lines_skipped(tmp_path):
    _write_task(tmp_path / ".agentkit", "t7", status="done", rounds=3, verdict="pass")
    _write_events(tmp_path / ".agentkit", "t7", [
        {"event": "core_edit_stop", "step": 4, "run_id": "other"},
        _start(0),
    ])
    t = bls.scan(tmp_path / ".agentkit")["tasks"][0]
    assert t["stop_round"] is None and t["observer_started"] is True
