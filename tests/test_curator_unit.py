# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the proposal-only memory curator (agentkit/curator.py)."""
import json
from pathlib import Path

from agentkit import curator, memory
from agentkit.core import Ctx


def _ctx(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    return Ctx(root=root, cwd=root)


def _seed(ctx):
    memory.add(ctx, "Watchdog stuck rounds", "The watchdog fires when a task sits in stuck rounds too long.",
               "lessons", mid="watchdog-lessons")
    memory.add(ctx, "Release checklist", "Run the accept tests and rebuild the manual before tagging.",
               "conventions", mid="release-checklist")


class _StubClient:
    """Minimal ChatClient stand-in: chat() returns a canned JSON proposal string."""

    def __init__(self, payload):
        self.payload = payload if isinstance(payload, str) else json.dumps(payload)
        self.calls = []

    def chat(self, messages, timeout=None, max_tokens=None):
        self.calls.append(messages)
        return {"choices": [{"message": {"content": self.payload}}]}


def _proposal_files(ctx):
    d = ctx.state("curator", "proposals")
    return sorted(d.glob("*.json")) if d.exists() else []


def test_propose_writes_proposal_and_touches_nothing(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    before = {p: p.read_bytes() for p in sorted(memory._dir(ctx).glob("*.md"))}
    stub = _StubClient({"actions": [
        {"op": "add", "category": "lessons", "title": "Sandbox warmup", "body": "Pre-pull the image before dispatch.",
         "evidence": "single", "reason": "seen once"},
        {"op": "noop", "id": "watchdog-lessons", "reason": "still accurate"},
    ]})
    out = curator.propose(ctx, client=stub)
    assert out["requires_apply"] and out["actions"] == 2 and out["by_op"]["add"] == 1 and out["by_op"]["noop"] == 1

    files = _proposal_files(ctx)
    assert len(files) == 1
    assert out["proposal"] == ctx.rel(files[0])
    doc = json.loads(files[0].read_text(encoding="utf-8"))
    assert [a["op"] for a in doc["actions"]] == ["add", "noop"]
    assert "applied_at" not in doc

    after = {p: p.read_bytes() for p in sorted(memory._dir(ctx).glob("*.md"))}
    assert after == before, "propose must not touch memory entries"
    assert sorted(m["id"] for m in memory.load_all(ctx)) == ["release-checklist", "watchdog-lessons"]


def test_propose_invalid_action_is_listed_not_fatal(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _StubClient({"actions": [
        {"op": "update", "id": "does-not-exist", "body": "new body", "reason": "stale"},
    ]})
    out = curator.propose(ctx, client=stub)
    assert out["invalid"] == 1 and out["actions"] == 0 and not out["parse_error"]
    doc = json.loads(_proposal_files(ctx)[0].read_text(encoding="utf-8"))
    assert len(doc["invalid"]) == 1 and "does-not-exist" in json.dumps(doc["invalid"])
    # entries untouched
    assert sorted(m["id"] for m in memory.load_all(ctx)) == ["release-checklist", "watchdog-lessons"]


def test_propose_round_trips_observations(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    obs = [
        {"skill": "acceptance", "type": "failure", "what_happened": "The acceptance skill ran checks before the build.",
         "evidence": "report.json checks[0]", "proposed_change": "Edit 'Steps': run the build before checks.",
         "scope": "Holds for M/L projects with a build step.", "confidence": "high", "evidence_grade": "verified"},
        {"skill": "new: flaky-test-triage", "type": "repetition",
         "what_happened": "Two tasks reran the same flake-triage loop with no skill covering it.",
         "evidence": "tasks t1, t2", "proposed_change": "Add a 'Triage' section: isolate, rerun, quarantine.",
         "scope": "Does not hold for deterministic failures.", "confidence": "medium", "evidence_grade": "single"},
    ]
    stub = _StubClient({"actions": [], "observations": obs, "skill_suggestions": []})
    out = curator.propose(ctx, client=stub)
    assert out["observations"] == 2 and out["invalid"] == 0
    doc = json.loads(_proposal_files(ctx)[0].read_text(encoding="utf-8"))
    assert doc["observations"] == obs, doc["observations"]
    for o in doc["observations"]:
        assert set(o) == {"skill", "type", "what_happened", "evidence", "proposed_change",
                          "scope", "confidence", "evidence_grade"}


def test_skill_edit_to_missing_skill_is_invalid(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _StubClient({"actions": [], "skill_suggestions": [
        {"skill": "no-such-skill", "op": "edit", "change": "Add a step", "reason": "x", "evidence": "e",
         "scope": "s", "confidence": "medium"},
        {"skill": "acceptance", "op": "edit", "change": "Add a step", "reason": "x", "evidence": "e",
         "scope": "s", "confidence": "high"},
    ]})
    out = curator.propose(ctx, client=stub)
    assert out["skill_suggestions"] == 1 and out["invalid"] == 1
    doc = json.loads(_proposal_files(ctx)[0].read_text(encoding="utf-8"))
    assert [s["skill"] for s in doc["skill_suggestions"]] == ["acceptance"]
    assert "no-such-skill" in json.dumps(doc["invalid"]) and "no-such-skill" not in json.dumps(doc["skill_suggestions"])


def test_build_evidence_includes_skill_inventory(tmp_path):
    ctx = _ctx(tmp_path)
    ev = curator.build_evidence(ctx)
    assert ev["skills"] and all(s["name"] and s["description"] for s in ev["skills"])


# ---------------------------------------------------------------- C-24 a: pre-triage seat

def test_triage_without_a_decision_model_keeps_the_model_order(tmp_path, monkeypatch):
    """Feature absent -> the seat is never called and the proposal file has no triage block."""
    from agentkit import decision

    monkeypatch.setattr(decision, "seat_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _StubClient({"actions": [
        {"op": "add", "category": "lessons", "title": "A", "body": "a", "reason": "first"},
        {"op": "noop", "id": "watchdog-lessons", "reason": "second"},
    ]})
    out = curator.propose(ctx, client=stub)
    doc = json.loads(_proposal_files(ctx)[0].read_text(encoding="utf-8"))
    assert [a.get("id") or a["title"] for a in doc["actions"]] == ["a", "watchdog-lessons"]
    assert "triage" not in doc and "triage" not in out


def test_triage_single_action_is_not_worth_a_call(tmp_path, monkeypatch):
    from agentkit import decision

    monkeypatch.setattr(decision, "seat_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    ctx = _ctx(tmp_path)
    ctx.config = {"decision_model": {"enabled": True, "endpoint": "http://127.0.0.1:9/v1"}}
    _seed(ctx)
    stub = _StubClient({"actions": [{"op": "add", "category": "lessons", "title": "A", "body": "a", "reason": "r"}]})
    out = curator.propose(ctx, client=stub)
    assert out["actions"] == 1 and "triage" not in out


def test_triage_engagement_reorders_and_annotates_but_keeps_every_action(tmp_path, monkeypatch):
    from agentkit import decision

    advice = decision.Advice("curator_triage", {"scores": [{"i": 1, "score": 0.9}, {"i": 0, "score": 0.1}],
                                              "confidence": 0.85}, 0.85, 0.01)
    monkeypatch.setattr(decision, "seat_call", lambda *a, **k: advice)
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _StubClient({"actions": [
        {"op": "add", "category": "lessons", "title": "First", "body": "a", "reason": "r0"},
        {"op": "add", "category": "lessons", "title": "Second", "body": "b", "reason": "r1"},
        {"op": "noop", "id": "watchdog-lessons", "reason": "r2"},
    ]})
    out = curator.propose(ctx, client=stub)
    doc = json.loads(_proposal_files(ctx)[0].read_text(encoding="utf-8"))
    assert [a.get("title") or a.get("id") for a in doc["actions"]][:2] == ["Second", "First"]
    assert len(doc["actions"]) == 3 and out["actions"] == 3 and out["triage"] == "engaged"
    assert doc["triage"] == {"scores": {"1": 0.9, "0": 0.1}, "confidence": 0.85}
    # still proposal-only: memory is untouched and apply still validates the reordered list
    assert sorted(m["id"] for m in memory.load_all(ctx)) == ["release-checklist", "watchdog-lessons"]
    assert curator.apply_proposal(ctx, out["proposal"])["applied"] == 2


def test_triage_falling_back_never_drops_an_action(tmp_path, monkeypatch):
    from agentkit import decision

    monkeypatch.setattr(decision, "seat_call", lambda *a, **k: None)
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _StubClient({"actions": [
        {"op": "add", "category": "lessons", "title": "First", "body": "a", "reason": "r0"},
        {"op": "noop", "id": "watchdog-lessons", "reason": "r1"},
    ]})
    out = curator.propose(ctx, client=stub)
    assert out["actions"] == 2 and "triage" not in out


def test_apply_proposal_adds_and_deletes(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    prop = ctx.state("curator", "proposals") / "manual.json"
    prop.write_text(json.dumps({
        "created_at": "2026-01-01T00:00:00Z", "task": None, "model": None,
        "actions": [
            {"op": "add", "id": "sandbox-warmup", "category": "lessons", "title": "Sandbox warmup",
             "body": "Pre-pull the image before dispatch.", "evidence": "single"},
            {"op": "delete", "id": "release-checklist"},
        ],
        "invalid": [], "skill_suggestions": [], "notes": "",
    }), encoding="utf-8")
    out = curator.apply_proposal(ctx, str(prop))
    assert out["applied"] == 2 and out["skipped"] == 0
    ids = sorted(m["id"] for m in memory.load_all(ctx))
    assert ids == ["sandbox-warmup", "watchdog-lessons"]
    doc = json.loads(prop.read_text(encoding="utf-8"))
    assert doc["applied_at"] and doc["applied"] == 2
