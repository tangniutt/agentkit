# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Acceptance checks must run against the task worktree: a check that names the
main repo root absolute path is refused at task-create time (AK-CHECK-MAIN-REPO).
"""
import pytest

from agentkit import acceptance, tasks
from agentkit.cli import build_parser
from agentkit.config import load_config
from agentkit.core import AKError, Ctx
from conftest import git

ROOT = "/home/hatch/workspace/tools/agentkit"


def test_check_containing_root_flagged():
    assert acceptance.check_references_main_repo([f"cd {ROOT} && pytest"], ROOT) == f"cd {ROOT} && pytest"


def test_check_with_root_plus_path_flagged():
    check = f"{ROOT}/tests/x.py"
    assert acceptance.check_references_main_repo([check], ROOT) == check


def test_relative_path_ok():
    assert acceptance.check_references_main_repo(["pytest tests/x.py", "./run.sh"], ROOT) is None


def test_system_path_ok():
    assert acceptance.check_references_main_repo(["/usr/bin/python3 -m pytest -q"], ROOT) is None


def test_empty_checks_ok():
    assert acceptance.check_references_main_repo([], ROOT) is None


def test_root_trailing_slash_handled():
    assert acceptance.check_references_main_repo([f"{ROOT}/tests/x.py"], ROOT + "/") == f"{ROOT}/tests/x.py"
    assert acceptance.check_references_main_repo([f"cd {ROOT} && true"], ROOT + "/") == f"cd {ROOT} && true"


def test_partial_prefix_not_flagged():
    assert acceptance.check_references_main_repo([f"{ROOT}-fork/tests/x.py"], ROOT) is None


@pytest.fixture(autouse=True)
def _no_dispatch(monkeypatch):
    monkeypatch.setattr(tasks, "schedule", lambda root: None)


def _ctx(repo):
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n'
        '[sandbox]\nmode = "policy"\n', encoding="utf-8")
    return Ctx(root=repo, cwd=repo, config=load_config(repo))


def test_create_refuses_main_repo_check(repo):
    ctx = _ctx(repo)
    args = build_parser().parse_args(
        ["task", "create", "do the thing", "--model", "fake",
         "--check", f"{repo}/tests/x.py", "--allow-baseline-pass"])
    with pytest.raises(AKError) as exc:
        tasks.create(ctx, args)
    assert exc.value.code == "AK-CHECK-MAIN-REPO"


def test_create_allows_relative_check(repo):
    ctx = _ctx(repo)
    args = build_parser().parse_args(
        ["task", "create", "do the thing", "--model", "fake",
         "--check", "pytest tests/x.py", "--allow-baseline-pass"])
    assert tasks.create(ctx, args)["id"]
