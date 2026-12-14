# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""One pipeline: a single task is a group of one.

Owner direction (2026-12-15): single-task and group-task dispatch are the SAME pipeline. A group
differs only by multiple members, dependency order, a shared scratchpad/budget pool and
concurrency. This file is the inventory: it fails on the pristine 0.3.7 tree, on a dummy bypass
of ``dispatch.prepare_dispatch``, and when the zero-edit brake is disabled.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit import dispatch as D
from agentkit import evidence as E
from agentkit import groups as G
from agentkit import pack, tasks
from agentkit.config import group_settings, load_config
from agentkit.core import Ctx
from agentkit.models import ModelSpec
from agentkit.tokens import estimate
from agentkit.worker import Worker
from conftest import git

PY = sys.executable
SOURCE = Path(__file__).resolve().parent.parent / "agentkit"


# ---------------------------------------------------------------- fixtures


def _repo(repo):
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "other.py").write_text("def helper(x):\n    return x\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n'
        '[sandbox]\nmode = "policy"\n', encoding="utf-8")
    return repo


@pytest.fixture(autouse=True)
def _no_dispatch(monkeypatch):
    monkeypatch.setattr(tasks, "schedule", lambda root: None)


def _create(repo, *argv):
    from agentkit.cli import build_parser

    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    args = build_parser().parse_args(["task", "create", *argv])
    return ctx, tasks.create(ctx, args)


# ---------------------------------------------------------------- the single-task path


def test_single_dispatch_runs_the_same_seam_as_a_group(repo, monkeypatch):
    """A single task must go through ``dispatch.prepare_dispatch`` -- not a private copy."""
    root = _repo(repo)
    calls = []
    real = D.prepare_dispatch

    def spy(ctx, context=None, **kw):
        calls.append(dict(ctx))
        return real(ctx, context, **kw)

    monkeypatch.setattr(D, "prepare_dispatch", spy)
    _ctx, out = _create(root, "fix add", "--check", "true", "--model", "fake")
    assert calls, "single-task dispatch bypassed dispatch.prepare_dispatch"
    t = tasks.load(root, out["id"])
    assert t.get("dispatch_context"), "the single task carries no prepared context"
    assert t["dispatch_estimate"]["method"] == "chars/4"
    assert t["dispatch_estimate"]["input_tokens"] == estimate(t["dispatch_context"])


def test_single_dispatch_needs_explore_pre_reads_and_lands_in_the_pack(repo):
    """needs_explore true (no pinned paths) -> an explore pre-read is stamped and admitted."""
    root = _repo(repo)
    _ctx, out = _create(root, "fix add", "--check", "true", "--model", "fake")
    t = tasks.load(root, out["id"])
    assert t["dispatch_explore"]["triggered"] is True
    assert t["dispatch_explore"]["why"]
    assert "EVIDENCE PACK" in t["dispatch_context"]
    assert t["dispatch_estimate"]["evidence"], "the pre-read pack is not recorded as routed"
    p = pack.build(root, {}, t, "codex", root, root / ".agentkit" / "tasks" / t["id"])
    assert "EVIDENCE PACK" in p.resume and "EVIDENCE PACK" not in p.brief
    assert "EVIDENCE PACK" not in json.dumps(p.manifest.get("must_inject") or {})


def test_single_dispatch_with_one_to_three_pinned_paths_skips_the_pre_read(repo):
    root = _repo(repo)
    _ctx, out = _create(root, "fix add", "--check", "true", "--model", "fake", "--allow", "calc.py")
    t = tasks.load(root, out["id"])
    assert t["dispatch_explore"]["triggered"] is False
    assert "EVIDENCE PACK" not in (t.get("dispatch_context") or "")


def test_a_stale_pack_is_never_admitted(repo):
    """A pack whose cited file changed is refused by the same staleness rule groups use."""
    root = _repo(repo)
    from agentkit import evidence as E

    p = E.make_pack(root, "ex", [{"file": "calc.py", "line": 2, "claim": "add() returns a - b"}])
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    assert E.is_stale(p, root)[0] is True
    out = D.prepare_single(root, load_config(root), goal="fix add",
                           declared_paths=("calc.py",), evidence_packs=[p])
    assert out["pack"]["evidence"] == []
    assert any(row.get("source", "").startswith("evidence:") for row in out["pack"]["dropped_items"])


# ---------------------------------------------------------------- the allowed difference


GROUP_ONLY = {"_insert_explores", "_scratchpad_for", "_absorb_scratchpad", "_routed_evidence",
              "_joint_budget", "_family", "_explore_subtask", "next_actions", "auto_serialize",
              "_parent_handover", "_parent_diff", "_store_diff", "_dispatch"}


def test_no_second_preparation_path_exists_outside_the_allowed_group_differences():
    """Only the group scheduler's structural concerns may live outside the shared pipeline."""
    source = {p.stem: p.read_text(encoding="utf-8") for p in SOURCE.glob("*.py")}
    assert "prepare_dispatch" in source["dispatch"]
    # the single-task creator consults the one seam; it never renders evidence itself
    assert "prepare_single" in source["tasks"] and "prepare_dispatch" in source["dispatch"]
    assert "EVIDENCE_HEADER" not in source["tasks"]
    # prepare_single really goes THROUGH prepare_dispatch (a dummy bypass trips this line)
    assert "prepare_dispatch(dctx" in source["dispatch"]
    # needs_explore is one rule in evidence.py; tasks/groups call it, neither re-implements it
    assert "needs_explore" in source["dispatch"]
    assert "needs_explore" not in source["tasks"]
    # no module defines a second prepare_dispatch/needs_explore implementation
    assert [m for m, text in source.items() if m != "dispatch" and "def prepare_dispatch(" in text] == []
    assert [m for m, text in source.items() if m != "evidence" and "def needs_explore(" in text] == []


def test_the_group_differs_only_by_routing_inputs_not_by_a_second_pipeline():
    """The group calls the same ``prepare_single``; its extra names are scheduler concerns only."""
    src = (SOURCE / "groups.py").read_text(encoding="utf-8")
    assert "D.prepare_single(" in src and "D.prepare_dispatch(" not in src
    # every group-only helper is a scheduler/state concern, never a second context renderer
    for name in GROUP_ONLY:
        assert f"def {name}(" in src, name
    assert "E.render(" not in src.split("def _routed_evidence", 1)[1].split("\ndef ", 1)[0]
    # tasks.py goes through the one seam too, and never reaches for the evidence renderer
    tsrc = (SOURCE / "tasks.py").read_text(encoding="utf-8")
    assert "prepare_single(" in tsrc and "E.render(" not in tsrc


def test_a_group_child_and_a_single_task_prepare_identically_from_the_same_inputs(repo):
    """The only thing the group adds is routing: given the SAME inputs the seam output is equal."""
    root = _repo(repo)
    cfg = load_config(root)
    # no pinned paths -> the owner rule fires for both a single task and a group write member
    single = D.prepare_single(root, cfg, goal="fix add", declared_paths=(), pre_read=True)
    assert single["explore"]["triggered"] is True and single["explore"]["findings"] > 0
    assert any(e["source"] == "pre-read" for e in single["pack"]["evidence"])
    # 1-3 pinned paths -> no pre-read for either
    pinned = D.prepare_single(root, cfg, goal="fix add", declared_paths=["calc.py"], pre_read=True)
    assert pinned["explore"]["triggered"] is False and pinned["pack"]["text"] == ""
    # the group variant passes pre_read=False because its routing already decided; with an
    # empty/no-handover input it is the same empty pack, not a second renderer
    group = D.prepare_single(root, cfg, goal="fix add", declared_paths=["calc.py"], pre_read=False)
    assert group["explore"] == {"triggered": False, "why": "", "findings": 0}
    assert group["pack"] == pinned["pack"]
    assert group["role"] == single["role"] == "write"


def test_group_and_single_both_call_prepare_dispatch(monkeypatch, repo, group_home_default):
    root = _repo(repo)
    seen = []
    real = D.prepare_dispatch

    def spy(ctx, context=None, **kw):
        seen.append(ctx.get("role"))
        return real(ctx, context, **kw)

    monkeypatch.setattr(D, "prepare_dispatch", spy)
    _create(root, "fix add", "--check", "true", "--model", "fake")
    # group dispatch through the real _dispatch (no handover, one pinned write subtask)
    (root / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    spec = {"title": "g", "budget": {"max_tasks": 4},
            "subtasks": [{"id": "w", "kind": "write", "goal": "fix add", "paths": ["calc.py"]}]}
    gid = G.cmd_group(Ctx(root=root, cwd=root, config=load_config(root)),
                      SimpleNamespace(group_cmd="create", file=_write_spec(root, spec),
                                      allow_overlap=False)).data["id"]
    G.step(Ctx(root=root, cwd=root, config=load_config(root)), gid)
    assert G.load_state(gid)["subtasks"]["w"].get("task_id")
    assert seen and seen[-1] == "write", seen


def _write_spec(root, spec):
    p = root / "group.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    return str(p)


@pytest.fixture
def group_home_default(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))


# ---------------------------------------------------------------- files-first default


def test_the_pack_states_the_first_edit_expectation_in_the_must_zone(repo):
    root = _repo(repo)
    _ctx, out = _create(root, "fix add", "--check", "true", "--model", "fake")
    t = tasks.load(root, out["id"])
    assert t.get("dispatch_first_edit") is True
    p = pack.build(root, {}, t, "codex", root, root / ".agentkit" / "tasks" / t["id"])
    assert "first edit" in p.brief.lower()
    row = next(k for k in p.manifest["kept"] if k.get("id") == "dispatch-first-edit")
    assert row["must"] is True


def test_a_plain_task_without_a_dispatch_gets_no_extra_line(repo):
    root = _repo(repo)
    p = pack.build(root, {}, {"id": "tp", "goal": "fix add", "checks": [], "allow": ["calc.py"],
                              "base": "HEAD"}, "codex", root, root / ".agentkit" / "tasks" / "tp")
    assert "first edit before" not in p.brief.lower() and "dispatch-first-edit" not in json.dumps(p.manifest)


# ---------------------------------------------------------------- zero-edit brake


class _ScriptClient:
    def __init__(self, calls):
        self.calls, self.requests = list(calls), []

    def chat(self, messages, tools=None, timeout=None, max_tokens=None):
        self.requests.append({"messages": list(messages), "tools": tools})
        if self.calls:
            name, args = self.calls.pop(0)
            tcs = [{"id": f"c{len(self.requests)}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}]
        else:
            tcs = []
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": tcs},
                             "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


class _Events:
    def __init__(self):
        self.rows = []

    def emit(self, event, **kw):
        self.rows.append({"event": event, **kw})


def _worktree(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "a.py").write_text("A = 1\nB = 2\n", encoding="utf-8")
    git(wt, "init", "-q", "-b", "main")
    git(wt, "add", ".")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return wt


def _spec():
    return ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")


def _brake_calls(n=30):
    # distinct reads: no new-info guard, no identical-result dedup, and never an edit
    return [("search", {"pattern": f"term{i}"}) for i in range(n)] + [("finish", {"summary": "done"})]


def test_zero_edit_brake_injects_one_steering_reminder_and_records_it(tmp_path):
    wt = _worktree(tmp_path)
    events = _Events()
    task = {"id": "t123abc", "goal": "fix", "checks": [], "allow": [], "model": "fake", "budget": {}}
    client = _ScriptClient(_brake_calls(30))
    w = Worker(_spec(), wt, tmp_path, task, client=client, events=events,
               cfg={"backoff_s": 0, "explore_limit": 100, "zero_edit_brake": 5})
    out = w.run("")
    assert out.status in ("submitted", "failed", "stopped")
    brake = [m for m in w.messages
             if m.get("role") == "user" and "Brake:" in str(m.get("content", ""))]
    assert len(brake) == 1, "the brake must inject exactly one delta-only steering reminder"
    rows = [e for e in events.rows if e.get("event") == "zero_edit_brake"]
    assert len(rows) == 1 and rows[0]["tool_calls"] >= 5


def test_zero_edit_brake_can_be_disabled(tmp_path):
    wt = _worktree(tmp_path)
    task = {"id": "t123abc", "goal": "fix", "checks": [], "allow": [], "model": "fake", "budget": {}}
    client = _ScriptClient(_brake_calls(30))
    out = Worker(_spec(), wt, tmp_path, task, client=client, cfg={"backoff_s": 0, "explore_limit": 100,
                                                                  "zero_edit_brake": 0}).run("")
    assert out.status in ("submitted", "failed", "stopped")
    assert not [m for r in client.requests for m in r["messages"]
                if m.get("role") == "user" and "Brake:" in str(m.get("content", ""))]


def test_a_manager_steer_is_delivered_through_the_same_channel(tmp_path):
    wt = _worktree(tmp_path)
    task = {"id": "t123abc", "goal": "fix", "checks": [], "allow": [], "model": "fake", "budget": {}}
    client = _ScriptClient([("search", {"pattern": "x"}), ("finish", {"summary": "done"})])
    w = Worker(_spec(), wt, tmp_path, task, client=client, cfg={"backoff_s": 0, "zero_edit_brake": 0})
    w.steer("stay inside calc.py")
    w.run("")
    texts = [m.get("content") for r in client.requests for m in r["messages"] if m.get("role") == "user"]
    assert any("stay inside calc.py" in str(x) for x in texts)


def test_task_steer_reaches_a_running_worker_through_the_record(repo):
    """The CLI seam: `task steer` on a running task queues it; the worker's poll pops it once."""
    root = _repo(repo)
    _ctx, out = _create(root, "fix add", "--check", "true", "--model", "fake")
    tid = out["id"]
    t = tasks.load(root, tid)
    t["status"] = "running"
    tasks.save(root, t)
    assert tasks.steer(root, tid, "keep the API")["steering"] == ["keep the API"]
    assert tasks.load(root, tid)["midrun_steering"] == ["keep the API"]
    assert tasks._take_midrun_steering(root, tid) == ["keep the API"]
    assert tasks._take_midrun_steering(root, tid) == []      # delivered exactly once


def test_task_steer_on_a_finished_task_is_still_refused(repo):
    from agentkit.core import AKError

    root = _repo(repo)
    _ctx, out = _create(root, "fix add", "--check", "true", "--model", "fake")
    t = tasks.load(root, out["id"])
    t["status"] = "done"
    tasks.save(root, t)
    with pytest.raises(AKError) as e:
        tasks.steer(root, out["id"], "late")
    assert e.value.code == "AK-TASK-STATE"
