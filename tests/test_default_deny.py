# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Second-slice default-deny contracts.

The failures this file pins are structural: an implicit human seat, a plan runner wearing the
human seat, an explicit ``frm`` that revives a rejected record, unrecorded output treated as
promoted, an unscored memory filler outranking a weak-scored one, and a curator apply that
bypasses the recall guard. Each test fails on the 0.3.54 tree for that reason.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from agentkit import curator, memory, pack, provenance, statemachine as SM, tasks
from agentkit.core import AKError, Ctx
from conftest import git
from pack_seed import seed


def _task(repo, tid="t0ab1c2", **kw):
    """A minimal verified task on disk, with a real worktree for the accept side effects."""
    wt = repo / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    git(repo, "worktree", "add", "-q", "-b", f"agentkit/{tid}", str(wt), "HEAD")
    d = repo / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True, exist_ok=True)
    task = {
        "id": tid, "goal": "default deny", "checks": ["true"], "allow": [],
        "model": "fake", "tier": "low", "backend": "builtin", "hash": "h", "base": "HEAD",
        "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}",
        "status": "done", "verdict": "pass", "created": 1, "rounds": 1,
        "tokens": 10, "usd": 0.0,
    }
    task.update(kw)
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n', encoding="utf-8")
    return tid


def _receipt(repo, tid, flags, checks=None):
    d = repo / ".agentkit" / "tasks" / tid
    payload = {
        "checks": checks or [{"result": "pass"}],
        "suspicious": [{"flag": name} for name in flags],
    }
    (d / "receipt.json").write_text(json.dumps(payload), encoding="utf-8")
    return payload["suspicious"]


# ---------------------------------------------------------------- decide actor


def test_decide_without_actor_cannot_accept(repo):
    tid = _task(repo)
    with pytest.raises(AKError) as exc:
        tasks.decide(repo, tid, True)
    assert exc.value.code == "AK-TASK-STATE"
    assert "explicit actor" in exc.value.what
    rec = tasks.load(repo, tid)
    assert "accepted" not in rec and "state" not in rec


def test_plan_confirm_only_logs_the_plan_actor(repo):
    tid = _task(repo, verdict="needs_review")
    _receipt(repo, tid, ["no_diff"], [{"result": "pass"}, {"result": "pass"}])
    out = tasks.decide(repo, tid, True, force=True, actor="plan")
    assert out["accepted"]
    rec = tasks.load(repo, tid)
    assert rec["state"] == SM.ACCEPTED
    assert rec["state_events"][-1]["from"] == SM.NEEDS_REVIEW
    assert rec["state_events"][-1]["actor"] == "plan"


def test_plan_cannot_accept_another_suspicious_flag(repo):
    tid = _task(repo, verdict="needs_review")
    _receipt(repo, tid, ["tests_modified"], [{"result": "pass"}])
    with pytest.raises(AKError) as exc:
        tasks.decide(repo, tid, True, force=True, actor="plan")
    assert exc.value.code == "AK-TASK-STATE"
    assert "human accept" in exc.value.what
    assert "accepted" not in tasks.load(repo, tid)


def test_plan_cannot_accept_a_clean_pass(repo):
    # The plan edge is narrow: a clean pass remains a system-level accept, not a plan decision.
    tid = _task(repo)
    with pytest.raises(AKError) as exc:
        tasks.decide(repo, tid, True, actor="plan")
    assert exc.value.code == "AK-TASK-STATE"
    with pytest.raises(AKError):
        SM.check(SM.PASSED, SM.ACCEPTED, "plan")


# ---------------------------------------------------------------- frm is narrowing only


def test_frm_cannot_revive_a_rejected_task():
    rec = {"status": "failed", "verdict": "fail", "rejected": True}
    with pytest.raises(AKError) as exc:
        SM.transition(rec, SM.ACCEPTED, "human", frm=SM.PASSED)
    assert exc.value.code == "AK-TASK-STATE"
    assert "rejected" not in rec.get("state", "")


def test_frm_cannot_override_a_failed_verdict():
    rec = {"status": "failed", "verdict": "fail"}
    with pytest.raises(AKError) as exc:
        SM.transition(rec, SM.ACCEPTED, "human", frm=SM.NEEDS_REVIEW)
    assert exc.value.code == "AK-TASK-STATE"
    assert "state" not in rec and "state_events" not in rec


def test_frm_still_reads_a_recorded_verdict_on_a_paused_record():
    # The legacy case must keep working: status=paused, verifier wrote pass.
    rec = {"status": "paused", "verdict": "pass"}
    entry = SM.transition(rec, SM.ACCEPTED, "human", frm=SM.PASSED)
    assert entry["from"] == SM.PASSED and entry["actor"] == "human"


# ---------------------------------------------------------------- provenance default-deny


def _ctx(tmp_path, monkeypatch, name="repo"):
    # Group state normally lives in the manager home; keep migration tests off the real one.
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    root = tmp_path / name
    return Ctx(root=root, cwd=root, config={}), root


def test_legacy_output_is_explicitly_migrated_and_unrecorded_output_is_provisional(tmp_path, monkeypatch):
    ctx, root = _ctx(tmp_path, monkeypatch)
    mem = root / ".agentkit" / "memory"
    mem.mkdir(parents=True)
    (mem / "old.md").write_text(
        '---\nid: "old"\ntitle: "old lesson"\ncategory: "lessons"\n---\nkept\n', encoding="utf-8")

    assert provenance.get(ctx, "memory", "old") is None
    assert provenance.usable(ctx, "memory", "old") is True   # first read crosses the line
    rec = provenance.get(ctx, "memory", "old")
    assert rec["trust"] == provenance.PROMOTED
    assert "legacy" in rec["events"][-1]["reason"]
    store = json.loads((root / ".agentkit" / "state" / "provenance.json").read_text(encoding="utf-8"))
    assert store[provenance.MIGRATED_AT]
    # Nothing recorded after migration is provisional, even with the same key shape.
    assert provenance.usable(ctx, "memory", "never-written") is False
    assert provenance.usable_pid(ctx, "memory:dangling") is False
    assert provenance.migrate_legacy(ctx)["already"] is True


def test_legacy_provisional_front_matter_is_not_silently_upgraded(tmp_path, monkeypatch):
    ctx, root = _ctx(tmp_path, monkeypatch)
    mem = root / ".agentkit" / "memory"
    mem.mkdir(parents=True)
    (mem / "wait.md").write_text(
        '---\nid: "wait"\ntitle: "unaccepted"\ncategory: "lessons"\n'
        'provisional: true\ntask: "t123abc"\n---\nheld\n', encoding="utf-8")

    assert provenance.usable(ctx, "memory", "wait") is False
    rec = provenance.get(ctx, "memory", "wait")
    assert rec["trust"] == provenance.PROVISIONAL
    assert rec["origin_task"] == "t123abc"


# ---------------------------------------------------------------- pack floor


def test_unscored_memory_does_not_outrank_a_weak_scored_entry(tmp_path):
    root = seed(tmp_path / "p")
    (root / "eval").mkdir(exist_ok=True)
    (root / "eval" / "agate.py").write_text("def harvest():\n    pass\n", encoding="utf-8")
    ctx = Ctx(root=root, cwd=root, config={})
    memory.add(ctx, "Curator limits",
               "Curator limits: keep the per-run proposal budget small and never let pending "
               "proposals accumulate. The curator writes proposals under "
               ".agentkit/memory/proposals and a human applies them after review. " * 8,
               "lessons", mid="curator-limits")
    memory.add(ctx, "Corpus harvest", "Accepted tasks are promoted into eval/corpus_real.json after checks pass.",
               "lessons", mid="corpus-harvest", anchors=["eval/agate.py"])
    for i in range(6):
        memory.add(ctx, f"Promoted task {i}",
                   f"An accepted task was promoted; the corpus harvest wrote eval/corpus_real.json entry {i}; "
                   "split tuning.", "lessons", mid=f"promoted-{i}")
    # Pinned but never ranked by recall: it must not spend L2 budget while curator-limits is
    # demoted for a weak score.
    memory.add(ctx, "Repo style", "Small functions, no globals.", "conventions",
               pinned=True, mid="owner-style")
    d = root / ".agentkit" / "tasks" / "t0ab1c2"
    d.mkdir(parents=True, exist_ok=True)
    task = {"id": "t0ab1c2", "goal": "harvest the corpus: promote accepted tasks into eval/corpus_real.json",
            "checks": ["true"], "allow": ["eval/agate.py"], "base": "HEAD",
            "memory_pack": ["curator-limits", "corpus-harvest"]}
    p = pack.build(root, {}, task, "codex", root, d)
    kept = {k["id"] for k in p.manifest["kept"] if k["zone"] == "memory"}
    assert "curator-limits" not in kept and "owner-style" not in kept
    assert {"index:curator-limits", "index:owner-style"} <= kept
    decisions = p.manifest["floor_decisions"]["memory"]
    assert decisions["curator-limits"] == "below-floor"
    assert decisions["owner-style"] == "unscored"
    row = next(r for r in p.manifest["dropped"] if r["id"] == "owner-style")
    assert row["reason"] == "unscored" and row["score"] is None


# ---------------------------------------------------------------- curator apply guard


def _proposal(ctx, name, doc):
    d = ctx.root / ".agentkit" / "curator" / "proposals"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def test_curator_add_from_unaccepted_task_stays_provisional(tmp_path, monkeypatch):
    ctx, root = _ctx(tmp_path, monkeypatch)
    tid = _task(root, tid="t0ab1c2")
    p = _proposal(ctx, "unaccepted.json", {
        "task": tid,
        "actions": [{"op": "add", "id": "curator-lesson", "title": "Curator lesson",
                     "body": "A reusable recipe from the report.", "category": "lessons"}],
    })
    out = curator.apply_proposal(ctx, str(p))
    assert out["applied"] == 1
    rec = provenance.get(ctx, "memory", "curator-lesson")
    assert rec["trust"] == provenance.PROVISIONAL
    assert rec["origin_task"] == tid
    assert memory.recallable(memory.get(ctx, "curator-lesson"), ctx) is False


def test_curator_guard_actually_blocks_a_flagged_action_on_apply(tmp_path, monkeypatch):
    ctx, root = _ctx(tmp_path, monkeypatch)
    memory.add(ctx, "Narrow alpha", "alpha pipeline", "lessons", mid="narrow")
    (root / "eval").mkdir(exist_ok=True)
    (root / "eval" / "corpus_real.json").write_text(json.dumps({"entries": [
        {"id": "b1", "brief": "alpha deploy pipeline"},
        {"id": "b2", "brief": "beta deploy notes"},
        {"id": "b3", "brief": "gamma release checklist"},
        {"id": "b4", "brief": "delta tests"},
    ]}), encoding="utf-8")
    p = _proposal(ctx, "broad.json", {
        "task": None,
        "actions": [{"op": "add", "id": "new-broad", "title": "deploy",
                     "body": "deploy release pipeline tests", "category": "lessons"}],
    })
    out = curator.apply_proposal(ctx, str(p))
    assert out["guard"]["available"] is True
    assert out["guard"]["verdict"] == "review"
    assert out["applied"] == 0
    assert any(s.get("why", "").startswith("guard:new_noise_candidate") for s in out["skipped_actions"])
    # The old assertion expected a None return, but memory.get() intentionally raises for a
    # missing id. Assert the stronger contract: the flagged action never created the record.
    with pytest.raises(AKError, match="no memory 'new-broad'"):
        memory.get(ctx, "new-broad")
