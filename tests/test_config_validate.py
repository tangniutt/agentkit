# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Regression coverage for user-editable configuration validation."""

from __future__ import annotations

import json

import pytest

from agentkit import sandbox
from agentkit.config import config_problems
from agentkit.core import DEFAULT_BUDGET, make_ctx
from conftest import git


def _config(repo, text: str) -> None:
    path = repo / ".agentkit" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def project(ak, repo, monkeypatch):
    git(repo, "init", "-q")
    config_home = repo.parent / "xdg-config"
    ak.env["XDG_CONFIG_HOME"] = str(config_home)
    ak.env.pop("AGENTKIT_USER_CONFIG_SNAPSHOT", None)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.delenv("AGENTKIT_USER_CONFIG_SNAPSHOT", raising=False)
    return repo


def test_config_problems_accepts_documented_values_and_unknown_keys():
    cfg = {
        "output": {"budget": 2000, "future_option": "ignored"},
        "run": {"timeout": 1.5, "allow": [r"^echo"], "deny": []},
        "logs": {"retain_days": 0},
        "tasks": {"concurrency": 1, "max_handoffs": 0, "min_free_mb": 0},
        "sandbox": {"mode": "REQUIRED", "network": ["api.example.com", "127.0.0.1"]},
        "compress": {"enabled": False, "run_filters": True, "dedup": True, "aging": True,
                     "style": "terse", "age_min_chars": 0, "style_min_files": 0,
                     "style_after_chars": 0},
        "future": {"anything": 5},
    }
    assert config_problems(cfg) == []


@pytest.mark.parametrize("value", [True, False, "true", "false", "TRUE", ["example.com"]])
def test_config_problems_accepts_sandbox_network_forms(value):
    assert config_problems({"sandbox": {"network": value}}) == []


@pytest.mark.parametrize("table,key,value", [
    ("output", "budget", 0),
    ("output", "budget", 1.5),
    ("output", "budget", True),
    ("output", "budget", "2000"),
    ("run", "timeout", 0),
    ("run", "timeout", -5),
    ("run", "timeout", True),
    ("run", "timeout", "abc"),
    ("run", "allow", "echo*"),
    ("run", "allow", ["["]),
    ("run", "allow", ["echo", 3]),
    ("run", "deny", "echo*"),
    ("logs", "retain_days", -1),
    ("logs", "retain_days", True),
    ("logs", "retain_days", "7"),
    ("tasks", "concurrency", 0),
    ("tasks", "concurrency", 1.5),
    ("tasks", "concurrency", True),
    ("tasks", "max_handoffs", -1),
    ("tasks", "max_handoffs", 1.5),
    ("tasks", "min_free_mb", -1),
    ("tasks", "min_free_mb", 1.5),
    ("sandbox", "mode", "strict"),
    ("sandbox", "mode", 5),
    ("sandbox", "network", "yes"),
    ("sandbox", "network", 1),
    ("sandbox", "network", ["example.com", 1]),
    ("compress", "enabled", "no"),
    ("compress", "run_filters", 1),
    ("compress", "dedup", "true"),
    ("compress", "aging", 0),
    ("compress", "style", "verbose"),
    ("compress", "age_min_chars", -1),
    ("compress", "style_min_files", 1.5),
    ("compress", "style_after_chars", True),
])
def test_config_problems_rejects_bad_core_values(table, key, value):
    problems = config_problems({table: {key: value}})
    assert len(problems) == 1
    assert f"[{table}] {key}" in problems[0]


@pytest.mark.parametrize("table", ["output", "run", "logs", "tasks", "sandbox", "compress"])
def test_config_problems_rejects_wrong_typed_tables(table):
    assert config_problems({table: 5}) == [f"[{table}] must be a table, got 5"]


def test_config_problems_timeout_message_and_bad_regex_pattern():
    assert config_problems({"run": {"timeout": "abc"}}) == [
        "[run] timeout must be a positive number, got 'abc'"
    ]
    problems = config_problems({"run": {"deny": [r"^echo$", "["]}})
    assert len(problems) == 1
    assert "[run] deny[1]" in problems[0]
    assert "valid regex" in problems[0] and "'['" in problems[0]


@pytest.mark.parametrize("text,key", [
    ('[run]\ntimeout = "abc"\n', "[run] timeout"),
    ('[run]\ndeny = "echo*"\n', "[run] deny"),
    ('[run]\ntimeout = -5\n', "[run] timeout"),
    ('[compress]\nenabled = "no"\n', "[compress] enabled"),
    ('[output]\nbudget = "abc"\n', "[output] budget"),
])
def test_run_rejects_invalid_config_with_actionable_error(ak, project, text, key):
    _config(project, text)
    result = ak("run", "echo hi")
    assert result["_code"] == 1 and result["ok"] is False
    assert result["data"] is None
    assert result["error"]["code"] == "AK-CONFIG"
    assert result["error"]["what"].startswith(key)
    assert key in result["error"]["why"]
    assert result["error"]["next"] == "agentkit doctor"
    assert result["next"] == "agentkit doctor"
    assert not list((project / ".agentkit" / "logs").glob("crash-*.log"))


def test_config_error_reports_first_problem_and_all_problems(ak, project):
    _config(project, '[run]\ntimeout = "abc"\ndeny = "echo*"\n[compress]\nenabled = "no"\n')
    result = ak("run", "echo hi")
    error = result["error"]
    assert error["what"] == "[run] timeout must be a positive number, got 'abc'"
    for key in ("[run] timeout", "[run] deny", "[compress] enabled"):
        assert key in error["why"]


def test_doctor_reports_unknown_sandbox_mode_without_crashing(ak, project):
    _config(project, '[sandbox]\nmode = "strict"\n')
    result = ak("doctor", budget=4000)
    assert result["ok"] is True and result["_code"] == 0
    checks = {check["name"]: check for check in result["data"]["checks"]}
    assert checks["config_values"]["ok"] is False
    assert "[sandbox] mode" in checks["config_values"]["value"]
    assert checks["config_values"]["fix"] == "edit .agentkit/config.toml"
    assert checks["sandbox"]["value"].startswith("mode=auto")
    assert result["data"]["direct_ready"] is False
    assert result["data"]["healthy"] is False


def test_unknown_sandbox_mode_is_rejected_before_run(ak, project):
    _config(project, '[sandbox]\nmode = "strict"\n')
    result = ak("run", "echo hi")
    assert result["ok"] is False
    assert result["error"]["code"] == "AK-CONFIG"
    assert "[sandbox] mode" in result["error"]["what"]


def test_doctor_lists_each_invalid_value(ak, project):
    _config(project, '[run]\ntimeout = "abc"\ndeny = ["["]\n[compress]\nenabled = "no"\n')
    result = ak("doctor", budget=6000)
    assert result["ok"] is True
    checks = {check["name"]: check for check in result["data"]["checks"]}
    values = checks["config_values"]["value"]
    assert checks["config_values"]["ok"] is False
    for key in ("[run] timeout", "[run] deny[0]", "[compress] enabled"):
        assert key in values


@pytest.mark.parametrize("text,key", [
    ("output = 5\n", "[output]"),
    ("run = 5\n", "[run]"),
    ("logs = 5\n", "[logs]"),
    ("tasks = 5\n", "[tasks]"),
    ("sandbox = 5\n", "[sandbox]"),
    ("compress = 5\n", "[compress]"),
])
def test_doctor_handles_wrong_typed_tables(ak, project, text, key):
    _config(project, text)
    result = ak("doctor", budget=4000)
    assert result["ok"] is True and result["_code"] == 0
    checks = {check["name"]: check for check in result["data"]["checks"]}
    assert checks["config_values"]["ok"] is False
    assert key in checks["config_values"]["value"]
    assert result["data"]["direct_ready"] is False


@pytest.mark.parametrize("literal", ['"abc"', "0", "-1", "true", "1.5", '"2000"'])
def test_make_ctx_falls_back_for_invalid_output_budget(project, literal):
    _config(project, f"[output]\nbudget = {literal}\n")
    ctx = make_ctx(None, None, False, [], cwd=project)
    assert ctx.budget == DEFAULT_BUDGET


def test_make_ctx_keeps_valid_output_budget(project):
    _config(project, "[output]\nbudget = 75\n")
    assert make_ctx(None, None, False, [], cwd=project).budget == 75


def test_valid_run_config_still_executes(ak, project):
    _config(project, '[run]\ntimeout = 30\ndeny = ["rm -rf /"]\n')
    result = ak("run", "echo hi")
    assert result["ok"] is True
    assert result["data"]["stdout_tail"].strip() == "hi"
    assert result["data"]["timed_out"] is False


def test_informational_commands_remain_available_with_invalid_config(ak, project):
    _config(project, '[run]\ntimeout = "abc"\n')
    assert ak("manual")["ok"] is True
    assert ak("--help")["ok"] is True
    assert ak("--version")["ok"] is True
    blocked = ak("run", "echo hi")
    run_id = blocked["error"]["run"]
    assert ak("logs", run_id)["ok"] is True
    assert ak("debug-bundle", run_id)["ok"] is True
    assert ak("feedback", "--bug", run_id)["ok"] is True


def test_mcp_tool_call_uses_the_config_gate(project):
    from agentkit.mcp_server import _call_tool

    _config(project, '[run]\ntimeout = "abc"\n')
    result = _call_tool(project, "agentkit_run", {"command": "echo hi"})
    env = json.loads(result["content"][0]["text"])
    assert env["ok"] is False
    assert env["error"]["code"] == "AK-CONFIG"
    assert env["error"]["next"] == "agentkit doctor"


def test_sandbox_mode_remains_tolerant_for_diagnostic_callers():
    assert sandbox.mode({"sandbox": {"mode": "strict"}}) == "auto"
    assert sandbox.mode({"sandbox": 5}) == "auto"
    assert sandbox.network_enabled({"sandbox": 5}) is True
