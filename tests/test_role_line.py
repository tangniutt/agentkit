# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S3.1 acceptance: manager-written role_line, linted and contract-frozen."""
from __future__ import annotations

import os
import sys

import pytest

from agentkit import role_line as RL
from agentkit.core import AKError
from conftest import git

pytestmark = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from test_m2_tasks import CHECK, create, project, tjson  # noqa: E402

CONTRACT = {"checks": ["pytest -q"], "allow": ["src/"], "baseline_must_fail": True}


@pytest.mark.parametrize("bad", ["", "我是工人：修 bug", "worker: fix bug", "随便写点什么", "修复：" + "x" * 130])
def test_lint_rejects_empty_self_description_no_verb_and_overlong(bad):
    assert RL.lint(bad)


@pytest.mark.parametrize("good", ["修复：pack 头部注入", "fix: merge_config_value", "审查：status --json 脱敏"])
def test_lint_accepts_manager_verb_and_scope(good):
    assert RL.lint(good) == []


def test_freeze_binds_role_text_and_contract():
    record = RL.freeze("修复：pack 头部注入", CONTRACT)
    assert RL.verify(record, CONTRACT)
    assert not RL.verify({**record, "role_line": "修复：别的范围"}, CONTRACT)
    assert not RL.verify(record, {**CONTRACT, "checks": ["pytest -q tests/other.py"]})
    with pytest.raises(AKError, match="lint"):
        RL.freeze("我是工人：修复一切", CONTRACT)


def test_task_create_stores_frozen_manager_role(repo, ak, fake):
    project(repo, ak, fake)
    tid = create(ak, "fix add", "--role-line", "修复：calc.py 加法")
    task = tjson(repo, tid)
    assert task["role_line"] == "修复：calc.py 加法"
    assert RL.verify(task, {"checks": task["checks"], "allow": task["allow"],
                            "baseline_must_fail": task["acceptance"]["baseline_must_fail"]})


def test_task_create_refuses_self_describing_role(repo, ak, fake):
    project(repo, ak, fake)
    r = ak("task", "create", "fix add", "--check", CHECK, "--role-line", "我是工人：修 bug")
    assert not r["ok"]
