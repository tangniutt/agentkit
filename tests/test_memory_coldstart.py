# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 addendum 2: cold-start memory proposals from git history (proposal channel only)."""
import json
import subprocess

import pytest

from agentkit import coldstart, curator, memory
from agentkit.core import AKError, Ctx


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
                   check=True, capture_output=True)


@pytest.fixture
def history(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "pyproject.toml").write_text("[project]\nname='p'\n[tool.pytest.ini_options]\n")
    files = {"api.py": "", "docs/api.md": "", "util.py": ""}
    for f in files:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_text("")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-s", "-m", "chore: init")
    for i in range(6):   # api.py and docs/api.md always change together
        (root / "api.py").write_text(f"v{i}\n")
        (root / "docs/api.md").write_text(f"v{i}\n")
        _git(root, "commit", "-q", "-s", "-am", f"feat: api step {i}")
    for i in range(3):
        (root / "util.py").write_text(f"u{i}\n")
        _git(root, "commit", "-q", "-s", "-am", f"fix: util regression {i}")
    return root


def test_proposal_only_never_writes_memory(history):
    ctx = Ctx(root=history, cwd=history)
    out = coldstart.propose_from_git(ctx)
    assert out["requires_apply"] and out["actions"] >= 4 and out["commits_read"] == 10
    assert not list((history / ".agentkit" / "memory").glob("*.md")) if (history / ".agentkit" / "memory").exists() else True
    doc = json.loads((history / out["proposal"]).read_text())
    assert doc["source"] == "git-history" and not doc["invalid"]
    by_id = {a["id"]: a for a in doc["actions"]}
    assert "feat (6)" in by_id["git-commit-prefixes"]["body"]
    assert "10 of 10" in by_id["git-signoff"]["body"]
    assert "when api.py changes, docs/api.md changed too in 7 of 7" in by_id["git-cochange"]["body"]
    assert "util.py (3 fix/revert commits)" in by_id["git-fix-prone"]["body"]
    assert "python -m pytest -q" in by_id["git-test-command"]["body"]
    assert all(a["reason"] for a in doc["actions"])


def test_manager_applies_after_review(history):
    ctx = Ctx(root=history, cwd=history)
    out = coldstart.propose_from_git(ctx)
    res = curator.apply_proposal(ctx, out["proposal"])
    assert res["applied"] == out["actions"]
    assert memory.get(ctx, "git-cochange")["category"] == "conventions"
    again = coldstart.propose_from_git(ctx)       # existing ids are not proposed twice
    assert again["actions"] == 0 and again["invalid"] == out["actions"]


def test_thin_history_proposes_little_and_never_guesses(tmp_path):
    root = tmp_path / "tiny"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.txt").write_text("x")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "first")
    out = coldstart.propose_from_git(Ctx(root=root, cwd=root))
    assert out["actions"] == 0


def test_not_a_git_repo_is_a_stable_error(tmp_path):
    with pytest.raises(AKError):
        coldstart.read_history(tmp_path)


def test_cli_from_git(ak, repo):
    bad = ak("memory", "curate", "--from-git")
    assert not bad["ok"] and bad["error"]["code"] == "AK-TASK-NOGIT"
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("x")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "first")
    r = ak("memory", "curate", "--from-git", "--limit", "50")
    assert r["ok"] and r["data"]["requires_apply"] and r["data"]["proposal"].startswith(".agentkit/curator/proposals/")
