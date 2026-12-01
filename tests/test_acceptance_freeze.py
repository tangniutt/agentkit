# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""H3: acceptance criteria are frozen at create (docs/ai-dev-team-design.md
section 5). verify_task re-checks the stored acceptance against the
create-time hash (and the flat checks/allow mirrors) and refuses to
verify when they drifted — the receipt must never claim frozen criteria
were used when edited ones were.
Unit level: fake model config, scheduling monkeypatched out.
"""
import pytest

from agentkit import tasks
from agentkit.cli import build_parser
from agentkit.config import load_config
from agentkit.core import AKError, Ctx
from conftest import git


def _project(repo):
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n'
        '[sandbox]\nmode = "policy"\n', encoding="utf-8")
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    args = build_parser().parse_args(
        ["task", "create", "do the thing", "--model", "fake", "--check", "true", "--allow-baseline-pass"])
    return tasks.create(ctx, args)["id"]


@pytest.fixture(autouse=True)
def _no_dispatch(monkeypatch):
    monkeypatch.setattr(tasks, "schedule", lambda root: None)


def test_verify_runs_with_untouched_criteria(repo):
    tid = _project(repo)
    rep = tasks.verify_task(repo, tid)  # must not raise the freeze error
    assert rep["verdict"] in {"pass", "fail", "needs_review"}


def test_verify_refuses_tampered_acceptance(repo):
    tid = _project(repo)
    t = tasks.load(repo, tid)
    t["acceptance"]["checks"] = ["true"]  # same text, but re-serialized below
    t["acceptance"]["checks"] = ["echo pwned"]
    tasks.save(repo, t)
    with pytest.raises(AKError) as e:
        tasks.verify_task(repo, tid)
    assert e.value.code == "AK-TASK-STATE"


def test_verify_refuses_tampered_flat_checks(repo):
    tid = _project(repo)
    t = tasks.load(repo, tid)
    t["checks"] = ["echo pwned"]
    tasks.save(repo, t)
    with pytest.raises(AKError) as e:
        tasks.verify_task(repo, tid)
    assert e.value.code == "AK-TASK-STATE"
