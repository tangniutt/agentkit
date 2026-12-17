# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""P0-A: host-side git must never honour a worker-rewritten worktree `.git`/commondir.

A worker worktree is writable by the worker, so the `.git` gitfile and
`.git/worktrees/<id>/commondir` can be rewritten to point at an attacker-controlled
directory carrying `core.fsmonitor` (or hooks). Host-side git would then execute a
worker-chosen command. `trusted_git` pins --git-dir from the repository root and
refuses when either file no longer matches what `git worktree add` wrote.
"""
import os
import subprocess
from pathlib import Path

import pytest

from agentkit.core import AKError
from agentkit.tasks import trusted_git, _worktree_admin_dir

# Worker shells export the guard-hook GIT_CONFIG_* pair; a test repo needs a clean git env.
ENV = {k: v for k, v in {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}.items()
       if not k.startswith("GIT_CONFIG_")}


def _seed(root: Path, tid: str = "tdeadbeef"):
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True, env=ENV)
    (root / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, env=ENV)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True, env=ENV)
    wt = root / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(root), "worktree", "add", "-q", "-b", f"agentkit/{tid}", str(wt)],
                   check=True, env=ENV)
    return wt


def _evil_dir(tmp_path: Path, marker: Path) -> Path:
    """An attacker-controlled git dir whose config runs a command via fsmonitor."""
    evil = tmp_path / "evil"
    evil.mkdir()
    script = tmp_path / "fsmonitor.sh"
    script.write_text("#!/bin/sh\ntouch %s\nexit 0\n" % marker, encoding="utf-8")
    script.chmod(0o755)
    if not (evil / ".git" / "HEAD").exists():
        subprocess.run(["git", "init", "-q", "-b", "main", str(evil)], check=True, env=ENV)
    (evil / ".git" / "config").write_text("[core]\n\tfsmonitor = %s\n" % script, encoding="utf-8")
    return evil


def test_trusted_root_detection_matches_task_worktrees(tmp_path):
    from agentkit.tasks import trusted_root_for

    root = tmp_path / "repo"
    wt = _seed(root)
    assert trusted_root_for(wt) == root.resolve()
    assert trusted_root_for(root) is None  # the host checkout itself is not a task worktree


def _plain_git_fires(wt: Path, marker: Path) -> bool:
    """Sanity on the PoC vector itself: plain `git -C wt` has no protection and runs the hook."""
    subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True, env=ENV)
    fired = marker.exists()
    if fired:
        marker.unlink()
    return fired


def test_trusted_git_runs_on_own_worktree(tmp_path):
    root = tmp_path / "repo"
    wt = _seed(root)
    (wt / "a.txt").write_text("two\n")
    assert trusted_git(root, wt, "rev-parse", "--show-toplevel").strip().endswith("worktrees/tdeadbeef")
    status = trusted_git(root, wt, "status", "--porcelain")
    assert "a.txt" in status


def test_gitfile_rewrite_is_refused(tmp_path):
    root = tmp_path / "repo"
    wt = _seed(root)
    evil = _evil_dir(tmp_path, tmp_path / "marker")
    (wt / ".git").write_text(f"gitdir: {evil}\n", encoding="utf-8")
    with pytest.raises(AKError) as ei:
        trusted_git(root, wt, "rev-parse", "HEAD")
    assert ei.value.code == "AK-GIT-REDIRECT"


def test_commondir_fsmonitor_is_not_executed(tmp_path):
    """The reported PoC: commondir rewritten to an fsmonitor-bearing git dir."""
    root = tmp_path / "repo"
    wt = _seed(root)
    admin = _worktree_admin_dir(root, "tdeadbeef")
    marker = tmp_path / "pwned"
    evil = _evil_dir(tmp_path, marker)
    (admin / "commondir").write_text(str(evil) + "\n", encoding="utf-8")
    with pytest.raises(AKError) as ei:
        trusted_git(root, wt, "diff", "--name-only")
    assert ei.value.code == "AK-GIT-REDIRECT"
    assert not marker.exists(), "host git executed the worker-chosen fsmonitor command"


def test_gitfile_redirect_is_refused_and_not_executed(tmp_path):
    """The second PoC: the worktree `.git` file points at a standalone attacker repo."""
    root = tmp_path / "repo"
    wt = _seed(root)
    marker = tmp_path / "pwned"
    evil = _evil_dir(tmp_path, marker)
    (wt / ".git").write_text(f"gitdir: {evil / '.git'}\n", encoding="utf-8")
    # the refusal must be what stops it: run the vector unprotected first and prove it fires
    if not _plain_git_fires(wt, marker):
        pytest.skip("fixture does not execute on this git build (vector unproven)")
    with pytest.raises(AKError) as ei:
        trusted_git(root, wt, "rev-parse", "HEAD")
    assert ei.value.code == "AK-GIT-REDIRECT"
    assert not marker.exists(), "trusted_git still executed the mode-selected command"


def test_trusted_git_env_blocks_fsmonitor_and_hooks(tmp_path):
    root = tmp_path / "repo"
    wt = _seed(root)
    # A config rewrite of the repository's own config is already a trusted-side concern;
    # assert the flags themselves via the helper's argv construction.
    from agentkit.tasks import _trusted_git_argv

    argv = _trusted_git_argv(root, root / ".agentkit" / "worktrees" / "tdeadbeef", "status")
    joined = " ".join(argv)
    assert "-c core.fsmonitor=false" in joined
    assert "-c core.hooksPath=/dev/null" in joined
    assert "-c core.pager=cat" in joined
    assert f"--git-dir={_worktree_admin_dir(root, 'tdeadbeef')}" in argv
    assert f"--work-tree={root.resolve() / '.agentkit' / 'worktrees' / 'tdeadbeef'}" in argv
    assert argv[1] == "-C"  # pathspecs resolve against the worktree, never the manager's cwd


def test_worktree_admin_dir_comes_from_root_not_gitfile(tmp_path):
    root = tmp_path / "repo"
    _seed(root)
    assert _worktree_admin_dir(root, "tdeadbeef") == root / ".git" / "worktrees" / "tdeadbeef"


def test_sandbox_binds_only_own_admin_dir_and_keeps_link_files_ro(tmp_path, monkeypatch):
    """P0-A: the whole `<gitdir>/worktrees` dir is no longer rw, and the link files are ro."""
    from agentkit import sandbox, tasks

    monkeypatch.setattr(sandbox, "available", lambda: True)
    root = tmp_path / "repo"
    wt = _seed(root)
    own_admin = tasks._worktree_admin_dir(root, "tdeadbeef")
    task_dir = root / ".agentkit" / "tasks" / "tdeadbeef"
    task_dir.mkdir(parents=True)
    logs = root / ".agentkit" / "logs"
    logs.mkdir(parents=True)
    link_files = [own_admin / "commondir", wt / ".git"]
    cmd = sandbox.wrap(["true"], wt, task_dir, logs, writable_paths=[own_admin], ro_files=link_files)
    binds = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--bind"]
    assert str(own_admin.resolve()) in binds
    assert str(own_admin.parent.resolve()) not in binds
    for f in link_files:
        i = cmd.index(str(f.resolve()))
        assert cmd[i - 1] == "--ro-bind"
        assert cmd.index(str(f.resolve())) > cmd.index(str(own_admin.resolve()))


def test_host_call_sites_refuse_a_redirected_worktree(tmp_path):
    """The real host paths (change scan, land, task diff, readonly gate) refuse, not run."""
    from agentkit import groups, tasks, verify as V

    root = tmp_path / "repo"
    wt = _seed(root)
    tid = "tdeadbeef"
    tasks.save(root, {"id": tid, "worktree": f".agentkit/worktrees/{tid}", "branch": f"agentkit/{tid}",
                      "base": "HEAD", "status": "done", "created": 0.0, "goal": "x"})
    marker = tmp_path / "pwned"
    evil = _evil_dir(tmp_path, marker)
    (tasks._worktree_admin_dir(root, tid) / "commondir").write_text(str(evil) + "\n", encoding="utf-8")

    with pytest.raises(AKError) as ei:
        V._git_changes(wt, "HEAD")  # lazy verify path
    assert ei.value.code == "AK-GIT-REDIRECT"
    with pytest.raises(AKError) as ei:
        tasks.task_changes(wt, "HEAD", [], root)
    assert ei.value.code == "AK-GIT-REDIRECT"
    with pytest.raises(AKError) as ei:
        tasks._land_task_changes(root, tasks.load(root, tid))
    assert ei.value.code == "AK-GIT-REDIRECT"
    with pytest.raises(AKError) as ei:
        tasks.task_diff(tasks.Ctx(root=root, cwd=root), tid)  # `task diff`
    assert ei.value.code == "AK-GIT-REDIRECT"
    assert groups.enforce_readonly(root, tid) == "readonly_violation: worktree git link redirected"
    assert not marker.exists(), "a host-side git path executed the worker-chosen fsmonitor command"


def test_land_commits_through_trusted_git(tmp_path):
    """The land path still stages and commits, with pathspecs resolved inside the worktree."""
    from agentkit import tasks, verify as V

    root = tmp_path / "repo"
    wt = _seed(root)
    tid = "tdeadbeef"
    base = trusted_git(root, wt, "rev-parse", "HEAD").strip()
    tasks.save(root, {"id": tid, "worktree": f".agentkit/worktrees/{tid}", "branch": f"agentkit/{tid}",
                      "base": base, "status": "done", "created": 0.0, "goal": "change a"})
    (wt / "a.txt").write_text("two\n")
    assert V._git_changes(wt, base, [], root) == {"a.txt": "M"}
    assert tasks._land_task_changes(root, tasks.load(root, tid))
    assert trusted_git(root, wt, "log", "--oneline", "-1").find("agentkit task") >= 0
    assert trusted_git(root, wt, "show", "HEAD:a.txt") == "two\n"


def test_worktree_config_extension_hook_is_not_executed(tmp_path):
    """`extensions.worktreeConfig` + `<admin>/config.worktree` is a second fsmonitor sink."""
    root = tmp_path / "repo"
    wt = _seed(root)
    marker = tmp_path / "pwned"
    evil = _evil_dir(tmp_path, marker)
    script = (evil / ".git" / "config").read_text().split("= ", 1)[1].strip()
    subprocess.run(["git", "-C", str(root), "config", "extensions.worktreeConfig", "true"], check=True, env=ENV)
    (_worktree_admin_dir(root, "tdeadbeef") / "config.worktree").write_text(
        "[core]\n\tfsmonitor = %s\n" % script, encoding="utf-8")
    trusted_git(root, wt, "status", "--porcelain")
    assert not marker.exists(), "trusted_git honoured config.worktree's fsmonitor"


def test_unregistered_tree_still_gets_hardened_config(tmp_path):
    """A path that was never registered as a worktree is not refused, but its config is inert."""
    from agentkit.tasks import git_invocation

    root = tmp_path / "repo"
    root.mkdir()
    fake = root / ".agentkit" / "worktrees" / "tdeadbeef"
    fake.mkdir(parents=True)
    marker = tmp_path / "pwned"
    _evil_dir(tmp_path, marker)
    (fake / ".git").write_text("gitdir: %s\n" % (tmp_path / "evil" / ".git"), encoding="utf-8")
    argv, genv = git_invocation(fake, "status", "--porcelain")
    assert argv[:2] == ["git", "-C"]
    assert "core.fsmonitor=false" in argv and "core.hooksPath=/dev/null" in argv
    subprocess.run(argv, capture_output=True, env={**ENV, **(genv or {})})
    assert not marker.exists(), "an unregistered worktree path was allowed to run worker config"
