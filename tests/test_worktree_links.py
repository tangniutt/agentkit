# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Declared worktree links: `[worktree] link` dependencies live only in the main checkout."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agentkit import verify
from agentkit.core import Ctx
from conftest import git

PY = sys.executable
pytestmark = pytest.mark.skipif(os.name != "posix", reason="symlinks on POSIX")


def _project(repo, files=None):
    for rel, text in (files or {}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "baseline")


def _set_link_config(repo, paths, extra=""):
    cfg = repo / ".agentkit" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('[worktree]\nlink = [' + ", ".join(f'"{p}"' for p in paths) + "]\n" + extra, encoding="utf-8")


def _fake_node_modules(repo):
    pkg = repo / "node_modules" / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "index.js").write_text("module.exports = 1\n")


def test_task_create_symlinks_declared_dependencies(ak, repo, fake):
    # node_modules is untracked environment, created after the baseline commit
    _project(repo, {".gitignore": "node_modules/\n", "calc.py": "def add(a, b):\n    return a + b\n"})
    _fake_node_modules(repo)
    _set_link_config(repo, ["node_modules", "missing_deps"], '[sandbox]\nmode = "policy"\n')
    ak.env["FAKE_KEY"] = "fk" + "-" + "links" + "5" * 20
    assert ak("model", "add", "fake", "--base-url", fake.url, "--key-env", "FAKE_KEY")["ok"]
    r = ak("task", "create", "link the deps", "--check", f"{PY} -m pytest -q tests")
    assert r["ok"], r
    tid = r["data"]["id"]
    wt = repo / ".agentkit" / "worktrees" / tid
    try:
        link = wt / "node_modules"
        assert link.is_symlink(), "declared dependency must be linked into the task worktree"
        assert os.path.realpath(link) == os.path.realpath(repo / "node_modules")
        assert not (wt / "missing_deps").exists(), "missing sources are skipped silently"
    finally:
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)


def test_change_scan_ignores_declared_link_but_flags_real_replacement(repo):
    # deps/pkg.js is tracked, so a real replacement is visible to git (not just untracked)
    _project(repo, {"calc.py": "def add(a, b):\n    return a + b\n"})
    deps = repo / "deps"
    deps.mkdir()
    (deps / "pkg.js").write_text("module.exports = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "deps baseline")
    wt = repo.parent / "linked-wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(wt), "HEAD"], check=True)
    try:
        shutil.rmtree(wt / "deps")
        (wt / "deps").symlink_to(deps, target_is_directory=True)
        assert verify._git_changes(wt, "HEAD", ["deps"], repo) == {}
        assert verify._is_declared_link(wt / "deps", "deps", repo, ["deps"])
        # a worker that replaces the link with a real directory is a normal change
        (wt / "deps").unlink()
        (wt / "deps").mkdir()
        (wt / "deps" / "pkg.js").write_text("module.exports = 2\n")
        assert not verify._is_declared_link(wt / "deps", "deps", repo, ["deps"])
        assert verify._git_changes(wt, "HEAD", ["deps"], repo) == {"deps/pkg.js": "M"}
    finally:
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)


def test_prepared_copy_contains_declared_link_and_checks_resolve_it(repo, tmp_path):
    _project(repo, {".gitignore": "node_modules/\n", "calc.py": "def add(a, b):\n    return a + b\n"})
    _fake_node_modules(repo)  # untracked environment in the main checkout
    _set_link_config(repo, ["node_modules"])
    check = (f'"{PY}" -c "from pathlib import Path; '
             f"assert Path('node_modules/pkg/index.js').read_text() == 'module.exports = 1\\n'\"")
    ctx = Ctx(root=repo, cwd=repo)
    tmp = tmp_path / "verify"
    tmp.mkdir()
    where, changes, mode = verify._prepare_copy(ctx, tmp, "HEAD")
    try:
        assert (where / "node_modules").is_symlink()
        assert os.path.realpath(where / "node_modules") == os.path.realpath(repo / "node_modules")
        assert changes == {}, "declared links are environment, not worker changes"
        logs = tmp / "logs"
        logs.mkdir()
        assert verify.run_checks([check], where, 30, logs)[0]["result"] == "pass"
    finally:
        verify._cleanup(ctx, where, mode)
        shutil.rmtree(tmp, ignore_errors=True)
