# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Short plan step: bounded numbered plans, never truncated into a half-plan."""
import json

from conftest import git

from agentkit.models import ModelSpec
from agentkit.worker import PLAN_MAX_CHARS, PLAN_MAX_LINES, SYSTEM, Worker, plan_error, resume_context

from test_task_control_unit import _ScriptClient


def _worker(tmp_path, steps):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "a.py").write_text("A = 1\n", encoding="utf-8")
    git(wt, "init", "-q", "-b", "main")
    git(wt, "add", ".")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    spec = ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")
    task = {"id": "t123abc", "goal": "fix", "checks": [], "allow": [], "model": "fake", "budget": {}}
    client = _ScriptClient([("plan", {"plan": steps}), ("finish", {"summary": "done"})])
    transcript = tmp_path / "transcript.jsonl"
    worker = Worker(spec, wt, tmp_path, task, client=client, transcript=transcript,
                    cfg={"backoff_s": 0, "max_rounds": 20})
    return worker, client, transcript, task


def test_plan_error_bounds():
    assert plan_error("1. read a.py\n2. edit a.py\n3. run tests") is None
    assert plan_error("1. read a.py") is None
    assert plan_error("") == "plan needs the numbered plan"
    assert plan_error("read a.py") and "numbered" in plan_error("read a.py")
    assert f"at most {PLAN_MAX_LINES}" in plan_error("1. a\n2. b\n3. c\n4. d")
    assert f"at most {PLAN_MAX_CHARS}" in plan_error("1. " + "x" * PLAN_MAX_CHARS)


def test_short_plan_is_recorded_and_survives_resume(tmp_path):
    steps = "1. read a.py\n2. edit a.py\n3. run tests"
    worker, client, transcript, task = _worker(tmp_path, steps)
    out = worker.run("")
    assert out.status == "submitted" and worker.plan_text == steps
    tools = [m for r in client.requests for m in r["messages"] if m["role"] == "tool"]
    assert any("short plan recorded" in m["content"] for m in tools)
    ctx = resume_context(transcript, worker.wt, "HEAD", {**task, "status": "paused"})
    assert "Plan:" in ctx and steps in ctx


def test_long_plan_is_refused_not_silently_truncated(tmp_path):
    steps = "1. " + "x" * (PLAN_MAX_CHARS + 1)
    worker, client, _, _ = _worker(tmp_path, steps)
    out = worker.run("")
    assert out.status == "submitted"
    assert worker.plan_text == ""
    tools = [m for r in client.requests for m in r["messages"] if m["role"] == "tool"]
    assert any("plan too long" in m["content"] for m in tools)
    assert all(steps[:100] not in m["content"] for m in tools)


def test_system_prompt_asks_for_a_short_plan():
    assert "at most 3 short numbered steps" in SYSTEM
    assert "Record a SHORT numbered plan" in json.dumps(
        [t for t in __import__("agentkit.worker", fromlist=["TOOLS_SPEC"]).TOOLS_SPEC if t[0] == "plan"])
