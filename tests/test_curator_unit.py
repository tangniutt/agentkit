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
