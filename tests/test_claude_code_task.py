# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""End-to-end Claude Code worker backend through task create/wait/verify/accept."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import git
from test_m2_tasks import CHECK, project, tjson, wait

pytestmark = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")


def _repo(repo, ak, script: str, *, allow_unsandboxed=True, prices=True, cost_known=False,
          sandbox_mode="policy", allowed_tools="Read,Glob,Grep,Edit,Write,Bash"):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    fake = repo / "fake_claude.py"
    fake.write_text(script, encoding="utf-8")
    cfg = repo / ".agentkit" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text(
        "[workers.claude_code]\n"
        f"command = [{json.dumps(sys.executable)}, {json.dumps(str(fake))}]\n"
        "model = \"fake-model\"\n"
        f"allowed_tools = {json.dumps(allowed_tools)}\n"
        f"allow_unsandboxed = {str(allow_unsandboxed).lower()}\n"
        f"price_in = {1 if prices else 0}\n"
        f"price_out = {1 if prices else 0}\n"
        f"cost_known = {str(cost_known).lower()}\n"
        + (f"[sandbox]\nmode = {json.dumps(sandbox_mode)}\n" if sandbox_mode else ""), encoding="utf-8")
    return cfg


SCRIPT = '''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
prompt = args[args.index("-p") + 1] if "-p" in args else ""
print(json.dumps({"type": "test_invocation", "args": args}))
p = Path("calc.py")
p.write_text(p.read_text().replace("a - b", "a + b"))
if "[CLAUDE-NEWFILE]" in prompt:
    Path("proof.txt").write_text("fixed by claude" + chr(10))
print(json.dumps({"type": "system", "subtype": "init", "session_id": "ses_claude",
    "cwd": os.getcwd(), "model": "fake-model", "permissionMode": "default",
    "tools": ["Read", "Edit", "Write", "Grep", "Glob", "Bash"], "mcp_servers": []}))
if "[CLAUDE-FAIL]" in prompt:
    print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
        "session_id": "ses_claude", "result": "quota exhausted"}))
    sys.exit(1)
print(json.dumps({"type": "assistant", "session_id": "ses_claude",
    "message": {"id": "msg_1", "role": "assistant", "content": [
        {"type": "text", "text": "fixed"},
        {"type": "tool_use", "id": "toolu_1", "name": "Edit",
         "input": {"file_path": "calc.py", "old_string": "a - b", "new_string": "a + b"}}]}}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
    "session_id": "ses_claude", "result": "fixed", "total_cost_usd": 0.25,
    "usage": {"input_tokens": 100, "output_tokens": 20,
        "cache_read_input_tokens": 11, "cache_creation_input_tokens": 13}}))
'''


def test_claude_code_task_end_to_end_without_agentkit_model(ak, repo):
    _repo(repo, ak, SCRIPT)
    created = ak("task", "create", "fix add [CLAUDE]", "--check", CHECK, "--backend", "claude_code")
    assert created["ok"] and created["data"]["backend"] == "claude_code", created
    tid = created["data"]["id"]
    status = wait(ak, tid)
    assert status["status"] == "done" and status["verdict"] == "pass", status
    task = tjson(repo, tid)
    assert task["backend"] == "claude_code" and task["model"] == "fake-model"
    # 100 + 11 + 13 input, 20 output
    assert task["tokens"] == 144
    assert task["backend_session"] == "ses_claude"
    assert task["backend_capabilities"]["event_protocol"] == "jsonl"
    assert task["backend_capabilities"]["session_resume"] is True
    assert task["cost_known"] is True
    assert task["usd"] == pytest.approx(0.25)
    receipt = json.loads((repo / ".agentkit" / "tasks" / tid / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["worker"]["backend"] == "claude_code"
    assert ak("task", "report", tid)["data"]["cost"]["usd_known"] is True


def test_claude_code_task_accept_lands_changes(ak, repo):
    _repo(repo, ak, SCRIPT)
    created = ak("task", "create", "fix add [CLAUDE-ACCEPT]", "--check", CHECK, "--backend", "claude_code")
    assert created["ok"], created
    tid = created["data"]["id"]
    status = wait(ak, tid)
    assert status["status"] == "done" and status["verdict"] == "pass", status
    accepted = ak("task", "accept", tid)
    assert accepted["ok"], accepted
    assert accepted["data"]["accepted"] is True and accepted["data"]["verdict"] == "pass", accepted
    task = tjson(repo, tid)
    assert task["accepted"] is True and task.get("landed_commit")


def test_claude_code_task_lands_a_new_untracked_file(ak, repo):
    # edits and untracked additions land on the task branch at accept time
    _repo(repo, ak, SCRIPT)
    created = ak("task", "create", "fix add [CLAUDE-NEWFILE]", "--check", CHECK, "--backend", "claude_code")
    assert created["ok"], created
    tid = created["data"]["id"]
    status = wait(ak, tid)
    assert status["status"] == "done" and status["verdict"] == "pass", status
    accepted = ak("task", "accept", tid)
    assert accepted["ok"] and accepted["data"]["committed"], accepted
    task = tjson(repo, tid)
    landed = subprocess.run(["git", "-C", str(repo), "show", "--name-only", "--format=", task["landed_commit"]],
                            capture_output=True, text=True, encoding="utf-8").stdout.split()
    assert "calc.py" in landed and "proof.txt" in landed, landed
