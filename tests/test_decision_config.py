# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-24 config surface: [decision_model] validation, defaults, and the CLI error path.

Mirrors test_language_config.py: an invalid value must be reported by config_problems and reach
the CLI as AK-CONFIG; a missing table must mean "the feature is absent", never an exception.
"""

from __future__ import annotations

import pytest

from agentkit.config import DECISION_DEFAULTS, decision_settings, config_problems
from conftest import git

ON = {"enabled": True, "endpoint": "http://127.0.0.1:8080/v1", "model": "qwen2.5-1.5b-instruct",
      "timeout_seconds": 2.0, "min_confidence": 0.7}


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


# ---------------------------------------------------------------- defaults


def test_defaults_are_off_and_unconfigured():
    got = decision_settings({})
    assert {k: got[k] for k in DECISION_DEFAULTS} == DECISION_DEFAULTS
    assert got["enabled"] is False and got["configured"] is False
    # an invalid table never crashes a seat or a diagnostic; it falls back to the defaults
    for bad in ({"decision_model": 5}, {"decision_model": "on"}, {"decision_model": None},
                {"decision_model": {"enabled": "yes", "timeout_seconds": -1, "min_confidence": 2}}):
        conf = decision_settings(bad)
        assert conf["enabled"] is False and conf["timeout_seconds"] == 2.0
        assert conf["min_confidence"] == 0.7 and conf["configured"] is False


def test_enabled_needs_a_real_endpoint_to_be_configured():
    assert decision_settings({"decision_model": {"enabled": True}})["configured"] is False
    assert decision_settings({"decision_model": {"enabled": True, "endpoint": "localhost:8080"}})["configured"] is False
    assert decision_settings({"decision_model": {"enabled": True, "endpoint": ""}})["configured"] is False
    assert decision_settings({"decision_model": {"enabled": True, "endpoint": "http://127.0.0.1:1/v1"}})["configured"] is True
    assert decision_settings({"decision_model": {"enabled": True, "endpoint": " https://box/v1 "}})["configured"] is True


def test_valid_table_is_accepted_and_normalized():
    cfg = {"decision_model": dict(ON, timeout_seconds=5, min_confidence=0)}
    assert config_problems(cfg) == []
    conf = decision_settings(cfg)
    assert conf["enabled"] is True and conf["model"] == "qwen2.5-1.5b-instruct"
    assert conf["timeout_seconds"] == 5.0 and conf["min_confidence"] == 0.0 and conf["configured"] is True


# ---------------------------------------------------------------- validation


@pytest.mark.parametrize("key,value,fragment", [
    ("enabled", "true", "a boolean"),
    ("enabled", 1, "a boolean"),
    ("endpoint", 5, "a string"),
    ("endpoint", ["http://x/v1"], "a string"),
    ("model", 1.5, "a string"),
    ("timeout_seconds", 0, "a positive number"),
    ("timeout_seconds", -2, "a positive number"),
    ("timeout_seconds", True, "a positive number"),
    ("timeout_seconds", "2", "a positive number"),
    ("min_confidence", 1.5, "between 0 and 1"),
    ("min_confidence", -0.1, "between 0 and 1"),
    ("min_confidence", True, "between 0 and 1"),
])
def test_bad_values_are_reported_once(key, value, fragment):
    problems = config_problems({"decision_model": {key: value}})
    assert len(problems) == 1, problems
    assert problems[0].startswith(f"[decision_model] {key} must be")
    assert fragment in problems[0]


def test_non_table_is_reported():
    assert config_problems({"decision_model": 5}) == ["[decision_model] must be a table, got 5"]


def test_invalid_decision_value_reaches_the_cli_as_a_config_error(ak, project):
    _config(project, '[decision_model]\ntimeout_seconds = 0\n')
    result = ak("run", "echo hi")
    assert result["ok"] is False
    assert result["error"]["code"] == "AK-CONFIG"
    assert result["error"]["what"].startswith("[decision_model] timeout_seconds")


def test_config_example_documents_the_section_off_by_default():
    from agentkit.config import EXAMPLE

    assert "[decision_model]" in EXAMPLE and "enabled = false" in EXAMPLE
