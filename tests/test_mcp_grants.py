# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""MCP grants for workers: dispatch-time grants, backend policy, mid-task applications."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit import tasks
from agentkit.backends import (
    ClaudeCodeBackend,
    QoderBackend,
    mcp_denied_servers,
    worker_mcp_config,
)
from agentkit.config import config_problems, mcp_server_spec
from agentkit.core import AKError, Ctx
from agentkit.worker import Outcome

REGISTRY = (
    "[mcp_servers.blender]\n"
    'command = "blender-mcp"\n'
    'args = ["--stdio"]\n'
    'env = ["BLENDER_TOKEN"]\n'
    "[mcp_servers.other]\n"
    'command = ["other-mcp", "--serve"]\n'
    '\n[models.fake]\n'
    'base_url = "http://127.0.0.1:1/v1"\n'
    'model = "fake"\n'
    'key_env = "AK_MCP_FAKE_KEY"\n'
)


def _write_config(repo, text: str = REGISTRY) -> None:
    path = repo / ".agentkit" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _cfg(**extra) -> dict:
    from agentkit.config import _read  # noqa: PLC0415 - TOML parse of the same shape

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "config.toml"
        p.write_text(REGISTRY, encoding="utf-8")
        cfg = _read(p)
    cfg.update(extra)
    return cfg


# ---------------------------------------------------------------- registry


def test_registry_accepts_env_names_and_rejects_values():
    assert config_problems(_cfg()) == []
    spec = mcp_server_spec(_cfg(), "blender")
    assert spec == {"command": ["blender-mcp"], "args": ["--stdio"], "env": ["BLENDER_TOKEN"]}
    assert mcp_server_spec(_cfg(), "missing") is None


@pytest.mark.parametrize("text,needle", [
    ('[mcp_servers.b]\nargs = []\n', "command"),
    ('[mcp_servers.b]\ncommand = []\n', "command"),
    ('[mcp_servers.b]\ncommand = "x"\nargs = "y"\n', "args"),
    ('[mcp_servers.b]\ncommand = "x"\nenv = { TOKEN = "secret" }\n', "NAMES only"),
    ('[mcp_servers.b]\ncommand = "x"\nenv = ["1BAD"]\n', "env"),
])
def test_registry_reports_malformed_entries(text, needle):
    from agentkit.config import _read

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "config.toml"
        p.write_text(text, encoding="utf-8")
        problems = config_problems(_read(p))
    assert len(problems) == 1 and needle in problems[0], problems


def test_malformed_registry_blocks_task_create(ak, repo):
    _write_config(repo, '[mcp_servers.b]\nargs = []\n')
    result = ak("task", "create", "x", "--check", "true", "--mcp", "b")
    assert result["ok"] is False and result["error"]["code"] == "AK-CONFIG"
    assert "command" in result["error"]["what"]


# ---------------------------------------------------------------- dispatch-time grants


def test_dispatch_grant_is_recorded_and_config_contains_only_that_server():
    cfg = _cfg()
    grants = tasks.dispatch_mcp_grants(cfg, ["blender"])
    assert grants and grants[0]["server"] == "blender" and grants[0]["granted_by"] == "dispatch"
    assert grants[0]["tools"] == ["*"]

    conf = worker_mcp_config(cfg, {"mcp_grants": grants})
    assert list(conf) == ["blender"]
    assert conf["blender"]["command"] == "blender-mcp"
    assert conf["blender"]["args"] == ["--stdio"]
    # credentials never enter the generated worker config (env NAME only, value from the process)
    assert "env" not in conf["blender"]


def test_ungranted_task_generates_byte_identical_empty_config():
    cfg = _cfg()
    assert worker_mcp_config(cfg, {}) == {}
    assert worker_mcp_config(cfg, {"mcp_grants": []}) == {}


def test_unknown_server_is_refused_at_dispatch():
    with pytest.raises(AKError) as err:
        tasks.dispatch_mcp_grants(_cfg(), ["nope"])
    assert err.value.code == "AK-MCP-UNKNOWN"


# ---------------------------------------------------------------- backend policy


def _qoder(tmp_path, task):
    (tmp_path / "task").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)
    cfg = _cfg(workers={"qoder": {"command": [sys.executable, "-c", "pass"]}})
    return QoderBackend(cfg, task, tmp_path / "work", tmp_path / "task")


def _init_event(mcp_servers) -> dict:
    return {"type": "system", "subtype": "init", "session_id": "s1", "cwd": str((_CWD := __import__("pathlib").Path.cwd())),
            "permissionMode": "dont_ask", "tools": ["Read", "Edit", "Write", "Grep", "Glob"],
            "mcp_servers": mcp_servers}


def test_ungranted_enabled_mcp_still_fails_policy(tmp_path):
    backend = _qoder(tmp_path, {"id": "t1"})
    event = _init_event([{"name": "blender", "status": "connected"}])
    event["cwd"] = str(backend.worktree)
    outcome = backend._consume(event)
    assert outcome is not None and outcome.status == "failed" and outcome.code == "AK-CONFIG"


def test_granted_enabled_mcp_passes_policy(tmp_path):
    task = {"id": "t1", "mcp_grants": [{"server": "blender", "tools": ["*"], "granted_by": "dispatch"}]}
    backend = _qoder(tmp_path, task)
    event = _init_event([{"name": "blender", "status": "connected"}])
    event["cwd"] = str(backend.worktree)
    assert backend._consume(event) is None and backend.initialized is True
    assert mcp_denied_servers(task, ["blender"]) == []


def test_partially_granted_mcp_still_fails(tmp_path):
    task = {"id": "t1", "mcp_grants": [{"server": "blender", "tools": ["*"]}]}
    backend = _qoder(tmp_path, task)
    event = _init_event([{"name": "blender"}, {"name": "other"}])
    event["cwd"] = str(backend.worktree)
    outcome = backend._consume(event)
    assert outcome is not None and outcome.code == "AK-CONFIG"
    assert mcp_denied_servers(task, ["blender", "other"]) == ["other"]


def test_claude_code_backend_passes_granted_mcp_config(tmp_path):
    (tmp_path / "task").mkdir()
    (tmp_path / "work").mkdir()
    cfg = _cfg(workers={"claude_code": {"command": [sys.executable, "-c", "pass"]}})
    task = {"id": "t1", "goal": "g", "budget": {}, "mcp_grants": [{"server": "blender", "tools": ["*"]}]}
    backend = ClaudeCodeBackend(cfg, task, tmp_path / "work", tmp_path / "task")
    assert backend.mcp_servers == {"blender": {"command": "blender-mcp", "args": ["--stdio"]}}
    event = {"type": "system", "subtype": "init", "mcp_servers": [{"name": "blender"}]}
    assert backend._consume(event) is None
    assert backend._consume({"type": "system", "subtype": "init", "mcp_servers": [{"name": "other"}]}) is not None


class _McpRequestClient:
    def chat(self, messages, tools=None, timeout=None, max_tokens=None):
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "mcp1", "type": "function", "function": {"name": "mcp_request", "arguments": json.dumps(
                {"server": "blender", "tools": ["render"], "reason": "needs rendering"})}}
        ]}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def test_worker_mcp_request_waits_for_supervisor(tmp_path):
    from agentkit.models import ModelSpec
    from agentkit.worker import Worker

    wt = tmp_path / "wt"
    wt.mkdir()
    spec = ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")
    task = {"id": "t123abc", "goal": "g", "checks": ["true"], "allow": [], "model": "fake", "budget": {}}
    out = Worker(spec, wt, tmp_path, task, client=_McpRequestClient(), cfg={"backoff_s": 0}).run("")
    assert out.status == "paused" and out.code == "AK-TASK-WAITING"
    assert out.question["kind"] == "mcp_request"
    assert out.question["server"] == "blender" and out.question["tools"] == ["render"]


# ---------------------------------------------------------------- mid-task application


def _waiting_task(repo, grants=None):
    t = {"id": "t123abc", "status": "paused", "goal": "g", "checks": [], "allow": [], "model": "fake",
         "budget": {"tokens": 0, "usd": 0, "minutes": 5}, "worktree": ".agentkit/worktrees/t123abc",
         "base": "abc", "created": 1, "rounds": 0, "tokens": 0, "resumes": 0,
         "question": {"question": "MCP grant request", "kind": "mcp_request", "server": "blender",
                      "tools": ["render"], "reason": "needs rendering"},
         "waiting": True}
    if grants:
        t["mcp_grants"] = grants
    tasks.save(repo, t)
    (repo / ".agentkit" / "worktrees" / "t123abc").mkdir(parents=True, exist_ok=True)
    return t


def test_approval_appends_grant_and_denial_leaves_record_unchanged(ak, repo, monkeypatch):
    from agentkit import sandbox
    from agentkit.config import load_config

    _write_config(repo)
    monkeypatch.setattr(tasks, "schedule", lambda root: None)
    monkeypatch.setattr(sandbox, "available", lambda: True)
    monkeypatch.setenv("AK_MCP_FAKE_KEY", "fake-key")
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))

    _waiting_task(repo)
    tasks.answer(ctx, "t123abc", "deny")
    denied = tasks.load(repo, "t123abc")
    assert not denied.get("mcp_grants")
    assert denied["mcp_applications"][-1]["outcome"] == "denied"

    _waiting_task(repo)
    tasks.answer(ctx, "t123abc", "approve")
    approved = tasks.load(repo, "t123abc")
    assert [g["server"] for g in approved["mcp_grants"]] == ["blender"]
    assert approved["mcp_grants"][0]["granted_by"] == "approval"
    assert approved["mcp_grants"][0]["tools"] == ["render"]
    assert approved["mcp_applications"][-1]["outcome"] == "approved"
    # the grant survives on the task record and feeds the resumed worker's config
    conf = worker_mcp_config(load_config(repo), approved)
    assert list(conf) == ["blender"]


def test_approval_of_unregistered_server_adds_no_grant(ak, repo, monkeypatch):
    from agentkit import sandbox
    from agentkit.config import load_config

    _write_config(repo)
    monkeypatch.setattr(tasks, "schedule", lambda root: None)
    monkeypatch.setattr(sandbox, "available", lambda: True)
    monkeypatch.setenv("AK_MCP_FAKE_KEY", "fake-key")
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))

    t = _waiting_task(repo)
    t["question"]["server"] = "ghost"
    tasks.save(repo, t)
    tasks.answer(ctx, "t123abc", "approve")
    after = tasks.load(repo, "t123abc")
    assert not after.get("mcp_grants")
    assert after["mcp_applications"][-1]["outcome"] == "denied"
    assert "not in the project registry" in after["mcp_applications"][-1]["why"]
