# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Task diff, steering, questions and supervisor decisions."""
import json

import pytest

from agentkit import sandbox, tasks
from agentkit.cli import build_parser
from agentkit.config import load_config
from agentkit.core import AKError, Ctx
from agentkit.models import ModelSpec
from agentkit.worker import STUCK_ROUNDS, Worker, resume_context
from conftest import git


def _task(repo, **kw):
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
            "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "status": "paused",
            "created": 1, "rounds": 1, "tokens": 10, "usd": 0.0, "verdict": "pass"}
    task.update(kw)
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n', encoding="utf-8")
    return tid, wt


def test_compact_status_exposes_heartbeat_idle(repo):
    import time

    tid, _ = _task(repo, status="running")
    path = repo / ".agentkit" / "tasks" / tid / "task.json"
    task = json.loads(path.read_text(encoding="utf-8"))
    task["updated"] = time.time() - 12
    path.write_text(json.dumps(task), encoding="utf-8")
    status = tasks.compact_status(repo, tasks.load(repo, tid))
    assert 11 <= status["idle_s"] <= 13


def test_cancel_paused_task_is_terminal(repo):
    tid, _ = _task(repo, status="paused")
    result = tasks.cancel(repo, tid)
    assert result["status"] == "cancelled"
    task = tasks.load(repo, tid)
    assert task["status"] == "cancelled" and task["error_code"] == "AK-TASK-CANCELLED"


def test_compact_status_exposes_paused_age(repo):
    import time

    tid, _ = _task(repo, status="paused", ended=time.time() - 9)
    status = tasks.compact_status(repo, tasks.load(repo, tid))
    assert 8 <= status["paused_s"] <= 10


def test_resume_all_paused_is_explicit_batch(repo, monkeypatch):
    first, _ = _task(repo, status="paused")
    tasks.save(repo, {"id": "t456def", "status": "paused", "created": 1, "rounds": 0, "tokens": 0})
    resumed = []

    def resume(ctx, a):
        resumed.append(a.ids[0])
        return {"id": a.ids[0], "status": "queued"}

    monkeypatch.setattr(tasks, "resume", resume)
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    result = tasks.cmd_task(ctx, build_parser().parse_args(["task", "resume", "--all-paused"]))
    assert result.data["resumed"] == [first, "t456def"]
    assert resumed == [first, "t456def"]


def test_task_diff_includes_tracked_and_untracked(repo):
    tid, wt = _task(repo)
    (wt / "a.py").write_text("A = 2\n", encoding="utf-8")
    (wt / "new.py").write_text("NEW = 1\n", encoding="utf-8")
    r = tasks.task_diff(Ctx(root=repo, cwd=repo), tid)
    text = "\n".join(r.data["diff"])
    assert "A = 2" in text and "new.py" in text and "NEW = 1" in text


def test_task_diff_and_accept_cli_dispatch(repo):
    tid, wt = _task(repo)
    (wt / "a.py").write_text("A = 2\n", encoding="utf-8")
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    diff = tasks.cmd_task(ctx, build_parser().parse_args(["task", "diff", tid]))
    assert "A = 2" in "\n".join(diff.data["diff"])
    accepted = tasks.cmd_task(ctx, build_parser().parse_args(["task", "accept", tid]))
    assert accepted.data["accepted"] and not accepted.data["merged"]


def test_task_steer_and_reject_cli_dispatch(repo):
    tid, _ = _task(repo)
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    steered = tasks.cmd_task(ctx, build_parser().parse_args(["task", "steer", tid, "keep API"]))
    assert steered.data["steering"] == ["keep API"]
    rejected = tasks.cmd_task(ctx, build_parser().parse_args(["task", "reject", tid, "wrong fix"]))
    assert rejected.data["rejected"] and tasks.load(repo, tid)["rejection_reason"] == "wrong fix"


def test_task_answer_cli_dispatch(repo, monkeypatch):
    tid, _ = _task(repo, question={"question": "compatible?"}, waiting=True)
    monkeypatch.setattr(tasks, "schedule", lambda _root: None)
    monkeypatch.setattr(sandbox, "available", lambda: True)
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    answered = tasks.cmd_task(ctx, build_parser().parse_args(["task", "answer", tid, "yes"]))
    assert answered.data["resumes"] == 1
    assert "ANSWER: yes" in tasks.load(repo, tid)["goal"]


def test_steer_updates_paused_task(repo):
    tid, _ = _task(repo)
    out = tasks.steer(repo, tid, "keep public API")
    assert out["steering"] == ["keep public API"]
    assert "STEER: keep public API" in tasks.load(repo, tid)["goal"]


def test_answer_clears_question_and_resumes(repo, monkeypatch):
    tid, _ = _task(repo, question={"question": "compatible?"}, waiting=True)
    monkeypatch.setattr(tasks, "schedule", lambda root: None)
    monkeypatch.setattr(sandbox, "available", lambda: True)
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    out = tasks.answer(ctx, tid, "yes")
    assert out["resumes"] == 1
    t = tasks.load(repo, tid)
    assert "question" not in t and "ANSWER: yes" in t["goal"] and t["answers"][0]["answer"] == "yes"


def test_accept_requires_pass_and_reject_records_reason(repo):
    tid, _ = _task(repo)
    accepted = tasks.decide(repo, tid, True, actor="human")
    assert accepted["accepted"] and not accepted["merged"]
    rejected = tasks.decide(repo, tid, False, "wrong approach", actor="human")
    assert rejected["rejected"] and tasks.load(repo, tid)["rejection_reason"] == "wrong approach"


def _receipt(repo, tid, checks):
    d = repo / ".agentkit" / "tasks" / tid
    flags = [{"flag": "tests_modified", "paths": ["tests/x.py"]}]
    (d / "receipt.json").write_text(
        json.dumps({"checks": checks, "suspicious": flags}), encoding="utf-8")
    return flags


def test_accept_force_needs_review_all_checks_pass(repo):
    tid, _ = _task(repo, verdict="needs_review")
    flags = _receipt(repo, tid, [{"result": "pass"}, {"result": "pass"}])
    out = tasks.decide(repo, tid, True, force=True, actor="human")
    assert out["accepted"]
    rec = tasks.load(repo, tid)
    assert rec["suspicious_override"] == {"forced": True, "flags": flags}


def test_accept_force_refuses_failed_check(repo):
    tid, _ = _task(repo, verdict="needs_review")
    _receipt(repo, tid, [{"result": "pass"}, {"result": "fail"}])
    with pytest.raises(AKError) as exc:
        tasks.decide(repo, tid, True, force=True, actor="human")
    assert exc.value.code == "AK-TASK-STATE"


def test_accept_force_needs_review_without_force_refuses(repo):
    tid, _ = _task(repo, verdict="needs_review")
    _receipt(repo, tid, [{"result": "pass"}])
    with pytest.raises(AKError) as exc:
        tasks.decide(repo, tid, True, actor="human")
    assert exc.value.code == "AK-TASK-STATE"


def test_accept_force_cli_dispatch(repo):
    tid, _ = _task(repo, verdict="needs_review")
    flags = _receipt(repo, tid, [{"result": "pass"}])
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    accepted = tasks.cmd_task(ctx, build_parser().parse_args(["task", "accept", tid, "--force"]))
    assert accepted.data["accepted"]
    assert tasks.load(repo, tid)["suspicious_override"] == {"forced": True, "flags": flags}


class _AskClient:
    def chat(self, messages, tools=None, timeout=None, max_tokens=None):
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "ask1", "type": "function", "function": {"name": "ask", "arguments": json.dumps(
                {"question": "Use the old API?", "options": ["yes", "no"], "recommendation": "yes", "blocking": True})}}
        ]}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def test_worker_ask_pauses_with_structured_question(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")
    task = {"id": "t123abc", "goal": "fix", "checks": ["true"], "allow": [], "model": "fake", "budget": {}}
    out = Worker(spec, wt, tmp_path, task, client=_AskClient(), cfg={"backoff_s": 0}).run("")
    assert out.status == "paused" and out.code == "AK-TASK-WAITING"
    assert out.question["question"] == "Use the old API?" and out.question["options"] == ["yes", "no"]


def test_watchdog_budget_fixed(tmp_path):
    """The stall guard is a fixed constant (25, inside the documented 10..25 range) and does
    not derive from any round configuration; an explicit [worker] stuck_rounds still wins."""
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")
    task = {"id": "t123abc", "goal": "fix", "checks": ["true"], "allow": [], "model": "fake", "budget": {}}
    assert STUCK_ROUNDS == 25
    for max_rounds in (1, 20, 40, 100, 100_000):
        w = Worker(spec, wt, tmp_path, task, cfg={"max_rounds": max_rounds, "backoff_s": 0})
        assert w.stuck_rounds == STUCK_ROUNDS, max_rounds
    # no round settings at all: still the same fixed constant
    assert Worker(spec, wt, tmp_path, task, cfg={"backoff_s": 0}).stuck_rounds == STUCK_ROUNDS
    # the documented escape hatch: an explicit stuck_rounds is honored as-is
    explicit = Worker(spec, wt, tmp_path, task,
                      cfg={"max_rounds": 100, "stuck_rounds": 7, "backoff_s": 0})
    assert explicit.stuck_rounds == 7


def test_accept_lands_worktree_changes_on_task_branch(repo):
    """Issue #14: external-backend tasks leave changes uncommitted, so the branch that
    accept tells the supervisor to merge has nothing on it. Accept must land the
    verified working-tree changes on the task branch first."""
    tid, wt = _task(repo)
    (wt / "a.py").write_text("A = 2\n", encoding="utf-8")
    (wt / "new.py").write_text("NEW = 1\n", encoding="utf-8")
    (wt / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    (wt / "ignored.log").write_text("noise\n", encoding="utf-8")
    accepted = tasks.decide(repo, tid, True, actor="human")
    assert accepted["accepted"] and accepted.get("committed"), accepted
    assert tasks._git(repo, "show", f"agentkit/{tid}:a.py") == "A = 2\n"
    assert tasks._git(repo, "show", f"agentkit/{tid}:new.py") == "NEW = 1\n"
    tree = tasks._git(repo, "ls-tree", "-r", "--name-only", f"agentkit/{tid}")
    assert "ignored.log" not in tree
    # the documented next step now actually merges the work
    tasks._git(repo, "merge", "-q", f"agentkit/{tid}")
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (repo / "new.py").read_text(encoding="utf-8") == "NEW = 1\n"


def test_accept_lands_staged_deletions(repo):
    """Regression (found dogfooding on a real project, 2026-12-02): a worker that
    deletes files with `git rm` leaves the deletions already staged; the landing
    `git add -A -- <paths>` then fails with 'pathspec did not match any files'
    and accept aborts. Accept must land staged deletions like any other change."""
    tid, wt = _task(repo)
    (wt / "new.py").write_text("NEW = 1\n", encoding="utf-8")
    tasks._git(wt, "rm", "-q", "a.py")
    accepted = tasks.decide(repo, tid, True, actor="human")
    assert accepted["accepted"] and accepted.get("committed"), accepted
    tree = tasks._git(repo, "ls-tree", "-r", "--name-only", f"agentkit/{tid}")
    assert "a.py" not in tree and "new.py" in tree
    tasks._git(repo, "merge", "-q", f"agentkit/{tid}")
    assert not (repo / "a.py").exists()
    assert (repo / "new.py").read_text(encoding="utf-8") == "NEW = 1\n"


def test_accept_with_clean_worktree_commits_nothing(repo):
    """Issue #14 guardrail: a no-change task must not gain a manufactured commit."""
    tid, _ = _task(repo)
    base = tasks._git(repo, "rev-parse", f"agentkit/{tid}").strip()
    accepted = tasks.decide(repo, tid, True, actor="human")
    assert accepted["accepted"] and not accepted.get("committed")
    assert tasks._git(repo, "rev-parse", f"agentkit/{tid}").strip() == base


class _ScriptClient:
    """Replays scripted tool calls and keeps every request so tests can inspect the messages."""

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


def test_finish_gate_requires_check_run(tmp_path):
    """W3: a finish without the declared check having run is refused once; the next request
    carries a gate message and nothing is submitted. After the check runs, finish is accepted."""
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")
    task = {"id": "t123abc", "goal": "fix", "checks": ["true"], "allow": [], "model": "fake", "budget": {}}
    client = _ScriptClient([("finish", {"summary": "done"}), ("run", {"command": "true"}), ("finish", {"summary": "done"})])
    out = Worker(spec, wt, tmp_path, task, client=client, cfg={"backoff_s": 0, "max_rounds": 20}).run("")
    assert out.status == "submitted", out.status
    gate = client.requests[1]["messages"][-1]
    assert gate["role"] == "user" and "true" in gate["content"] and "finish" in gate["content"]
    last_asst = [m for m in client.requests[2]["messages"] if m.get("role") == "assistant"][-1]
    assert [tc["function"]["name"] for tc in last_asst["tool_calls"]] == ["run"]


def test_plan_recorded_and_in_resume(tmp_path):
    """W3: plan text is stored on the worker and survives into the resume summary."""
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "a.py").write_text("A = 1\n", encoding="utf-8")
    git(wt, "init", "-q", "-b", "main")
    git(wt, "add", ".")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    spec = ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")
    task = {"id": "t123abc", "goal": "fix", "checks": [], "allow": [], "model": "fake", "budget": {}}
    transcript = tmp_path / "transcript.jsonl"
    steps = "1. read a.py\n2. edit a.py"
    client = _ScriptClient([("plan", {"plan": steps}), ("finish", {"summary": "done"})])
    worker = Worker(spec, wt, tmp_path, task, client=client, transcript=transcript,
                    cfg={"backoff_s": 0, "max_rounds": 20})
    out = worker.run("")
    assert out.status == "submitted" and worker.plan_text == steps
    ctx = resume_context(transcript, wt, "HEAD", {**task, "status": "paused"})
    assert "Plan:" in ctx and steps in ctx
