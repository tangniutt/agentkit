# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""A brake stop is resumed with a changed plan, and its steer is not re-emitted.

Evidence (HANDOVER queue item 6, citail2/citail3): a worker stopped for
``AK-WORKER-NO-CORE-EDIT`` was resumed with no steer at all. The resumed segment
replayed the same survey, so the same brake fired again and the task burnt a
second segment to learn nothing. Budget stops already carry a resume steer;
brake stops must too, and a brake steer already delivered in the episode must
not be delivered twice.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from agentkit import tasks
from agentkit.cli import build_parser
from agentkit.config import load_config
from agentkit.core import Ctx
from agentkit.models import ModelSpec
from agentkit.worker import CORE_EDIT_CODE, Worker, resume_steer
from conftest import git


@pytest.fixture(autouse=True)
def _in_worktree(tmp_path, monkeypatch):
    """A dispatched worker runs with its shell cwd inside the worktree (tasks.run_task chdirs)."""
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    monkeypatch.chdir(wt)


class _ScriptClient:
    def __init__(self, calls):
        self.calls = list(calls)
        self.requests = []

    def chat(self, messages, tools=None, timeout=None, max_tokens=None):
        self.requests.append({"messages": list(messages)})
        name, args = self.calls.pop(0) if self.calls else ("finish", {"summary": "done"})
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{len(self.requests)}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}]}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


class _Events:
    def __init__(self):
        self.rows = []

    def emit(self, event, **kw):
        self.rows.append({"event": event, **kw})


def _spec():
    return ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")


def _cfg(**kw):
    base = {"backoff_s": 0, "explore_limit": 1000, "stuck_rounds": 60,
            "zero_edit_brake": 0, "readonly_steer": 0}
    base.update(kw)
    return base


def _worktree(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    (wt / "a.py").write_text("A = 1\nB = 2\n", encoding="utf-8")
    git(wt, "init", "-q", "-b", "main")
    git(wt, "add", ".")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return wt


def test_resume_steer_covers_brake_stop_without_weakening_budget_contract():
    """A brake stop gets a changed-state steer; the budget-only helper is unchanged."""
    brake = resume_steer({"stopped": "stuck", "error_code": CORE_EDIT_CODE,
                          "rounds": 25, "reason": "blocked-no-core-edit: 25 rounds"})
    assert brake and "core edit" in brake.lower()
    assert "25" in brake
    external = resume_steer({"stopped": "no_core_edit", "error_code": CORE_EDIT_CODE, "rounds": 25})
    assert external and "core edit" in external.lower()
    budget = resume_steer({"stopped": "budget", "rounds": 12, "tokens_in": 900, "tokens_out": 100})
    assert budget and "budget" in budget.lower()
    assert resume_steer({"stopped": "stuck", "error_code": "AK-WORKER-CRASH"}) is None


@pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")
def test_brake_stop_resume_appends_the_changed_state_steer(repo):
    """The tasks.resume seam: a brake stop is resumed WITH a steer, not unchanged."""
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n'
        '[sandbox]\nmode = "policy"\n\n[pack]\nenabled = false\n', encoding="utf-8")
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    out = tasks.create(ctx, build_parser().parse_args(
        ["task", "create", "fix add", "--check", "true", "--model", "fake"]))
    t = tasks.load(repo, out["id"])
    t.update(status="stopped", stopped="stuck", error_code=CORE_EDIT_CODE,
             reason="blocked-no-core-edit: 25 rounds with no edit to non-test source", rounds=25)
    tasks.save(repo, t)
    args = SimpleNamespace(ids=[t["id"]], budget_tokens=None, budget_usd=None, budget_minutes=None,
                           model=None, tier=None, backend=None, all_paused=False)
    tasks.resume(ctx, args)
    fresh = tasks.load(repo, t["id"])
    assert "STEER:" in str(fresh.get("goal") or "")
    assert resume_steer({"stopped": "stuck", "error_code": CORE_EDIT_CODE,
                         "rounds": 25}) in (fresh.get("steering") or [])
    assert fresh.get("brake_resumed") == 1
    assert "stopped" not in fresh and "error_code" not in fresh


def test_delivered_brake_steer_is_not_reemitted_after_resume(tmp_path):
    """A resumed segment knows the episode's steer was already delivered."""
    wt = _worktree(tmp_path)
    # Three survey rounds cross the steer threshold (2) but not the stop threshold (4).
    calls = [("read", {"spec": "a.py"}) for _ in range(3)]
    cfg = _cfg(core_edit_steer=2, core_edit_stop=4, test_edit_grace=0)
    task = {"id": "tbrake1", "goal": "fix", "checks": [], "allow": [], "model": "fake",
            "budget": {}, "resumes": 1, "brake_steer_delivered": True}

    client, events = _ScriptClient(calls), _Events()
    result = Worker(_spec(), wt, tmp_path, task, client=client, events=events, cfg=cfg).run("")
    assert result.status == "submitted"
    assert not [e for e in events.rows if e.get("event") == "core_edit_brake"], events.rows
    assert not any("edit core source" in str(m.get("content") or "")
                   for req in client.requests for m in req["messages"] if m.get("role") == "user")

    # Control: a fresh brake episode still steers normally.
    client2, events2 = _ScriptClient(list(calls)), _Events()
    fresh = {**task, "brake_steer_delivered": False}
    Worker(_spec(), wt, tmp_path, fresh, client=client2, events=events2, cfg=cfg).run("")
    assert [e for e in events2.rows if e.get("event") == "core_edit_brake"]
