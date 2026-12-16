# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Brief contract lint: a dispatch warns when the goal names no target files, no data
source/entrypoint (bugfix: no reproduction entry) or no ambiguity policy."""

from types import SimpleNamespace

from agentkit import tasks


def _lint(goal, cfg=None):
    return [w for w in tasks.contract_lint(cfg or {}, goal) if w.startswith("LINT-CONTRACT")]


def test_a_complete_brief_has_no_contract_warning():
    goal = ("Add retry to net/fetch.py. Entry point: fetch_with_retry (net/fetch.py:6).\n"
            "Ambiguity: if unclear, take the simplest option and note it in CHANGELOG.md.")
    assert _lint(goal) == []


def test_missing_data_source_is_named():
    goal = "Add retry to net/fetch.py. Ambiguity: take the simplest option."
    got = _lint(goal)
    assert any("data source" in w for w in got)
    assert not any("target file" in w for w in got)
    assert not any("ambiguity" in w for w in got)


def test_missing_target_files_and_ambiguity_are_named():
    got = _lint("Make the loader faster.")
    assert any("target file" in w for w in got)
    assert any("ambiguity" in w for w in got)


def test_bugfix_needs_a_reproduction_entry_not_a_data_source():
    goal = "Fix the crash in calc.py.\nRepro: pytest tests/test_calc.py fails."
    got = _lint(goal)
    assert not any("data source" in w for w in got)
    assert not any("reproduction" in w for w in got)


def test_bugfix_without_reproduction_entry_is_named():
    goal = "Fix the crash in calc.py. Ambiguity: take the simplest option."
    got = _lint(goal)
    assert any("reproduction" in w for w in got)
    assert not any("data source" in w for w in got)


def test_off_is_silent():
    goal = "Make it faster."
    assert _lint(goal)  # default warn
    assert _lint(goal, {"tasks": {"contract_lint": "off"}}) == []


def test_brief_lint_reports_contract_warnings_at_create():
    a = SimpleNamespace(goal="Make the loader faster.", check=["pytest -q"], allow=["net/fetch.py"],
                        budget_tokens=1000, budget_usd=None, budget_minutes=None)
    got = tasks.brief_lint({}, a, "Make the loader faster.")
    assert any(w.startswith("LINT-CONTRACT") and "data source" in w for w in got)


def test_contract_lint_mode_is_validated():
    from agentkit import config

    assert config.config_problems({"tasks": {"contract_lint": "off"}}) == []
    assert config.config_problems({"tasks": {"contract_lint": "bogus"}})
