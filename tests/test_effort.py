# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""--effort thinking effort: CLI/task record, builtin reasoning_effort, claude_code --effort."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentkit import tasks as T
from agentkit.cli import build_parser
from agentkit.core import AKError
from agentkit.mcp_server import _argv, _next_tool, _normalize_tool_arguments
from agentkit.models import ChatClient, ModelSpec

POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")


def test_cli_accepts_only_low_medium_high():
    parser = build_parser()
    for value in ("low", "medium", "high"):
        args = parser.parse_args(["task", "create", "x", "--effort", value])
        assert args.effort == value
    args = parser.parse_args(["task", "resume", "t1", "--effort", "high"])
    assert args.effort == "high"
    args = parser.parse_args(["task", "handoff", "t1", "--backend", "codex", "--effort", "low"])
    assert args.effort == "low"
    with pytest.raises(AKError) as exc:
        parser.parse_args(["task", "create", "x", "--effort", "extreme"])
    assert "invalid choice" in exc.value.what and "--effort" in exc.value.what


def test_invalid_effort_is_usage_error_json(tmp_path):
    p = subprocess.run([sys.executable, "-m", "agentkit", "task", "create", "x", "--check", "true",
                        "--effort", "extreme"], cwd=str(tmp_path), capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    env = json.loads(p.stdout)
    assert env["ok"] is False and env["error"]["code"] == "AK-USAGE"
    assert "--effort" in env["error"]["what"]


def test_content_hash_distinguishes_effort_and_keeps_unset_hash():
    base = ("goal", ["true"], [], "m", "low", {"tokens": 0, "usd": 0, "minutes": 30}, "abc")
    assert T.content_hash(*base) == T.content_hash(*base, effort="")
    assert T.content_hash(*base, effort="low") != T.content_hash(*base, effort="high")
    assert T.content_hash(*base, effort="high") != T.content_hash(*base)


def test_chat_client_sends_reasoning_effort_only_when_set(fake):
    spec = ModelSpec(name="fake", base_url=fake.url, model_id="fake-model")
    client = ChatClient(spec, retries=0, backoff=0.0)
    client.chat([{"role": "user", "content": "hi"}])
    assert "reasoning_effort" not in fake.requests[-1]["body"]
    client.chat([{"role": "user", "content": "hi"}], reasoning_effort="high")
    assert fake.requests[-1]["body"]["reasoning_effort"] == "high"
    client.chat([{"role": "user", "content": "hi"}], reasoning_effort="low")
    assert fake.requests[-1]["body"]["reasoning_effort"] == "low"


def test_mcp_carries_effort_for_create_resume_handoff():
    argv = _argv("agentkit_task_create", {"goal": "x", "checks": ["true"], "effort": "high"})
    assert argv[-2:] == ["--effort", "high"]
    args, issues = _normalize_tool_arguments("agentkit_task_resume", {"id": "t123abc", "effort": "low"})
    assert not issues and _argv("agentkit_task_resume", args) == ["task", "resume", "t123abc", "--effort", "low"]
    args, issues = _normalize_tool_arguments("agentkit_task_handoff", {"id": "t123abc", "effort": "medium"})
    assert not issues and _argv("agentkit_task_handoff", args) == ["task", "handoff", "t123abc", "--effort", "medium"]
    nxt = _next_tool("agentkit task resume t123abc --effort high")
    assert nxt == {"name": "agentkit_task_resume", "arguments": {"id": "t123abc", "effort": "high"}}


@POSIX_ONLY
@pytest.mark.requires_bwrap
def test_builtin_worker_effort_reaches_request_and_status_report(ak, repo, fake):
    from test_m2_tasks import CHECK, FIX, create, project, tjson, wait

    project(repo, ak, fake)
    fake.add("[EFFHIGH]", FIX)
    tid = create(ak, "fix add [EFFHIGH]", "--effort", "high")
    assert tjson(repo, tid)["effort"] == "high"
    st = ak("task", "status", tid)["data"]
    assert st["effort"] == "high"
    s = wait(ak, tid)
    assert s["status"] == "done" and s["verdict"] == "pass" and s["effort"] == "high", s
    rep = ak("task", "report", tid)["data"]
    assert rep["effort"] == "high"
    first = fake.requests_for("[EFFHIGH]")[0]["body"]
    assert first["reasoning_effort"] == "high"

    fake.add("[EFFNONE]", FIX)
    tid2 = create(ak, "fix add [EFFNONE]")
    assert "effort" not in tjson(repo, tid2)
    s2 = wait(ak, tid2)
    assert s2["status"] == "done" and s2["verdict"] == "pass"
    assert "effort" not in s2 and "effort" not in ak("task", "status", tid2)["data"]
    assert "reasoning_effort" not in fake.requests_for("[EFFNONE]")[0]["body"]
    assert "effort" not in ak("task", "report", tid2)["data"]


@POSIX_ONLY
@pytest.mark.requires_bwrap
def test_resume_overrides_effort(ak, repo, fake):
    from test_m2_tasks import FIX, create, project, tjson, wait

    project(repo, ak, fake)
    fake.add("[EFFRES]", [dict(FIX[0], before=[{"http": 429, "retry_after": 100}])] + FIX[1:])
    tid = create(ak, "fix add [EFFRES]", "--effort", "low")
    s = wait(ak, tid)
    assert s["status"] == "paused", s
    assert fake.requests_for("[EFFRES]")[0]["body"]["reasoning_effort"] == "low"
    assert tjson(repo, tid)["effort"] == "low"

    n_before = len(fake.requests)
    r = ak("task", "resume", tid, "--effort", "high")
    assert r["ok"] and r["data"].get("effort") == "high", r
    s = wait(ak, tid)
    assert s["status"] == "done" and s["verdict"] == "pass" and s["effort"] == "high", s
    assert tjson(repo, tid)["effort"] == "high"
    resumed_reqs = fake.requests[n_before:]
    assert resumed_reqs and all(q["body"].get("reasoning_effort") == "high" for q in resumed_reqs)
    assert ak("task", "report", tid)["data"]["effort"] == "high"


def _claude_script(tmp_path: Path, capture: Path) -> Path:
    path = tmp_path / "fake_claude_effort.py"
    path.write_text(f'''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open({str(capture)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"args": args}}) + "\\n")
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "ses_eff",
    "cwd": os.getcwd(), "model": "fake-model", "permissionMode": "default",
    "tools": ["Read", "Edit", "Bash"], "mcp_servers": []}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
    "session_id": "ses_eff", "result": "ok",
    "usage": {{"input_tokens": 10, "output_tokens": 5}}, "total_cost_usd": 0.01}}))
''', encoding="utf-8")
    return path


@pytest.mark.requires_bwrap
def test_claude_code_backend_passes_effort_flag_only_when_set(tmp_path, monkeypatch):
    from agentkit.backends import ClaudeCodeBackend

    capture = tmp_path / "capture.jsonl"
    script = _claude_script(tmp_path, capture)
    monkeypatch.setenv("AK_TEST_CAPTURE", str(capture))

    def run(effort):
        work = tmp_path / f"work-{effort or 'unset'}"
        task_dir = tmp_path / f"task-{effort or 'unset'}"
        work.mkdir(); task_dir.mkdir()
        (work / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        cfg = {"workers": {"claude_code": {"command": [sys.executable, str(script)],
                                           "model": "fake-model", "cost_known": True}}}
        task = {"id": "t123abc", "goal": "fix add", "checks": ["pytest -q"], "allow": [],
                "model": "fake-model", "budget": {"tokens": 0, "usd": 0, "minutes": 5},
                "prior": {}, "backend_session": "", "resumes": False}
        if effort:
            task["effort"] = effort
        backend = ClaudeCodeBackend(cfg, task, work, task_dir)
        out = backend.run("memory", None)
        assert out.status == "submitted", out
        return json.loads(capture.read_text(encoding="utf-8").splitlines()[-1])["args"]

    args = run("high")
    assert "--effort" in args and args[args.index("--effort") + 1] == "high"
    args = run("low")
    assert args[args.index("--effort") + 1] == "low"
    args = run(None)
    assert "--effort" not in args
