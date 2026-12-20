# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 5c: one handoff/v2 schema + validator + normaliser, wired at the existing
producers (report.json, snapshot.json) behind ``[tasks] handoff_v2`` (default off, byte-identical)."""
import json
import sys
from pathlib import Path

import pytest

from agentkit import handoff as H
from agentkit import report as R
from agentkit import resumepack, tasks

sys.path.insert(0, str(Path(__file__).parent))
import test_task_acceptance_unit as U  # noqa: E402


def test_every_existing_shape_normalises_to_one_valid_record():
    seven = R.structure(status="done", changed_files=["calc.py"], commands_run=[{"cmd": "pytest", "exit": 0}],
                        dead_ends=["regex"], open_questions=["mul?"], next_step="ship")
    packet = {"task_id": "t1", "goal_version": 1, "from_backend": "builtin", "to_backend": "codex",
              "reason": "quota_exhausted", "base_commit": "abc", "acceptance_sha256": "s" * 64,
              "worktree": ".agentkit/worktrees/t1", "diff_sha256": "d", "changed_files": ["calc.py"],
              "checks": [{"cmd": "pytest", "result": "fail"}], "memory_brief_sha256": "m", "decisions": [],
              "unknowns": ["flaky?"], "remaining_budget": {"tokens": 1, "usd": 0, "minutes": 1}}
    shapes = {
        "report": seven,
        "report_json": {"task": "t1", "verdict": "pass", "acceptance_sha256": "a" * 64, "handover": seven},
        "resume": R.handover(seven),
        "snapshot": {"text": "x", "facts": {"status": "stopped", "files_changed": ["calc.py"],
                                            "last_verdict": "fail", "failing_checks": ["pytest -> fail"],
                                            "next_step": "fix", "dead_ends": ["regex"]}},
        "packet": packet,
    }
    for kind, src in shapes.items():
        rec = H.normalize(src, task={"id": "t1", "base": "abc"})
        assert H.is_valid(rec) and rec["schema"] == "handoff/v2" and rec["source"] == kind, (kind, rec)
        assert tuple(rec) == H.KEYS
        assert rec["changed_files"] == ["calc.py"] and rec["task"] == "t1"
    assert H.normalize(shapes["report_json"])["verdict"] == "pass"
    assert H.normalize(shapes["snapshot"])["verdict"] == "fail"
    assert H.normalize(packet)["base"] == "abc" and H.normalize(packet)["open_questions"] == ["flaky?"]


def test_normaliser_never_invents_and_never_raises():
    rec = H.normalize("not a dict")
    assert rec["status"] == "unknown" and rec["changed_files"] == [] and rec["task"] is None
    assert rec["verdict"] is None and rec["next_step"] == ""


@pytest.mark.parametrize("bad", [
    {"schema": "handoff/v1"}, {"source": "chat"}, {"task": ""}, {"changed_files": "calc.py"},
    {"commands_run": [{"cmd": "x", "exit": "0"}]}, {"extra": 1},
])
def test_validator_is_strict(bad):
    rec = H.normalize({})
    rec.update(bad)
    with pytest.raises(ValueError):
        H.validate(rec)
    rec = H.normalize({})
    del rec["next_step"]
    assert not H.is_valid(rec)


def _verify(repo, cfg_text=None):
    base = U._repo(repo)
    if cfg_text is not None:
        (repo / ".agentkit").mkdir(exist_ok=True)
        (repo / ".agentkit" / "config.toml").write_text(cfg_text, encoding="utf-8")
    tid, wt = U._task(repo, base)
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    return tid, wt, tasks.verify_task(repo, tid)


def test_report_producer_adds_handoff_v2_only_when_on(repo):
    tid, _wt, rep = _verify(repo, "[tasks]\nhandoff_v2 = true\n")
    rec = rep["handoff_v2"]
    assert H.is_valid(rec) and rec["source"] == "report_json" and rec["task"] == tid
    assert rec["verdict"] == "pass" and rec["changed_files"] == ["calc.py"] and rec["base"]
    on_disk = json.loads((repo / ".agentkit" / "tasks" / tid / "report.json").read_text())
    assert on_disk["handoff_v2"]["schema"] == "handoff/v2"
    assert set(rep["handover"]) >= set(R.FIELDS)          # the seven-field report is untouched


def test_report_producer_off_by_default(repo):
    tid, _wt, rep = _verify(repo)
    assert "handoff_v2" not in rep
    assert "handoff_v2" not in json.loads((repo / ".agentkit" / "tasks" / tid / "report.json").read_text())


@pytest.mark.parametrize("on", [False, True])
def test_snapshot_producer(repo, on):
    tid, wt, _rep = _verify(repo, "[tasks]\nhandoff_v2 = true\n" if on else "")
    d = repo / ".agentkit" / "tasks" / tid
    snap = resumepack.retry_snapshot(tasks.load(repo, tid), wt, d, 600)
    stored = json.loads((d / "snapshot.json").read_text())
    if on:
        assert H.is_valid(snap["handoff_v2"]) and stored["handoff_v2"]["source"] == "snapshot"
        assert stored["handoff_v2"]["task"] == tid
    else:
        assert "handoff_v2" not in snap and "handoff_v2" not in stored
