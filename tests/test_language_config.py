# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-23: [language] config validation and defaults (chat / brief / records)."""

from __future__ import annotations

import json

import pytest

from agentkit.config import config_problems, language_directive, language_settings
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


def test_language_defaults_follow_the_contract():
    assert language_settings({}) == {"chat": "auto", "brief": "en", "records": "en"}
    # an invalid table never crashes a diagnostic; it just falls back to the defaults
    assert language_settings({"language": 5}) == {"chat": "auto", "brief": "en", "records": "en"}


@pytest.mark.parametrize("value", ["auto", "en", "zh", "pt-BR", "zh-Hant"])
def test_language_accepts_auto_and_tags(value):
    assert config_problems({"language": {"chat": value}}) == []
    assert config_problems({"language": {"brief": value}}) == []
    assert config_problems({"language": {"records": value}}) == []


@pytest.mark.parametrize("value", ["English", "en_US", "", " en", "en ", 5, True, None, ["en"]])
def test_language_rejects_bad_values(value):
    problems = config_problems({"language": {"records": value}})
    assert len(problems) == 1
    assert problems[0].startswith("[language] records must be")


def test_language_rejects_a_non_table():
    assert config_problems({"language": 5}) == ["[language] must be a table, got 5"]


def test_invalid_language_value_reaches_run_with_the_config_error(ak, project):
    _config(project, '[language]\nchat = "English"\n')
    result = ak("run", "echo hi")
    assert result["ok"] is False
    assert result["error"]["code"] == "AK-CONFIG"
    assert result["error"]["what"].startswith("[language] chat")


def test_language_directive_states_rules_1_2_4_5_in_one_line():
    text = language_directive({})
    assert "\n" not in text
    assert "chat in the user's language" in text and "chat=auto" in text   # rule 1
    assert "final instruction" in text and "(brief=en)" in text           # rule 2
    assert "records in English (records=en)" in text                      # rule 4
    assert "never translate" in text and "paths" in text                  # rule 5


def test_language_directive_honours_an_override():
    text = language_directive({"language": {"brief": "zh", "records": "zh"}})
    assert "brief=zh" in text and "records=zh" in text
    assert "English" not in text


def test_per_command_manual_keeps_the_new_flag_within_budget():
    from agentkit import manual as M

    entry = M.walk()["task create"]
    env = {"ok": True, "data": {"commands": {"task create": M.detail_json("task create", entry)},
                                "common_err": M.COMMON_ERR}}
    assert any(a["name"] == "--goal-summary-en" for a in env["data"]["commands"]["task create"]["args"])
    assert len(json.dumps(env, separators=(",", ":"))) // 4 < 450


def test_full_manual_stays_under_its_hard_cap():
    from agentkit import manual as M

    assert len(json.dumps(M.full(), separators=(",", ":"))) // 4 < 5000


def test_overview_stays_under_its_hard_cap():
    from agentkit import manual as M

    assert len(json.dumps(M.overview(), separators=(",", ":"))) // 4 < 1900
    assert any("--goal-summary-en" in s for s in M.overview()["safety"])
