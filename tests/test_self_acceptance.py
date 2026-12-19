# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""P0-B: a worker process may not accept or reject its own task.

A worker-context marker (``AGENTKIT_WORKER_TASK``) is set in every worker backend's
environment; ``decide()`` refuses accept AND reject whenever the marker is present,
regardless of the ``actor`` argument. Without the marker the existing rules hold.
"""
from __future__ import annotations

import json

import pytest

from agentkit import tasks
from agentkit.core import AKError

MARKER = tasks.WORKER_TASK_ENV


def _root(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".agentkit" / "tasks").mkdir(parents=True)
    return root


def _task(root, tid="t123abc", verdict="pass", checks=None):
    d = root / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True, exist_ok=True)
    rep = {"verdict": verdict, "suspicious": [], "changed": ["M calc.py"],
           "handover": {"status": "submitted"}}
    if checks is not None:
        rep["checks"] = checks
    (d / "report.json").write_text(json.dumps(rep), encoding="utf-8")
    (d / "receipt.json").write_text(json.dumps(rep), encoding="utf-8")
    t = {"id": tid, "status": "done", "verdict": verdict, "accepted": False, "model": "fake",
         "type": "bugfix", "goal": "fix add", "rounds": 1, "tokens": 10,
         "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "base": "HEAD"}
    tasks.save(root, t)
    return t


@pytest.fixture
def quiet(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(tasks, "_land_task_changes", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "learn", lambda *a, **k: None)


# ---------------------------------------------------------------- marker present


def test_worker_marker_refuses_accept_and_reject(tmp_path, monkeypatch, quiet):
    root = _root(tmp_path)
    t = _task(root)
    monkeypatch.setenv(MARKER, t["id"])
    with pytest.raises(AKError) as exc:
        tasks.decide(root, t["id"], True, actor="human")
    assert exc.value.code == "AK-SELF-ACCEPT"
    with pytest.raises(AKError) as exc:
        tasks.decide(root, t["id"], False, "no", actor="human")
    assert exc.value.code == "AK-SELF-ACCEPT"
    # nothing changed: neither accepted nor rejected
    rec = tasks.load(root, t["id"])
    assert not rec.get("accepted") and not rec.get("rejected")


def test_worker_marker_refuses_even_with_force_and_any_actor(tmp_path, monkeypatch, quiet):
    root = _root(tmp_path)
    t = _task(root, verdict="needs_review", checks=[{"name": "pytest", "result": "pass"}])
    monkeypatch.setenv(MARKER, t["id"])
    for actor in ("human", "system"):
        with pytest.raises(AKError) as exc:
            tasks.decide(root, t["id"], True, force=True, actor=actor)
        assert exc.value.code == "AK-SELF-ACCEPT"
    assert not tasks.load(root, t["id"]).get("accepted")


# ---------------------------------------------------------------- marker absent


def test_human_accept_of_passed_is_unchanged(tmp_path, monkeypatch, quiet):
    root = _root(tmp_path)
    t = _task(root)
    monkeypatch.delenv(MARKER, raising=False)
    out = tasks.decide(root, t["id"], True, actor="human")
    assert out["accepted"] is True


def test_human_force_accept_of_needs_review_with_passing_checks_is_unchanged(tmp_path, monkeypatch, quiet):
    root = _root(tmp_path)
    t = _task(root, verdict="needs_review", checks=[{"name": "pytest", "result": "pass"}])
    monkeypatch.delenv(MARKER, raising=False)
    out = tasks.decide(root, t["id"], True, force=True, actor="human")
    assert out["accepted"] is True


def test_system_rules_untouched_without_marker(tmp_path, monkeypatch, quiet):
    root = _root(tmp_path)
    t = _task(root, verdict="needs_review", checks=[{"name": "pytest", "result": "pass"}])
    monkeypatch.delenv(MARKER, raising=False)
    with pytest.raises(AKError) as exc:
        tasks.decide(root, t["id"], True, force=True, actor="system")
    assert exc.value.code == "AK-TASK-STATE"
