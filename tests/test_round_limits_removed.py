# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Acceptance: the round-limit mechanism is gone; the no-progress stall guard stays.

Owner directive 2026-12-05: no worker run may stop because it hit a round cap. Rounds are
still counted (telemetry), but the stop and the AK-WORKER-ROUNDS outcome are removed across
every backend, and the claude_code CLI gets no --max-turns argument. A worker that produces
nothing for many consecutive rounds is still stopped as stuck (anti-loop guard).
"""
import json
import sys
from pathlib import Path

import pytest

from agentkit.backends import ClaudeCodeBackend
from agentkit.config import config_problems, load_config
from agentkit.models import ModelSpec
from agentkit.worker import Worker
from conftest import git


# ---------------------------------------------------------------- helpers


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


def _worktree(tmp_path, files=("a.py",)):
    wt = tmp_path / "wt"
    wt.mkdir()
    for name in files:
        (wt / name).write_text("A = 1\nB = 2\n", encoding="utf-8")
    git(wt, "init", "-q", "-b", "main")
    git(wt, "add", ".")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return wt


def _task():
    return {"id": "t123abc", "goal": "fix", "checks": [], "allow": [], "model": "fake", "budget": {}}


def _spec():
    return ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")


# ---------------------------------------------------------------- (a) no round cap


def test_tiny_max_rounds_config_no_longer_stops_the_worker(tmp_path):
    """A project config carrying max_rounds = 1 must not cap the worker: it keeps working past
    the old cap and submits. The AK-WORKER-ROUNDS stop path is gone."""
    wt = _worktree(tmp_path)
    client = _ScriptClient([
        ("read", {"spec": "a.py"}),
        ("edit", {"path": "a.py", "old": "A = 1", "new": "A = 2"}),
        ("read", {"spec": "a.py"}),
        ("finish", {"summary": "done"}),
    ])
    out = Worker(_spec(), wt, tmp_path, _task(), client=client,
                 cfg={"max_rounds": 1, "backoff_s": 0}).run("")
    assert out.status == "submitted", out.reason
    assert out.code != "AK-WORKER-ROUNDS"
    # it really ran more rounds than the former cap of 1
    assert len(client.requests) > 1


def test_worker_has_no_max_rounds_attribute(tmp_path):
    wt = _worktree(tmp_path)
    w = Worker(_spec(), wt, tmp_path, _task(), cfg={"backoff_s": 0})
    assert not hasattr(w, "max_rounds")


def test_claude_code_backend_rejects_max_rounds_kwarg(tmp_path):
    """max_rounds is no longer a live backend constructor parameter."""
    work = tmp_path / "work"
    work.mkdir()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    with pytest.raises(TypeError):
        ClaudeCodeBackend({"workers": {"claude_code": {}}}, {"id": "t1"}, work, task_dir, max_rounds=5)


# ---------------------------------------------------------------- (b) no --max-turns


def _fake_claude(tmp_path: Path) -> Path:
    path = tmp_path / "fake_claude.py"
    path.write_text('''import json, os
from pathlib import Path
args = sys.argv[1:] if False else __import__("sys").argv[1:]
capture = os.environ.get("AK_TEST_CAPTURE")
if capture:
    with open(capture, "a", encoding="utf-8") as f:
        f.write(json.dumps({"args": args, "cwd": os.getcwd()}) + "\\n")
print(json.dumps({"type": "system", "subtype": "init", "session_id": "ses", "cwd": os.getcwd(),
                  "model": "m", "permissionMode": "default", "tools": [], "mcp_servers": []}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "ses",
                  "result": "done", "usage": {"input_tokens": 1, "output_tokens": 1}}))
''', encoding="utf-8")
    return path


def test_claude_code_command_line_has_no_max_turns(tmp_path, monkeypatch):
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AK_TEST_CAPTURE", str(capture))
    work = tmp_path / "work"
    work.mkdir()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    script = _fake_claude(tmp_path)
    backend = ClaudeCodeBackend({"workers": {"claude_code": {"command": [sys.executable, str(script)]}}},
                                {"id": "t123abc", "goal": "fix", "checks": []}, work, task_dir)
    out = backend.run("brief", None)
    assert out.status == "submitted", out.reason
    args = json.loads(capture.read_text(encoding="utf-8").splitlines()[0])["args"]
    assert "--max-turns" not in args


# ---------------------------------------------------------------- (c) inert config key


def test_config_with_max_rounds_validates_like_one_without():
    with_key = {"workers": {"claude_code": {"max_rounds": 5, "model": "x"}}}
    without = {"workers": {"claude_code": {"model": "x"}}}
    assert config_problems(with_key) == []
    assert config_problems(with_key) == config_problems(without)
    # a bogus value is ignored too: the key is inert, not validated
    assert config_problems({"workers": {"qoder": {"max_rounds": "not-a-number"}}}) == []


def test_project_config_containing_max_rounds_still_loads(tmp_path):
    root = tmp_path / "repo"
    (root / ".agentkit").mkdir(parents=True)
    (root / ".agentkit" / "config.toml").write_text(
        "[workers.claude_code]\nmax_rounds = 1\nmodel = \"m\"\n", encoding="utf-8")
    cfg = load_config(root)
    assert cfg.get("_error") is None
    assert cfg["workers"]["claude_code"]["model"] == "m"


# ---------------------------------------------------------------- (d) stall guard alive


def test_no_progress_worker_still_stops_as_stuck(tmp_path):
    """The no-progress stall guard is anti-loop protection, not a round cap: a worker that keeps
    repeating the same read (no new diff, no new information) is still stopped as stuck."""
    wt = _worktree(tmp_path)
    # the first read is new information; every repeat afterwards is unproductive
    client = _ScriptClient([("read", {"spec": "a.py"})] * 40)
    out = Worker(_spec(), wt, tmp_path, _task(), client=client, cfg={"backoff_s": 0}).run("")
    assert out.status == "failed", out.reason
    assert out.stopped == "stuck"
    assert out.code == "AK-WORKER-STUCK"
    # it stopped well before running out of scripted calls, and rounds were still counted
    assert len(client.requests) < 40
    assert out and client.requests


def test_stall_guard_threshold_is_a_fixed_constant(tmp_path):
    """The stuck threshold no longer derives from a round budget: it is a fixed 10-25 constant."""
    wt = _worktree(tmp_path)
    for max_rounds in (1, 20, 100, 100000):
        w = Worker(_spec(), wt, tmp_path, _task(), cfg={"max_rounds": max_rounds, "backoff_s": 0})
        assert 10 <= w.stuck_rounds <= 25, (max_rounds, w.stuck_rounds)
    explicit = Worker(_spec(), wt, tmp_path, _task(), cfg={"stuck_rounds": 7, "backoff_s": 0})
    assert explicit.stuck_rounds == 7
