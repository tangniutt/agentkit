# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Stall brakes: core-edit brake, read-only loop brake, semantic progress, budget-resume gate.

Sabotage-proof intent (the slice this file ships with):

- a worker that only writes/edits TEST files is stopped as ``blocked-no-core-edit``;
- a worker that edits core source is never stopped by these brakes, however many rounds it runs;
- ``find /`` (any absolute path outside the worktree) is blocked before it runs;
- reading the same file through Bash three times is blocked and steered to the read tool;
- a new pytest result counts as state change even when the diff only touched test files;
- every threshold is config-gated and 0 disables that brake.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from agentkit import tasks
from agentkit.config import config_problems, load_config
from agentkit.core import Ctx
from agentkit.models import ModelSpec
from agentkit.worker import Worker, budget_resume_steer
from conftest import git


# ---------------------------------------------------------------- harness


@pytest.fixture(autouse=True)
def _in_worktree(tmp_path, monkeypatch):
    """A dispatched worker runs with its shell cwd inside the worktree (tasks.run_task chdirs).
    Unit tests must do the same or `run` commands execute in the repo root instead."""
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    monkeypatch.chdir(wt)


class _ScriptClient:
    """Replays scripted tool calls; keeps every request so tests can inspect the messages."""

    def __init__(self, calls):
        self.calls = list(calls)
        self.requests = []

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


def _worktree(tmp_path, files=("a.py",)):
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    for name in files:
        (wt / name).write_text("A = 1\nB = 2\n", encoding="utf-8")
    git(wt, "init", "-q", "-b", "main")
    git(wt, "add", ".")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return wt


def _task(subject="fix"):
    return {"id": "t123abc", "goal": subject, "checks": [], "allow": [], "model": "fake", "budget": {}}


def _spec():
    return ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")


def _cfg(**kw):
    base = {"backoff_s": 0, "explore_limit": 1000, "stuck_rounds": 60, "zero_edit_brake": 0}
    base.update(kw)
    return base


def _tool_results(client):
    """Distinct tool results the model saw (requests accumulate, so de-duplicate)."""
    out = []
    for req in client.requests:
        for m in req["messages"]:
            if m.get("role") == "tool":
                out.append(str(m.get("content") or ""))
    return list(dict.fromkeys(out))


def _user_texts(client):
    """Every user message the model saw, counted once per distinct text (requests accumulate)."""
    texts = [str(m.get("content") or "") for req in client.requests for m in req["messages"]
             if m.get("role") == "user"]
    return list(dict.fromkeys(texts))


# ---------------------------------------------------------------- core-edit brake


def test_a_test_file_only_worker_is_stopped_as_blocked_no_core_edit(tmp_path):
    """Writing tests grants a one-time grace, never permanent exemption."""
    wt = _worktree(tmp_path)
    other = wt / "other.py"
    other.write_text("X = 0\n", encoding="utf-8")
    git(wt, "add", ".")
    calls = [("create", {"path": "tests/test_only.py", "content": f"def test_x():\n    assert {i}\n",
                         "overwrite": True})
             for i in range(20)]
    calls.append(("finish", {"summary": "done"}))
    client = _ScriptClient(calls)
    events = _Events()
    w = Worker(_spec(), wt, tmp_path, _task(), client=client, events=events,
               cfg=_cfg(core_edit_steer=4, core_edit_stop=8, test_edit_grace=2))
    out = w.run("")
    assert out.status == "failed", out.reason
    assert "blocked-no-core-edit" in (out.reason or "")
    assert out.stopped == "stuck"
    # the steering reminder was injected exactly once, before the stop
    steer = [m for m in _user_texts(client) if "edit core source" in m]
    assert len(steer) == 1, steer
    assert [e for e in events.rows if e.get("event") == "core_edit_brake"]
    assert [e for e in events.rows if e.get("event") == "core_edit_stop"]


def test_a_core_editing_worker_is_never_stopped_by_the_brakes(tmp_path):
    """No round cap on productive work: 14 core edits with tiny thresholds keep going."""
    wt = _worktree(tmp_path)
    calls = [("create", {"path": "a.py", "content": f"A = {i}\nB = 2\n", "overwrite": True})
             for i in range(1, 15)]
    calls.append(("finish", {"summary": "done"}))
    client = _ScriptClient(calls)
    out = Worker(_spec(), wt, tmp_path, _task(), client=client,
                 cfg=_cfg(core_edit_steer=2, core_edit_stop=3)).run("")
    assert out.status == "submitted", out.reason
    assert not [m for m in _user_texts(client) if "edit core source" in m]


def test_one_early_core_edit_is_not_a_permanent_exemption(tmp_path):
    """A single core edit then endless exploration still trips the brake: it keys on the absence
    of core progress SINCE the last core edit, not on having edited once."""
    wt = _worktree(tmp_path)
    calls = [("create", {"path": "a.py", "content": "A = 9\nB = 2\n", "overwrite": True})]
    calls += [("search", {"pattern": f"term{i}"}) for i in range(12)]
    calls.append(("finish", {"summary": "done"}))
    client = _ScriptClient(calls)
    events = _Events()
    out = Worker(_spec(), wt, tmp_path, _task(), client=client, events=events,
                 cfg=_cfg(core_edit_steer=100, core_edit_stop=4)).run("")
    assert out.status == "failed", out.reason
    assert [e for e in events.rows if e.get("event") == "core_edit_stop"]


def test_writing_a_test_file_delays_the_stop_by_the_grace_once(tmp_path):
    """A test write before any core edit earns +grace rounds, counted only once."""
    wt = _worktree(tmp_path)
    calls = [("create", {"path": "tests/test_g.py", "content": f"# {i}\n", "overwrite": True}) for i in range(10)]
    calls.append(("finish", {"summary": "done"}))
    client = _ScriptClient(calls)
    events = _Events()
    out = Worker(_spec(), wt, tmp_path, _task(), client=client, events=events,
                 cfg=_cfg(core_edit_steer=100, core_edit_stop=4, test_edit_grace=3)).run("")
    assert out.status == "failed", out.reason
    stops = [e for e in events.rows if e.get("event") == "core_edit_stop"]
    # the grace moved the stop from round 4 to round 7 (4 + 3), and only once
    assert stops and stops[0]["rounds"] == 7, stops


# ---------------------------------------------------------------- read-only loop brake


def test_find_root_is_blocked_before_it_runs(tmp_path):
    wt = _worktree(tmp_path)
    client = _ScriptClient([("run", {"command": "find / -name '*.py'"}), ("finish", {"summary": "done"})])
    events = _Events()
    out = Worker(_spec(), wt, tmp_path, _task(), client=client, events=events, cfg=_cfg()).run("")
    assert out.status == "submitted", out.reason
    blocked = [r for r in _tool_results(client) if "outside the workspace" in r]
    assert blocked, _tool_results(client)
    assert [e for e in events.rows if e.get("event") == "readonly_brake"]
    # the worker is steered back to the repo
    assert any("inside the workspace" in m or "inside the repo" in m for m in _user_texts(client))


def test_three_bash_reads_of_the_same_file_are_blocked(tmp_path):
    wt = _worktree(tmp_path)
    client = _ScriptClient([("run", {"command": "cat a.py"}), ("run", {"command": "head -1 a.py"}),
                            ("run", {"command": "tail -1 a.py"}), ("finish", {"summary": "done"})])
    events = _Events()
    out = Worker(_spec(), wt, tmp_path, _task(), client=client, events=events, cfg=_cfg()).run("")
    assert out.status == "submitted", out.reason
    blocked = [r for r in _tool_results(client) if "same file" in r]
    assert len(blocked) == 1, _tool_results(client)
    assert any("`read` tool" in m for m in _user_texts(client))
    assert [e for e in events.rows if e.get("event") == "readonly_brake"]


def test_a_long_read_only_streak_gets_one_steer(tmp_path):
    wt = _worktree(tmp_path)
    (wt / "b.py").write_text("C = 3\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "b")
    calls = [("search", {"pattern": f"term{i}"}) for i in range(12)]
    calls.append(("finish", {"summary": "done"}))
    client = _ScriptClient(calls)
    events = _Events()
    out = Worker(_spec(), wt, tmp_path, _task(), client=client, events=events,
                 cfg=_cfg(readonly_steer=6)).run("")
    assert out.status in ("submitted", "failed")
    assert [e for e in events.rows if e.get("event") == "readonly_steer"]
    steers = [m for m in _user_texts(client) if "read-only" in m.lower() or "read only" in m.lower()]
    assert steers


def test_the_read_only_steer_can_be_disabled(tmp_path):
    wt = _worktree(tmp_path)
    calls = [("search", {"pattern": f"term{i}"}) for i in range(12)]
    calls.append(("finish", {"summary": "done"}))
    client = _ScriptClient(calls)
    events = _Events()
    out = Worker(_spec(), wt, tmp_path, _task(), client=client, events=events,
                 cfg=_cfg(readonly_steer=0)).run("")
    assert out.status in ("submitted", "failed")
    assert not [e for e in events.rows if e.get("event") == "readonly_steer"]


# ---------------------------------------------------------------- semantic progress


def test_a_new_pytest_result_counts_as_state_change(tmp_path):
    """The only diff between rounds is in test files, but pytest's result changes each run:
    the no-progress guard must see that as progress (three failing runs with stuck_rounds=2)."""
    wt = _worktree(tmp_path)
    (wt / "tests").mkdir()
    (wt / "tests" / "test_counter.py").write_text(
        "import pathlib\n\n\ndef test_counter():\n    p = pathlib.Path('tests/counter.txt')\n"
        "    n = int(p.read_text()) + 1 if p.exists() else 1\n    p.write_text(str(n))\n"
        "    assert n > 99, f'count {n}'\n", encoding="utf-8")
    git(wt, "add", "-A")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "t")
    cmd = f"{sys.executable} -m pytest tests/test_counter.py -q"
    client = _ScriptClient([("run", {"command": cmd}) for _ in range(3)] + [("finish", {"summary": "done"})])
    out = Worker(_spec(), wt, tmp_path, _task(), client=client,
                 cfg=_cfg(stuck_rounds=2, explore_limit=1000)).run("")
    assert out.status == "submitted", f"pytest state change was not seen as progress: {out.reason}"


# ---------------------------------------------------------------- config + resume gate


def test_every_new_threshold_is_config_gated_and_validated():
    cfg = {"worker": {"core_edit_steer": 15, "core_edit_stop": 25, "test_edit_grace": 5,
                      "readonly_steer": 10, "bash_same_file_limit": 3}}
    assert config_problems(cfg) == []
    for key, value, expected in (("core_edit_steer", -1, "an integer >= 0"),
                                 ("core_edit_stop", "x", "an integer >= 0"),
                                 ("bash_same_file_limit", 1.5, "an integer >= 0")):
        assert any(key in p for p in config_problems({"worker": {key: value}})), (key, expected)


def test_defaults_are_on_and_zero_disables_each_brake(tmp_path):
    wt = _worktree(tmp_path)
    task = _task()
    on = Worker(_spec(), wt, tmp_path, task, cfg={"backoff_s": 0})
    assert on.core_edit_steer and on.core_edit_stop and on.readonly_steer and on.bash_same_file_limit
    off = Worker(_spec(), wt, tmp_path, task, cfg={"backoff_s": 0, "core_edit_steer": 0, "core_edit_stop": 0,
                                                   "readonly_steer": 0, "bash_same_file_limit": 0})
    assert (off.core_edit_steer, off.core_edit_stop, off.readonly_steer, off.bash_same_file_limit) == (0, 0, 0, 0)


def test_budget_resume_always_injects_a_changed_state_steer():
    """A budget stop must never be resumed unchanged: the resume carries an explicit steer."""
    steer = budget_resume_steer({"stopped": "budget", "rounds": 12, "tokens_in": 900, "tokens_out": 100})
    assert steer and "budget" in steer.lower()
    assert budget_resume_steer({"stopped": "stuck"}) is None


def test_resume_after_a_budget_stop_appends_the_steer(repo):
    """The tasks.resume seam: a budget stop is resumed WITH a changed state (goal + steering)."""
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "fix")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n'
        '[sandbox]\nmode = "policy"\n\n[pack]\nenabled = false\n', encoding="utf-8")
    from agentkit.cli import build_parser

    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    out = tasks.create(ctx, build_parser().parse_args(
        ["task", "create", "fix add", "--check", "true", "--model", "fake"]))
    t = tasks.load(repo, out["id"])
    t.update(status="stopped", stopped="budget", reason="budget exceeded", rounds=5,
             budget={"tokens": 1000})
    tasks.save(repo, t)
    from types import SimpleNamespace

    args = SimpleNamespace(ids=[t["id"]], budget_tokens=2000, budget_usd=None, budget_minutes=None,
                           model=None, tier=None, backend=None, all_paused=False)
    tasks.resume(ctx, args)
    fresh = tasks.load(repo, t["id"])
    assert "STEER:" in str(fresh.get("goal") or ""), fresh.get("goal")
    assert budget_resume_steer({"stopped": "budget", "rounds": 5}) in (fresh.get("steering") or [])
