# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""H1: task create --skill/--doc mounting (docs/team/architecture/h1-design.md).

Unit level: create() runs against a temp git repo with a fake model config
and scheduling monkeypatched out, so no worker is ever dispatched.
"""
import hashlib
from pathlib import Path

import pytest

from agentkit import tasks
from agentkit.cli import build_parser
from agentkit.config import load_config
from agentkit.core import AKError, Ctx
from conftest import git

SKILL_TEXT = (Path(tasks.__file__).parent / "skills" / "cost-efficient-ai-development" / "SKILL.md").read_bytes()
SKILL_VERSION = hashlib.sha256(SKILL_TEXT).hexdigest()[:12]


def _project(repo):
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n'
        '[sandbox]\nmode = "policy"\n', encoding="utf-8")
    (repo / "guide.md").write_text("PROJECT GUIDE: be excellent.\n", encoding="utf-8")
    return repo


def _create(repo, *argv):
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    args = build_parser().parse_args(["task", "create", *argv])
    return tasks.create(ctx, args)


@pytest.fixture(autouse=True)
def _no_dispatch(monkeypatch):
    monkeypatch.setattr(tasks, "schedule", lambda root: None)


def test_create_mounts_skill_and_doc_into_goal(repo):
    """[pack] enabled = false: the 0.2.9 behaviour (full texts in the stored goal)."""
    _project(repo)
    with open(repo / ".agentkit" / "config.toml", "a", encoding="utf-8") as f:
        f.write("\n[pack]\nenabled = false\n")
    out = _create(repo, "do the thing", "--model", "fake", "--skill", "cost-efficient-ai-development", "--doc", "guide.md")
    t = tasks.load(repo, out["id"])
    assert t["goal"].startswith("MUST-READ (mounted by the supervisor; binding for this task):")
    assert f"----- skill: cost-efficient-ai-development (version {SKILL_VERSION}) -----" in t["goal"]
    assert SKILL_TEXT.decode("utf-8") in t["goal"]
    assert "----- doc: guide.md -----\nPROJECT GUIDE: be excellent." in t["goal"]
    assert t["goal"].endswith("GOAL:\ndo the thing")
    assert t["skills"] == [{"name": "cost-efficient-ai-development", "version": SKILL_VERSION}]
    assert t["docs"] == ["guide.md"]


def test_packed_create_keeps_the_goal_and_stores_mounts(repo):
    """C-22 3.6: with [pack] on (default) the goal stays the user's words; pack.build selects sections at run time."""
    _project(repo)
    out = _create(repo, "do the thing", "--model", "fake", "--skill", "cost-efficient-ai-development", "--doc", "guide.md")
    t = tasks.load(repo, out["id"])
    assert t["goal"] == "do the thing"
    assert t["mounts"] == [{"skill": "cost-efficient-ai-development", "version": SKILL_VERSION}, {"doc": "guide.md"}]
    assert t["skills"] == [{"name": "cost-efficient-ai-development", "version": SKILL_VERSION}] and t["docs"] == ["guide.md"]
    from agentkit import pack

    d = repo / ".agentkit" / "tasks" / t["id"]
    p = pack.build(repo, load_config(repo), t, "builtin", repo, d)
    assert "PROJECT GUIDE: be excellent." in p.brief and "MOUNTED SKILLS" in p.brief
    other = _create(repo, "do the thing", "--model", "fake")
    assert other["id"] != out["id"]  # mounts take part in the dedup hash


def test_create_unknown_skill_is_usage_error_and_creates_nothing(repo):
    _project(repo)
    with pytest.raises(AKError) as e:
        _create(repo, "do the thing", "--model", "fake", "--skill", "no-such-skill")
    assert e.value.code == "AK-USAGE"
    assert not list((repo / ".agentkit" / "tasks").glob("t*"))


def test_create_missing_doc_is_usage_error_and_creates_nothing(repo):
    _project(repo)
    with pytest.raises(AKError) as e:
        _create(repo, "do the thing", "--model", "fake", "--doc", "missing.md")
    assert e.value.code == "AK-USAGE"
    assert not list((repo / ".agentkit" / "tasks").glob("t*"))


def test_skill_name_traversal_is_rejected(repo):
    _project(repo)
    with pytest.raises(AKError) as e:
        _create(repo, "do the thing", "--model", "fake", "--skill", "../../etc/evil")
    assert e.value.code == "AK-USAGE"
    assert not list((repo / ".agentkit" / "tasks").glob("t*"))


def test_create_without_mounts_is_unchanged(repo):
    _project(repo)
    out = _create(repo, "do the thing", "--model", "fake")
    t = tasks.load(repo, out["id"])
    assert t["goal"] == "do the thing"
    assert "skills" not in t and "docs" not in t
