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


class _ScriptedClient:
    """Fake ChatClient returning a scripted sequence of replies (or raising); records call kwargs."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []  # (messages, kwargs) per call

    def chat(self, messages, timeout=None, max_tokens=None):
        self.calls.append((messages, {"timeout": timeout, "max_tokens": max_tokens}))
        reply = self.replies[min(len(self.calls), len(self.replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return {"choices": [{"message": {"content": reply}}]}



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
    assert "acceptance" in {s["name"] for s in ev["skills"]}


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


# ---------------------------------------------------------------- reasoning-model robustness
# DeepSeek-V4.1-Flash spends most of MAX_TOKENS on reasoning and can return empty content; the
# curator must budget for that, wait long enough, and retry once when there is no JSON to parse.


def _valid_payload():
    return json.dumps({"actions": [
        {"op": "delete", "id": "release-checklist", "reason": "superseded by the release runbook"},
        {"op": "add", "category": "conventions", "title": "Release runbook",
         "body": "Tag only after the accept suite is green.", "evidence": "verified", "reason": "newer entry"},
    ]})


def test_empty_then_valid_retries_once(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _ScriptedClient(["", _valid_payload()])
    out = curator.propose(ctx, client=stub)
    assert out["parse_error"] is False and out["actions"] == 2
    assert [a["op"] for a in json.loads(_proposal_files(ctx)[0].read_text(encoding="utf-8"))["actions"]] == ["delete", "add"]
    assert len(stub.calls) == 2


def test_empty_twice_is_honest_failure(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _ScriptedClient(["", ""])
    out = curator.propose(ctx, client=stub)
    assert out["parse_error"] is True and out["actions"] == 0
    assert len(stub.calls) == 2, "at most one retry"
    doc = json.loads(_proposal_files(ctx)[0].read_text(encoding="utf-8"))
    assert doc["parse_error"] and doc["actions"] == []


def test_exception_is_not_retried(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _ScriptedClient([RuntimeError("gateway down")])
    out = curator.propose(ctx, client=stub)
    assert out["parse_error"] is True and "gateway down" in out["model_error"]
    assert len(stub.calls) == 1, "a model error is recorded, not retried"
    doc = json.loads(_proposal_files(ctx)[0].read_text(encoding="utf-8"))
    assert doc["model_error"] and doc["actions"] == []


def test_call_uses_reasoning_budget_and_long_timeout(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _ScriptedClient([_valid_payload()])
    curator.propose(ctx, client=stub)
    _, kwargs = stub.calls[0]
    assert kwargs["max_tokens"] == 16000
    assert kwargs["timeout"] == 480
