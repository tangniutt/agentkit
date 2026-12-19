# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural step 1: the explicit task state machine.

Every test here fails or errors on the pristine tree (there is no ``agentkit.statemachine``,
``tasks.decide`` has a ``force=True`` bypass, and a timeout is a plain failure), so the suite
is a sabotage check: a regression that removed the table, the human-only edge, the event log
or the timeout state would break it.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from agentkit import statemachine as SM
from agentkit import tasks
from agentkit.core import AKError


def git(cwd, *args):
    """Commit inside a pytest temp repo, ignoring any worker commit-guard injected by dispatch.

    An AgentKit worker runs with ``GIT_CONFIG_COUNT``/``core.hooksPath`` pointing at guard hooks
    that refuse commits; the fixtures here build throwaway repositories under ``tmp_path``, which
    is exactly what conftest's helper does, so the guard is irrelevant to the test's subject.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    subprocess.run(["git", "-C", str(cwd), "-c", "core.hooksPath=/dev/null", *args],
                   check=True, capture_output=True, env=env)


# ---------------------------------------------------------------- the closed table


def test_required_edges_and_actors():
    # queued -> running -> verifying -> terminal outcomes
    assert SM.allowed_actors(SM.QUEUED, SM.RUNNING) == SM.SYSTEM
    assert SM.allowed_actors(SM.RUNNING, SM.VERIFYING) == SM.SYSTEM
    for to in (SM.PASSED, SM.NEEDS_REVIEW, SM.FAILED, SM.TIMED_OUT, SM.INFRA_FAILED):
        assert SM.allowed_actors(SM.VERIFYING, to) == SM.SYSTEM, to
    # a clean pass accepts from system or human; a flagged record only from a decisive seat
    # (human, or plan on the narrow confirm-only edge enforced in tasks.decide).
    assert SM.allowed_actors(SM.PASSED, SM.ACCEPTED) == SM.BOTH
    assert SM.allowed_actors(SM.NEEDS_REVIEW, SM.ACCEPTED) == SM.CONFIRM
    assert SM.allowed_actors(SM.NEEDS_REVIEW, SM.REJECTED) == SM.HUMAN
    # retries
    assert SM.allowed_actors(SM.FAILED, SM.QUEUED) == SM.BOTH
    assert SM.allowed_actors(SM.TIMED_OUT, SM.QUEUED) == SM.BOTH


def test_needs_review_is_never_widened_for_system():
    for (src, dst), actors in SM.TRANSITIONS.items():
        if src == SM.NEEDS_REVIEW and dst == SM.ACCEPTED:
            assert actors == SM.CONFIRM
    with pytest.raises(AKError) as e:
        SM.check(SM.NEEDS_REVIEW, SM.ACCEPTED, "system")
    assert e.value.code == "AK-TASK-STATE"
    # the two decisive seats may; plan's narrow condition is rechecked in tasks.decide
    SM.check(SM.NEEDS_REVIEW, SM.ACCEPTED, "human")
    SM.check(SM.NEEDS_REVIEW, SM.ACCEPTED, "plan")


# ---------------------------------------------------------------- transition + event log


def test_transition_appends_event_log_entry():
    t = {"id": "tabc123", "status": "queued"}
    entry = SM.transition(t, SM.RUNNING, "system", reason="worker started")
    assert t["state"] == SM.RUNNING
    assert t["state_events"] == [entry]
    assert set(entry) == {"from", "to", "actor", "ts", "reason"}
    assert entry["from"] == SM.QUEUED and entry["to"] == SM.RUNNING and entry["actor"] == "system"
    assert entry["reason"] == "worker started" and isinstance(entry["ts"], float)
    # the whole chain can be walked
    SM.transition(t, SM.VERIFYING, "system")
    SM.transition(t, SM.PASSED, "system")
    SM.transition(t, SM.ACCEPTED, "human", reason="manager accept")
    assert [e["to"] for e in t["state_events"]] == [SM.RUNNING, SM.VERIFYING, SM.PASSED, SM.ACCEPTED]


def test_illegal_transition_raises_registered_error_and_changes_nothing():
    t = {"id": "tabc123", "status": "queued"}
    with pytest.raises(AKError) as e:
        SM.transition(t, SM.ACCEPTED, "system")   # queued cannot jump to accepted
    assert e.value.code == "AK-TASK-STATE"
    assert "state" not in t and "state_events" not in t
    with pytest.raises(AKError):
        SM.transition(t, "not-a-state", "system")


def test_transition_is_idempotent_for_same_state():
    t = {"id": "tabc123", "status": "queued"}
    SM.transition(t, SM.QUEUED, "system")
    assert t.get("state_events") is None   # nothing recorded for a non-edge


# ---------------------------------------------------------------- derive / classify


def test_derive_state_maps_legacy_records():
    assert SM.derive_state({"status": "queued"}) == SM.QUEUED
    assert SM.derive_state({"status": "running"}) == SM.RUNNING
    assert SM.derive_state({"status": "done", "verdict": "pass"}) == SM.PASSED
    assert SM.derive_state({"status": "done", "verdict": "needs_review"}) == SM.NEEDS_REVIEW
    assert SM.derive_state({"status": "done", "verdict": "fail"}) == SM.FAILED
    assert SM.derive_state({"status": "done", "verdict": "fail", "error_code": "AK-MODEL-TIMEOUT"}) == SM.TIMED_OUT
    assert SM.derive_state({"status": "paused", "error_code": "AK-MODEL-TIMEOUT"}) == SM.TIMED_OUT
    assert SM.derive_state({"status": "paused", "error_code": "AK-MODEL-429"}) == SM.PAUSED
    assert SM.derive_state({"status": "failed", "error_code": "AK-SANDBOX-UNAVAILABLE"}) == SM.INFRA_FAILED


def test_classify_timeout_is_not_failure():
    assert SM.classify("done", "pass") == SM.PASSED
    assert SM.classify("done", "fail", timed_out=True) == SM.TIMED_OUT
    assert SM.classify("done", "invalid", "AK-ENV-INVALID") == SM.FAILED
    assert SM.classify("failed", error_code="AK-SANDBOX-UNAVAILABLE") == SM.INFRA_FAILED
    assert SM.classify("failed", error_code="AK-VERIFY-FAIL") == SM.FAILED


def test_retry_edges_cover_failed_timed_out_and_infra():
    for src in (SM.FAILED, SM.TIMED_OUT, SM.INFRA_FAILED):
        assert SM.allowed_actors(src, SM.QUEUED) == SM.BOTH
        t = {"id": "tabc123", "status": "failed", "state": src}
        SM.transition(t, SM.QUEUED, "human", reason="retry")
        assert t["state"] == SM.QUEUED
        assert t["state_events"][-1] == {"from": src, "to": SM.QUEUED, "actor": "human",
                                         "ts": t["state_events"][-1]["ts"], "reason": "retry"}


# ---------------------------------------------------------------- decide() routing


def _task(repo, **kw):
    """A minimal task record on disk (no worktree changes needed for accept/reject)."""
    tid = "t123abc"
    wt = repo / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    git(repo, "worktree", "add", "-q", "-b", f"agentkit/{tid}", str(wt), "HEAD")
    d = repo / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True)
    task = {"id": tid, "goal": "fix", "checks": ["true"], "allow": [], "model": "fake", "tier": "low",
            "budget": {"tokens": 1000, "usd": 0, "minutes": 5}, "hash": "h", "base": "HEAD",
            "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "status": "done",
            "worker_status": "submitted", "created": 1, "rounds": 1, "tokens": 10, "usd": 0.0,
            "verdict": "pass"}
    task.update(kw)
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n', encoding="utf-8")
    return tid


def _receipt(repo, tid, checks):
    d = repo / ".agentkit" / "tasks" / tid
    flags = [{"flag": "tests_modified", "paths": ["tests/x.py"]}]
    (d / "receipt.json").write_text(json.dumps({"checks": checks, "suspicious": flags}), encoding="utf-8")
    return flags


def test_decide_accepts_a_clean_pass_and_logs_transition(repo):
    tid = _task(repo)
    out = tasks.decide(repo, tid, True, actor="human")
    assert out["accepted"]
    rec = tasks.load(repo, tid)
    assert rec["state"] == SM.ACCEPTED
    assert rec["state_events"][-1] == {"from": SM.PASSED, "to": SM.ACCEPTED, "actor": "human",
                                       "ts": rec["state_events"][-1]["ts"], "reason": "manager accept"}


def test_decide_system_cannot_accept_needs_review_even_with_force(repo):
    tid = _task(repo, verdict="needs_review")
    _receipt(repo, tid, [{"result": "pass"}])
    with pytest.raises(AKError) as e:
        tasks.decide(repo, tid, True, force=True, actor="system")
    assert e.value.code == "AK-TASK-STATE"
    # the record is untouched: the bypass is gone, not merely hidden
    rec = tasks.load(repo, tid)
    assert "accepted" not in rec and "state" not in rec


def test_decide_human_force_accepts_needs_review_when_every_check_passed(repo):
    tid = _task(repo, verdict="needs_review")
    flags = _receipt(repo, tid, [{"result": "pass"}, {"result": "pass"}])
    out = tasks.decide(repo, tid, True, force=True, actor="human")
    assert out["accepted"]
    rec = tasks.load(repo, tid)
    assert rec["state"] == SM.ACCEPTED
    assert rec["state_events"][-1]["from"] == SM.NEEDS_REVIEW
    assert rec["suspicious_override"] == {"forced": True, "flags": flags}


def test_decide_human_force_still_refuses_a_failed_check(repo):
    tid = _task(repo, verdict="needs_review")
    _receipt(repo, tid, [{"result": "pass"}, {"result": "fail"}])
    with pytest.raises(AKError) as e:
        tasks.decide(repo, tid, True, force=True, actor="human")
    assert e.value.code == "AK-TASK-STATE"


def test_decide_reject_routes_through_transition(repo):
    tid = _task(repo, verdict="needs_review")
    out = tasks.decide(repo, tid, False, "wrong approach", actor="human")
    assert out["rejected"]
    rec = tasks.load(repo, tid)
    assert rec["state"] == SM.REJECTED
    assert rec["state_events"][-1]["to"] == SM.REJECTED
    assert rec["state_events"][-1]["actor"] == "human"


def test_decide_refuses_a_task_with_no_verdict(repo):
    tid = _task(repo, status="running", verdict=None)
    with pytest.raises(AKError) as e:
        tasks.decide(repo, tid, True, actor="human")
    assert e.value.code == "AK-TASK-STATE"


# ---------------------------------------------------------------- no privilege


def test_group_step_decides_as_system(monkeypatch):
    """The group scheduler must not carry a force privilege: it calls decide as `system`."""
    seen = []

    def fake_decide(root, tid, accept, reason="", force=False, actor="human"):
        seen.append(actor)
        return {"id": tid, "accepted": accept}

    monkeypatch.setattr(tasks, "decide", fake_decide)
    # the literal call groups.step makes is the contract; assert it is system, not human/force
    import inspect

    src = inspect.getsource(__import__("agentkit.groups", fromlist=["step"]).step)
    assert 'tasks.decide(' in src and 'actor="system"' in src
    assert "force=True" not in src
    assert seen == []


def test_plan_confirm_only_decides_as_plan():
    import inspect

    from agentkit import plans

    src = inspect.getsource(plans.step)
    # The old assertion expected actor="human" here. That encoded the defect: a plan runner
    # claimed a human had accepted the flagged record. Plan now has its own logged seat.
    assert 'actor="plan" if confirm_only else "system"' in src


# ---------------------------------------------------------------- timeout end-to-end


def test_timeout_is_its_own_state_not_failure(tmp_path):
    # a check that ran out of time is recorded as a timeout, and classify keeps it distinct
    assert SM.classify("done", "fail", timed_out=True) == SM.TIMED_OUT
    assert SM.classify("done", "fail", timed_out=True) != SM.FAILED


def test_learn_routes_timeout_to_retry_not_a_lesson(tmp_path):
    root = tmp_path / "repo"
    (root / ".agentkit" / "tasks" / "t123abc").mkdir(parents=True)
    t = {"id": "t123abc", "status": "done", "verdict": "fail", "state": SM.TIMED_OUT,
         "model": "fake", "type": "bugfix", "goal": "fix add", "rounds": 1, "tokens": 10,
         "branch": "agentkit/t123abc", "worktree": ".agentkit/worktrees/t123abc", "base": "HEAD"}
    tasks.save(root, t)
    tasks.learn(root, t, accepted=True)
    # no outcome entry, no model-stats: a timeout is infrastructure, never a capability lesson
    assert tasks.load(root, "t123abc").get("learned") is True
    assert not (root / ".agentkit" / "memory").exists() or not any(
        "outcome-t123abc" in p.name for p in (root / ".agentkit" / "memory").glob("*"))


def test_retry_snapshot_names_a_timeout_as_a_retry(tmp_path):
    from agentkit import snapshot as S

    root = tmp_path / "r"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    snap = S.build({"id": "t123abc", "base": "HEAD", "status": "paused", "state": SM.TIMED_OUT,
                    "reason": "model timeout", "error_code": "AK-MODEL-TIMEOUT"},
                   worktree=root, max_tokens=600)
    assert "timed out" in snap["text"] and "retry" in snap["text"]
    assert "capability failure" in snap["text"]


def test_verify_task_marks_a_timed_out_check(repo):
    """A check that exceeds its time budget is flagged `timeout`, which the runner maps to
    the `timed_out` state rather than to a plain failure."""
    tid = "t123abc"
    wt = repo / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".agentkit/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    git(repo, "worktree", "add", "-q", "-b", f"agentkit/{tid}", str(wt), "HEAD")
    d = repo / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True)
    (repo / ".agentkit" / "config.toml").write_text("[run]\ntimeout = 0.2\n", encoding="utf-8")
    check = "python3 -c 'import time; time.sleep(5)'"
    acceptance = {"checks": [check], "allow": [], "baseline_must_fail": False}
    task = {"id": tid, "goal": "wait", "checks": [check], "allow": [], "model": "fake", "tier": "low",
            "budget": {"tokens": 1000, "usd": 0, "minutes": 5}, "hash": "h", "base": "HEAD",
            "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "status": "verifying",
            "worker_status": "submitted", "created": 1, "rounds": 1, "tokens": 10, "usd": 0.0,
            "acceptance": acceptance, "acceptance_sha256": tasks._acceptance_sha(acceptance)}
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    assert rep["verdict"] == "fail"
    assert rep.get("timeout") is True
    assert SM.classify("done", rep["verdict"], timed_out=bool(rep.get("timeout"))) == SM.TIMED_OUT
