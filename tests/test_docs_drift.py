# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Pin the manual budgets, the command coverage and the error-code registry against drift.

Budgets are hard and must never be raised: trim wording instead.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentkit import manual
from agentkit.events import ERRORS

ROOT = Path(__file__).resolve().parents[1]
FULL_BUDGET = 5000
OVERVIEW_BUDGET = 1900
COMMAND_BUDGET = 450


def test_overview_budget():
    assert manual.tokens(manual.overview()) < OVERVIEW_BUDGET


def test_full_budget():
    assert manual.tokens(manual.full()) < FULL_BUDGET


def test_per_command_budget():
    tree = manual.walk()
    over = {k: manual.tokens(manual.detail_json(k, v)) for k, v in tree.items()}
    over = {k: n for k, n in over.items() if n >= COMMAND_BUDGET}
    assert not over, f"per-command budget {COMMAND_BUDGET} exceeded: {over}"


def test_every_cli_command_has_a_spec_entry():
    commands = set(manual.walk())
    missing = sorted(commands - set(manual.SPEC))
    assert not missing, f"CLI commands without a SPEC entry: {missing}"


def test_no_orphan_spec_entries():
    commands = set(manual.walk())
    orphans = sorted(set(manual.SPEC) - commands)
    assert not orphans, f"SPEC entries with no CLI command: {orphans}"


def test_every_spec_code_is_registered():
    unknown = sorted({c for s in manual.SPEC.values() for c in s["err"] if c not in ERRORS})
    assert not unknown, f"SPEC error codes missing from events.ERRORS: {unknown}"


def test_docs_errors_covers_the_registry():
    text = (ROOT / "docs" / "errors.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"`(AK-[A-Z0-9-]+)`", text))
    missing = sorted(set(ERRORS) - documented)
    assert not missing, f"registered error codes missing from docs/errors.md: {missing}"


def test_every_code_emitted_in_source_is_documented():
    """A code set on a task/run (``error_code=...``) must be explainable from docs/errors.md."""
    emitted = set()
    for path in (ROOT / "agentkit").rglob("*.py"):
        emitted |= set(re.findall(r'"(AK-[A-Z0-9][A-Z0-9-]*)"', path.read_text(encoding="utf-8")))
    text = (ROOT / "docs" / "errors.md").read_text(encoding="utf-8")
    undocumented = sorted(c for c in emitted if f"`{c}`" not in text)
    assert not undocumented, f"codes emitted in agentkit/ but absent from docs/errors.md: {undocumented}"


def test_docs_agent_manual_is_generated():
    text = (ROOT / "docs" / "agent-manual.md").read_text(encoding="utf-8")
    assert text == manual.markdown(), (
        "docs/agent-manual.md is stale; regenerate with `python -m agentkit.manual > docs/agent-manual.md`"
    )
