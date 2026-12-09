# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the proposal-only memory curator (agentkit/curator.py)."""
import json
import re
from pathlib import Path

import pytest

from agentkit import curator, memory
from agentkit.core import AKError, Ctx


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


# ---------------------------------------------------------------- window mode (tiered curation)
# The daily (light) and weekly (deep) passes review every task that finished inside a window instead of
# one task; the per-task mode must stay exactly as it is.

import time as _time  # noqa: E402


def _fake_task(ctx, tid, ended, status="done", goal="do the thing"):
    d = ctx.root / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True, exist_ok=True)
    (d / "task.json").write_text(json.dumps({
        "id": tid, "status": status, "ended": ended, "created": ended - 60,
        "type": "code", "model": "cheap", "goal_summary_en": goal, "verdict": "pass",
        "rounds": 2, "tokens": 1234,
    }), encoding="utf-8")
    return tid


def _ok_payload():
    return json.dumps({"actions": [{"op": "noop", "id": "watchdog-lessons", "reason": "fine"}]})


def test_parse_since_durations_and_dates(monkeypatch):
    now = _time.mktime(_time.strptime("2026-12-09T12:00:00", "%Y-%m-%dT%H:%M:%S"))
    day = 86400.0
    assert curator.parse_since("7d", now=now) == now - 7 * day
    assert curator.parse_since("24h", now=now) == now - day
    assert curator.parse_since("30m", now=now) == now - 1800
    assert curator.parse_since("2w", now=now) == now - 14 * day
    iso = _time.mktime(_time.strptime("2026-12-01", "%Y-%m-%d"))
    assert curator.parse_since("2026-12-01", now=now) == iso
    exact = _time.mktime(_time.strptime("2026-12-01T08:30:00", "%Y-%m-%dT%H:%M:%S"))
    assert curator.parse_since("2026-12-01T08:30", now=now) == exact


def test_parse_since_bad_value_errors_cleanly():
    for bad in ("yesterday", "7x", "", "2026-13-45"):
        with pytest.raises(AKError) as ei:
            curator.parse_since(bad)
        assert ei.value.code == "AK-USAGE"


def test_window_evidence_selects_tasks_inside_and_carries_mode(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    now = _time.time()
    inside1 = _fake_task(ctx, "t1a2b3c", now - 3600)
    inside2 = _fake_task(ctx, "t2a2b3c", now - 2 * 86400)
    outside = _fake_task(ctx, "t3a2b3c", now - 10 * 86400)
    # paused work is resumable, not finished: it must not count even when its stamp is inside
    _fake_task(ctx, "t4a2b3c", now - 3600, status="paused")
    ev = curator.build_evidence(ctx, since=now - 7 * 86400, mode="deep")
    assert ev["window"]["mode"] == "deep"
    assert ev["window"]["since"] == _time.strftime("%Y-%m-%dT%H:%M:%S", _time.localtime(now - 7 * 86400))
    assert [t["id"] for t in ev["window"]["tasks"]] == [inside1, inside2], "newest first, outside excluded"
    assert outside not in {t["id"] for t in ev["window"]["tasks"]}
    assert ev["window"]["tasks"][0]["verdict"] == "pass"  # _task_evidence shape
    assert ev["entries"], "the full entry inventory stays"


def test_window_task_list_is_capped(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    now = _time.time()
    for i in range(curator.WINDOW_TASKS + 3):
        _fake_task(ctx, f"t{i:06x}", now - i * 60)
    ev = curator.build_evidence(ctx, since=now - 86400, mode="light")
    assert len(ev["window"]["tasks"]) == curator.WINDOW_TASKS
    assert ev["window"]["truncated"] == 3


def test_propose_window_records_window_and_mode(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    now = _time.time()
    _fake_task(ctx, "t1a2b3c", now - 3600)
    stub = _StubClient(_ok_payload())
    out = curator.propose(ctx, client=stub, since="7d", mode="deep")
    assert out["parse_error"] is False and out["requires_apply"]
    doc = json.loads(_proposal_files(ctx)[0].read_text(encoding="utf-8"))
    assert doc["window"]["mode"] == "deep" and doc["window"]["tasks"] == 1
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", doc["window"]["since"]) and not doc["task"]
    user = json.loads(next(m["content"] for m in stub.calls[0] if m["role"] == "user"))
    assert user["window"]["mode"] == "deep" and user["window"]["tasks"][0]["id"] == "t1a2b3c"


def _system_text(client):
    return next(m["content"] for m in client.calls[0] if m["role"] == "system")


def test_light_prompt_lacks_deep_only_guidance(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _StubClient(_ok_payload())
    curator.propose(ctx, client=stub, since="24h", mode="light")
    text = _system_text(stub)
    assert "light" in text.lower() and "demote" not in text.lower()
    assert "L0/L1" not in text


def test_deep_prompt_has_deletion_guidance(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _StubClient(_ok_payload())
    curator.propose(ctx, client=stub, since="7d", mode="deep")
    text = _system_text(stub)
    assert "demote" in text.lower() and "L0/L1" in text


def test_task_mode_prompt_is_unchanged(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _StubClient(_ok_payload())
    curator.propose(ctx, client=stub)
    assert _system_text(stub) == curator.SYSTEM_PROMPT


def test_task_and_since_together_is_a_cli_error(ak):
    r = ak("memory", "curate", "--task", "t1a2b3c", "--since", "7d")
    assert not r["ok"] and r["error"]["code"] == "AK-USAGE"


def test_bad_mode_is_a_usage_error(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    with pytest.raises(AKError) as ei:
        curator.propose(ctx, client=_StubClient(_ok_payload()), since="7d", mode="sideways")
    assert ei.value.code == "AK-USAGE"


def test_window_proposal_applies_like_a_task_proposal(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    stub = _StubClient(json.dumps({"actions": [
        {"op": "delete", "id": "release-checklist", "reason": "superseded"}]}))
    curator.propose(ctx, client=stub, since="7d", mode="light")
    out = curator.apply_proposal(ctx, str(_proposal_files(ctx)[0]))
    assert out["applied"] == 1
    assert sorted(m["id"] for m in memory.load_all(ctx)) == ["watchdog-lessons"]
