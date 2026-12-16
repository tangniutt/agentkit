"""Helped-recall recording: a done+verified task keeps the memory ids its pack carried.

The semantic/"helped" recall arms are gated behind eval because no helped signal is recorded
today. This slice records the signal into the task record (``helped_candidates``) and exposes a
dead-weight/helped cross-tab in ``eval.recall_measure``. It changes no ranking.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from agentkit import tasks

ROOT = Path(__file__).resolve().parents[1]


def _mk(root: Path, tid: str, *, status="done", verdict="pass", checks=None, kept=None,
        pack=True, report=True) -> Path:
    d = root / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True, exist_ok=True)
    rec = {"id": tid, "status": status, "verdict": verdict}
    (d / "task.json").write_text(json.dumps(rec), encoding="utf-8")
    if report:
        checks = checks if checks is not None else [{"cmd": "pytest", "result": "pass", "exit": 0}]
        (d / "report.json").write_text(json.dumps({"verdict": verdict, "checks": checks}),
                                       encoding="utf-8")
    if pack:
        kept = kept if kept is not None else [
            {"zone": "memory", "id": "mem-helped-1", "tokens": 10, "level": "L2", "must": False},
            {"zone": "memory", "id": "mem-helped-1!index", "tokens": 5, "level": "index", "must": True},
            {"zone": "memory", "id": "mem-helped-2", "tokens": 10, "level": "L2", "must": False},
            {"zone": "project", "id": "rule-1", "tokens": 10, "level": "L2", "must": True},
            {"zone": "procedures", "id": "proc-1", "tokens": 10, "level": "L2", "must": False},
        ]
        (d / "pack.json").write_text(json.dumps({"enabled": True, "kept": kept}), encoding="utf-8")
    return d


def _read(root: Path, tid: str) -> dict:
    return json.loads((root / ".agentkit" / "tasks" / tid / "task.json").read_text(encoding="utf-8"))


def test_done_passing_task_records_helpers(tmp_path):
    _mk(tmp_path, "t0a00001")
    got = tasks.record_helped_candidates(tmp_path, "t0a00001")
    assert got is not None
    rec = _read(tmp_path, "t0a00001")
    ids = [c["id"] for c in rec["helped_candidates"]]
    # exactly the kept, zone=memory items; the memory index pointer and non-memory zones are out
    assert ids == ["mem-helped-1", "mem-helped-2"]
    assert all(c["verdict"] == "pass" for c in rec["helped_candidates"])


def test_needs_review_counts_only_when_every_check_passed(tmp_path):
    _mk(tmp_path, "t0a00002", verdict="needs_review")
    tasks.record_helped_candidates(tmp_path, "t0a00002")
    rec = _read(tmp_path, "t0a00002")
    assert rec["helped_candidates"][0]["verdict"] == "needs_review"

    _mk(tmp_path, "t0a00003", verdict="needs_review",
        checks=[{"cmd": "pytest", "result": "fail", "exit": 1}])
    tasks.record_helped_candidates(tmp_path, "t0a00003")
    assert "helped_candidates" not in _read(tmp_path, "t0a00003")


def test_failing_task_records_none(tmp_path):
    _mk(tmp_path, "t0a00004", status="failed", verdict="fail",
        checks=[{"cmd": "pytest", "result": "fail", "exit": 1}])
    tasks.record_helped_candidates(tmp_path, "t0a00004")
    assert "helped_candidates" not in _read(tmp_path, "t0a00004")


def test_missing_pack_records_empty_list(tmp_path):
    _mk(tmp_path, "t0a00005", pack=False)
    tasks.record_helped_candidates(tmp_path, "t0a00005")
    # a verified task with no manifest still records the (empty) signal: "nothing was in the pack"
    assert _read(tmp_path, "t0a00005")["helped_candidates"] == []


def test_recall_measure_reports_helped_cross_tab(tmp_path):
    sys.path.insert(0, str(ROOT))
    from eval import recall_measure

    _mk(tmp_path, "t0a00001")
    got = recall_measure.helped_counts(tmp_path)
    assert got["tasks_with_candidates"] == 0  # not recorded yet
    tasks.record_helped_candidates(tmp_path, "t0a00001")
    got = recall_measure.helped_counts(tmp_path)
    assert got["tasks_with_candidates"] == 1
    assert got["counts"]["mem-helped-1"] == 1
    assert got["counts"]["mem-helped-2"] == 1

    # the cross-tab is honest about a missing store and about the sample size
    root = tmp_path / "bare"
    root.mkdir()
    empty = recall_measure.helped_counts(root)
    assert empty["tasks_with_candidates"] == 0
    cross = recall_measure.helped_cross_tab(tmp_path, ["mem-helped-1", "mem-dead"], [])
    assert cross["helped"] == ["mem-helped-1"]
    assert cross["never_helped"] == ["mem-dead"]
    assert cross["small_n"] is True
