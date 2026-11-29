# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
import json
import os

import pytest

from agentkit import tasks
from agentkit.config import config_error, load_config
from agentkit.core import AKError
from agentkit.mcp_server import _state, handle


def _malformed(repo):
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text("[run\nallow = []\n", encoding="utf-8")


def _mcp(repo, method, params):
    meta = {"io.modelcontextprotocol/protocolVersion": "2025-11-25"}
    return handle(repo, {"jsonrpc": "2.0", "id": 1, "method": method,
                         "params": {"_meta": meta, **params}}, _state())


@pytest.mark.parametrize("argv", [
    ("run", "touch ran"),
    ("edit", "a.txt", "--old", "safe", "--new", "unsafe"),
    ("create", "made.txt", "content"),
    ("delete", "a.txt"),
    ("rename", "a.txt", "renamed.txt"),
    ("verify", "--check", "touch verified"),
    ("doctor", "--online"),
    ("task", "create", "goal", "--check", "true"),
    ("checkpoint", "create", "a.txt"),
    ("memory", "add", "title", "body"),
    ("model", "add", "x"),
])
def test_malformed_project_config_blocks_mutating_and_executing_commands(ak, repo, argv):
    _malformed(repo)
    (repo / "a.txt").write_text("safe\n", encoding="utf-8")

    result = ak(*argv)

    assert result["_code"] == 1 and result["ok"] is False
    assert result["error"]["code"] == "AK-CONFIG"
    assert result["error"]["next"] == "agentkit doctor"
    assert (repo / "a.txt").read_text(encoding="utf-8") == "safe\n"
    for name in ("ran", "verified", "made.txt", "renamed.txt"):
        assert not (repo / name).exists()


def test_read_and_doctor_remain_available_with_malformed_project_config(ak, repo):
    _malformed(repo)
    (repo / "a.txt").write_text("safe\n", encoding="utf-8")

    read = ak("read", "a.txt")
    doctor = ak("doctor")

    assert read["ok"] and "safe" in read["data"]["content"]
    assert doctor["ok"]
    check = next(item for item in doctor["data"]["checks"] if item["name"] == "config_parse")
    assert check["ok"] is False


@pytest.mark.parametrize("snapshot", ["{", "", "[]", "null", '"text"'])
def test_invalid_user_config_snapshot_is_an_error(repo, monkeypatch, snapshot):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", snapshot)

    error = config_error(load_config(repo))

    assert error and "AGENTKIT_USER_CONFIG_SNAPSHOT" in error


def test_invalid_user_config_snapshot_fails_closed_in_cli(ak, repo):
    result = ak("run", "touch ran", env={"AGENTKIT_USER_CONFIG_SNAPSHOT": "{"})

    assert result["ok"] is False and result["error"]["code"] == "AK-CONFIG"
    assert result["error"]["next"] == "agentkit doctor"
    assert not (repo / "ran").exists()
    assert ak("read", "missing.py")["error"]["code"] == "AK-PATH"


def test_malformed_user_toml_is_not_hidden_by_valid_project_config(repo, monkeypatch):
    (repo / ".agentkit").mkdir()
    (repo / ".agentkit" / "config.toml").write_text("[run]\nallow = []\n", encoding="utf-8")
    xdg = repo / "xdg"
    user_config = xdg / "agentkit" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text("[models.x\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.delenv("AGENTKIT_USER_CONFIG_SNAPSHOT", raising=False)

    error = config_error(load_config(repo))

    assert error and str(user_config) in error


def test_valid_config_still_controls_run_policy(ak, repo):
    (repo / ".agentkit").mkdir()
    (repo / ".agentkit" / "config.toml").write_text(
        '[run]\ndeny = ["git push"]\n[sandbox]\nnetwork = false\n', encoding="utf-8")

    assert config_error(load_config(repo)) is None
    assert ak("run", "printf ok")["ok"] is True
    denied = ak("run", "git push origin main")
    assert denied["error"]["code"] == "AK-RUN-DENIED"


@pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")
def test_direct_dispatch_run_and_verify_paths_fail_closed(repo, monkeypatch):
    tasks.save(repo, {"id": "t123abc", "status": "queued", "created": 1, "rounds": 0, "tokens": 0})
    tasks.save(repo, {"id": "t456def", "status": "interrupted", "created": 1, "rounds": 0, "tokens": 0,
                      "checks": ["touch verified"]})
    _malformed(repo)

    def forbidden(*args, **kwargs):
        raise AssertionError("execution path reached with malformed config")

    monkeypatch.setattr(tasks.subprocess, "Popen", forbidden)
    monkeypatch.setattr("agentkit.models.pick", forbidden)
    monkeypatch.setattr("agentkit.verify.run_checks", forbidden)

    with pytest.raises(AKError) as scheduled:
        tasks.schedule(repo)
    assert scheduled.value.code == "AK-CONFIG"
    assert tasks.load(repo, "t123abc")["status"] == "queued"
    assert not (repo / ".agentkit" / "tasks" / "t123abc" / "worker.log").exists()

    tasks.run_task(repo, "t123abc")
    failed = tasks.load(repo, "t123abc")
    assert failed["status"] == "failed" and failed["error_code"] == "AK-CONFIG"

    with pytest.raises(AKError) as verified:
        tasks.verify_task(repo, "t456def")
    assert verified.value.code == "AK-CONFIG"
    assert not (repo / "verified").exists()


def test_task_diagnostics_do_not_dispatch_verify_or_learn_with_bad_config(ak, repo):
    tasks.save(repo, {"id": "t123abc", "status": "queued", "created": 1, "rounds": 0, "tokens": 0})
    tasks.save(repo, {"id": "t456def", "status": "interrupted", "created": 1, "rounds": 0, "tokens": 0,
                      "checks": ["touch verified"]})
    tasks.save(repo, {"id": "t789abc", "status": "done", "created": 1, "rounds": 0, "tokens": 0,
                      "model": "fake", "type": "other", "verdict": "pass"})
    report = {"task": "t789abc", "status": "done", "verdict": "pass", "changed": [], "suspicious": [],
              "cost": {"s": 0, "tokens": 0, "usd": 0}, "baseline": {"required": False, "result": "skipped"},
              "checks": []}
    (repo / ".agentkit" / "tasks" / "t789abc" / "report.json").write_text(json.dumps(report), encoding="utf-8")
    _malformed(repo)

    status = ak("task", "status", "t123abc")
    waiting = ak("task", "wait", "t123abc", "--timeout", "0")
    missing = ak("task", "report", "t456def")
    stored = ak("task", "report", "t789abc")

    assert status["ok"] and status["data"]["status"] == "queued"
    assert waiting["ok"] and waiting["data"]["done"] is False
    assert missing["ok"] and "agentkit doctor" in missing["data"]["hint"]
    assert stored["ok"] and stored["data"]["verdict"] == "pass"
    assert tasks.load(repo, "t123abc")["status"] == "queued"
    assert not (repo / ".agentkit" / "tasks" / "t123abc" / "worker.log").exists()
    assert not (repo / "verified").exists()
    assert not tasks.load(repo, "t789abc").get("learned")
    assert not (repo / ".agentkit" / "memory").exists()


@pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")
def test_startup_recovery_preserves_config_error_code(repo, ak):
    tasks.save(repo, {"id": "t123abc", "status": "starting", "pid": 99999999, "sandbox": "none",
                      "created": 1, "updated": 1, "rounds": 0, "tokens": 0})
    _malformed(repo)

    startup = ak("_task-run", "t123abc")
    assert startup["error"]["code"] == "AK-CONFIG"
    (repo / ".agentkit" / "tasks" / "t123abc" / "worker.log").write_text(startup["_raw"] + "\n", encoding="utf-8")
    (repo / ".agentkit" / "config.toml").write_text("[run]\nallow = []\n", encoding="utf-8")

    status = ak("task", "status", "t123abc")

    assert status["ok"] and status["data"]["status"] == "failed"
    assert status["data"]["code"] == "AK-CONFIG"


def test_mcp_tool_calls_fail_closed_but_reads_continue(repo):
    _malformed(repo)
    (repo / "a.txt").write_text("safe\n", encoding="utf-8")

    read = _mcp(repo, "tools/call", {"name": "agentkit_read", "arguments": {"spec": "a.txt"}})
    run = _mcp(repo, "tools/call", {"name": "agentkit_run", "arguments": {"command": "touch mcp-ran"}})
    verify = _mcp(repo, "tools/call", {"name": "agentkit_verify", "arguments": {"checks": ["touch mcp-verified"]}})
    doctor = _mcp(repo, "tools/call", {"name": "agentkit_doctor", "arguments": {}})

    assert read["result"]["isError"] is False
    for response in (run, verify):
        assert response["result"]["isError"] is True
        error = response["result"]["structuredContent"]["error"]
        assert error["code"] == "AK-CONFIG" and error["next"] == "agentkit doctor"
    assert doctor["result"]["isError"] is False
    assert not (repo / "mcp-ran").exists() and not (repo / "mcp-verified").exists()
