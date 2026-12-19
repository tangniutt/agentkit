# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Explicit advisory fast checks: quick worker feedback without weakening acceptance."""
import json
import os
from types import SimpleNamespace

import pytest

from agentkit import tasks as T
from agentkit.backends import ClaudeCodeBackend, CodexBackend, CursorBackend, OpenCodeBackend, QoderBackend
from agentkit.cli import build_parser
from agentkit.core import AKError
from agentkit.worker import FAST_CHECK_HEADER, fast_check_block, fast_check_lines

pytestmark = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")


def test_cli_accepts_repeatable_fast_check():
    args = build_parser().parse_args(["task", "create", "x", "--check", "true",
                                      "--fast-check", "pytest -q tests/test_a.py",
                                      "--fast-check", "pytest -q tests/test_b.py"])
    assert args.fast_check == ["pytest -q tests/test_a.py", "pytest -q tests/test_b.py"]


def test_fast_check_helper_is_deduped_and_capped():
    ns = SimpleNamespace(fast_check=[" true ", "true", "", "pytest -q tests/test_a.py"])
    assert T._fast_checks(ns) == ["true", "pytest -q tests/test_a.py"]
    with pytest.raises(AKError) as exc:
        T._fast_checks(SimpleNamespace(fast_check=[str(i) for i in range(9)]))
    assert exc.value.code == "AK-USAGE"


def test_fast_check_block_is_empty_on_default_path():
    assert fast_check_lines({}) == []
    assert fast_check_block({}) == ""
    assert FAST_CHECK_HEADER not in fast_check_block({"fast_checks": []})


def test_fast_check_block_is_advisory_only():
    block = fast_check_block({"fast_checks": ["pytest -q tests/test_a.py"]})
    assert block == (FAST_CHECK_HEADER + "\n- pytest -q tests/test_a.py\n")
    assert "advisory only" in block
    assert "then ALL acceptance checks" in block


@pytest.mark.parametrize("cls", [CodexBackend, OpenCodeBackend, QoderBackend, ClaudeCodeBackend, CursorBackend])
def test_external_prompts_carry_fast_checks_without_claiming_acceptance(cls):
    task = {"goal": "fix add", "checks": ["pytest -q"], "allow": [],
            "fast_checks": ["pytest -q tests/test_calc.py"]}
    obj = SimpleNamespace(task=task, allow_bash=False)
    prompt = cls._prompt(obj, "brief", None)
    assert FAST_CHECK_HEADER in prompt
    assert "- pytest -q tests/test_calc.py" in prompt
    assert "ACCEPTANCE CHECKS:\n- pytest -q\n" in prompt
    obj.task = {"goal": "fix add", "checks": ["pytest -q"], "allow": []}
    assert FAST_CHECK_HEADER not in cls._prompt(obj, "brief", None)


@pytest.mark.requires_bwrap
def test_fast_check_is_worker_advice_not_verification(ak, repo, fake):
    from test_m2_tasks import CHECK, FIX, create, project, tjson, wait

    project(repo, ak, fake)
    fast = "pytest -q tests/test_calc.py"
    fake.add("[FAST]", FIX)
    tid = create(ak, "fix add [FAST]", "--fast-check", fast)
    assert tjson(repo, tid)["fast_checks"] == [fast]
    assert tjson(repo, tid)["checks"] == [CHECK]

    s = wait(ak, tid)
    assert s["status"] == "done" and s["verdict"] == "pass", s
    system = fake.requests_for("[FAST]")[0]["body"]["messages"][0]["content"]
    assert FAST_CHECK_HEADER in system and f"- {fast}" in system
    assert "CHECKS the verifier will run:\n- " + CHECK in system
    receipt = json.loads((repo / ".agentkit" / "tasks" / tid / "receipt.json").read_text(encoding="utf-8"))
    assert [c["cmd"] for c in receipt["checks"]] == [CHECK]
    assert fast not in [c["cmd"] for c in receipt["checks"]]


@pytest.mark.requires_bwrap
def test_default_task_has_no_fast_check_prompt(ak, repo, fake):
    from test_m2_tasks import FIX, create, project, tjson, wait

    project(repo, ak, fake)
    fake.add("[NOFAST]", FIX)
    tid = create(ak, "fix add [NOFAST]")
    assert "fast_checks" not in tjson(repo, tid)
    s = wait(ak, tid)
    assert s["status"] == "done" and s["verdict"] == "pass", s
    system = fake.requests_for("[NOFAST]")[0]["body"]["messages"][0]["content"]
    assert FAST_CHECK_HEADER not in system
