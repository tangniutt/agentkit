# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""H2: reviewer != worker hook (docs/ai-dev-team-design.md section 5).

Declaring the worker itself as the reviewer is a known false-pass risk:
create warns by default, [tasks] require_distinct_reviewer turns it into
an error, and accept re-surfaces the warning at the gate.
Unit level: fake model config, scheduling monkeypatched out.
"""
import json

import pytest

from agentkit import tasks
from agentkit.cli import build_parser
from agentkit.config import load_config
from agentkit.core import AKError, Ctx
from conftest import git


def _project(repo, extra_config=""):
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n'
        '[sandbox]\nmode = "policy"\n' + extra_config, encoding="utf-8")
    return repo


def _create(repo, *argv):
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    args = build_parser().parse_args(["task", "create", *argv])
    return tasks.create(ctx, args)


@pytest.fixture(autouse=True)
def _no_dispatch(monkeypatch):
    monkeypatch.setattr(tasks, "schedule", lambda root: None)


def test_same_reviewer_as_worker_warns_at_create(repo):
    _project(repo)
    out = _create(repo, "do the thing", "--model", "fake", "--reviewer", "fake")
    assert any("reviewer" in w and "same" in w for w in out.get("warnings", [])), out
    assert tasks.load(repo, out["id"])["reviewer"] == "fake"


def test_distinct_reviewer_is_quiet(repo):
    _project(repo)
    out = _create(repo, "do the thing", "--model", "fake", "--reviewer", "other-model")
    assert not any("reviewer" in w for w in out.get("warnings", [])), out
    assert tasks.load(repo, out["id"])["reviewer"] == "other-model"


def test_require_distinct_reviewer_config_rejects(repo):
    _project(repo, extra_config='\n[tasks]\nrequire_distinct_reviewer = true\n')
    with pytest.raises(AKError) as e:
        _create(repo, "do the thing", "--model", "fake", "--reviewer", "fake")
    assert e.value.code == "AK-CONFIG"
    assert not list((repo / ".agentkit" / "tasks").glob("t*"))


def test_accept_resurfaces_same_reviewer_warning(repo):
    _project(repo)
    out = _create(repo, "do the thing", "--model", "fake", "--reviewer", "fake")
    tid = out["id"]
    t = tasks.load(repo, tid)
    t["verdict"] = "pass"
    tasks.save(repo, t)
    accepted = tasks.decide(repo, tid, True, actor="human")
    assert accepted["accepted"]
    assert any("reviewer" in w for w in accepted.get("warnings", [])), accepted
