# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""CI regression (0.3.46, GitHub run 50067293664): a sandboxed task must still get a report.

When userns was lifted, bubblewrap finally ran in CI and 64 tests failed with worker tasks
ending ``status done`` / ``verdict invalid`` / ``summary missing``. The end-of-run verifier
copies the worker's diff onto a fresh worktree at the base commit, and it did so with
``git worktree add`` from inside the worker's own jail. That jail binds the repository
read-only (P0-A: only the task's own admin dir is writable), so git could not create
``.git/worktrees/<name>``:

    fatal: could not create directory of '.git/worktrees/wt': Read-only file system

The verifier then reported ``verify error: git worktree add failed`` and the task ended
invalid, so every sandboxed test failed wherever bubblewrap actually works (CI) and skipped
everywhere it does not (this box, without the shim below).

``_prepare_clean_tree`` now checks the base tree out directly (``read-tree`` +
``checkout-index`` into the jail's writable tmp dir, scratch index) when verification runs
inside the jail, and keeps the worktree path for a host-side verify. These tests pin that.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from agentkit import tasks
from conftest import git

pytestmark = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")

SHIM = '''#!/usr/bin/env python3
"""Test-only bwrap stand-in for hosts that cannot create a PID namespace.

Every flag is forwarded unchanged (all --ro-bind/--bind/--tmpfs pairs, so the jail's
read-only repository is preserved); --new-session is dropped and --unshare-all becomes the
user/ipc/uts/cgroup/net namespaces, everything except the PID one. This is what makes the
CI failure reproducible outside CI without changing what the jail enforces."""
import os, sys
out, args, i = [], sys.argv[1:], 0
while i < len(args):
    a = args[i]
    if a == "--new-session":
        i += 1
        continue
    if a == "--unshare-all":
        out += ["--unshare-user", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup", "--unshare-net"]
        i += 1
        continue
    out.append(a)
    i += 1
os.execv("/usr/bin/bwrap", ["bwrap"] + out)
'''


@pytest.fixture
def jail(monkeypatch):
    """A working ``bwrap`` on PATH, or skip when this host genuinely cannot run one.

    On CI ``sandbox.available()`` is already true and nothing is shimmed. Elsewhere the
    shim must live OUTSIDE /tmp: the jail replaces /tmp with a fresh tmpfs, so a binary
    under /tmp is invisible inside (and the interpreter's tempdir too).
    """
    from agentkit import sandbox

    if sandbox.available():
        return
    real = shutil.which("bwrap") or "/usr/bin/bwrap"
    if not os.path.exists(real):
        pytest.skip("bubblewrap is unavailable")
    shim = Path(tempfile.mkdtemp(prefix="ak-bwrap-shim-", dir="/var/tmp"))
    exe = shim / "bwrap"
    exe.write_text(SHIM)
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ.get('PATH', '')}")
    if not sandbox.available():
        pytest.skip("bubblewrap cannot create a jail on this host")


@pytest.fixture
def base_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "keep.txt").write_text("base\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return root


def _inside_jail(root: Path, scratch: Path, code: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run `code` (argv, not a shell line) in the same jail schedule() builds for a worker:
    the repository read-only, only the task worktree, a tmp dir and the task's own admin dir
    writable -- exactly what the end-of-run verifier runs in.

    The host home is NOT masked here: it is only masked to hide host state, and on a box
    where the interpreter itself lives under home (a venv) masking it would hide the python
    that runs the probe. The read-only repository, which is what the regression is about,
    is kept."""
    from agentkit import sandbox

    worktree = root / ".agentkit" / "worktrees" / "w1"
    if not worktree.exists():
        git(root, "worktree", "add", "-q", "--detach", "--force", str(worktree), "HEAD")
    task_dir = scratch / "task"
    task_dir.mkdir()
    admin = root / ".git" / "worktrees" / "w1"
    argv = sandbox.wrap([sys.executable, "-c", code], worktree, task_dir, task_dir,
                        network=True, ro_paths=[root], writable_paths=[admin])
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120, env={**os.environ, **(env or {})})


def test_worktree_add_is_impossible_inside_the_worker_jail(jail, base_repo, tmp_path):
    """The premise of the regression: the old verifier step fails inside the jail."""
    clean = tmp_path / "clean"
    r = _inside_jail(base_repo, tmp_path, (
        "import subprocess, sys\n"
        f"sys.exit(subprocess.run(['git', '-C', {str(base_repo)!r}, 'worktree', 'add', '-q', '--detach',\n"
        f"                '--force', {str(clean)!r}, 'HEAD']).returncode)\n"))
    assert r.returncode != 0
    assert "Read-only file system" in r.stderr, r.stderr


def test_verify_inside_the_jail_still_produces_a_report(jail, base_repo, tmp_path, monkeypatch):
    """`_prepare_clean_tree` materializes the base tree without registering a worktree, so the
    end-of-run verify inside the jail reaches a verdict instead of 'git worktree add failed'."""
    base = subprocess.run(["git", "-C", str(base_repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    out = tmp_path / "report.json"
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(tasks.__file__).resolve().parent.parent)!r})\n"
        "from agentkit import tasks\n"
        f"kind = tasks._prepare_clean_tree(Path({str(base_repo)!r}), Path({str(tmp_path / 'clean')!r}),\n"
        f"                                 {base!r}, Path({str(tmp_path)!r}))\n"
        f"print(json.dumps({{'kind': kind, 'calc': Path({str(tmp_path / 'clean' / 'calc.py')!r}).read_text(),\n"
        f"                 'keep': Path({str(tmp_path / 'clean' / 'keep.txt')!r}).read_text()}}))\n"
    )
    r = _inside_jail(base_repo, tmp_path, code, env={"AGENTKIT_SANDBOX": "1"})
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got["kind"] == "checkout", "inside the jail the repository must be left untouched"
    # the pristine base tree, not the worker's edits
    assert "a - b" in got["calc"] and got["keep"] == "base\n"
    # and the repository registered nothing: no admin dir was written for the verify tree
    names = sorted(p.name for p in (base_repo / ".git" / "worktrees").iterdir())
    assert names == ["w1"], names


def test_prepare_clean_tree_reset_reproduces_the_base_tree(jail, base_repo, tmp_path):
    """The baseline pass mutates the tree, then reset=True must restore the exact base tree."""
    out = tmp_path / "clean"
    (out / "sub").mkdir(parents=True)
    (out / "calc.py").write_text("worker edit\n")
    (out / "sub" / "junk.txt").write_text("leftover\n")
    base = subprocess.run(["git", "-C", str(base_repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    tasks._materialize_tree(base_repo, base, out, tmp_path / "idx", reset=True)
    assert (out / "calc.py").read_text() == "def add(a, b):\n    return a - b\n"
    assert (out / "keep.txt").read_text() == "base\n"
    assert not (out / "sub" / "junk.txt").exists(), "a reset removes files the baseline created"


def test_host_side_verify_still_registers_a_worktree(base_repo, tmp_path, monkeypatch):
    """Outside the jail nothing changes: the verifier still uses `git worktree add`."""
    monkeypatch.delenv("AGENTKIT_SANDBOX", raising=False)
    base = subprocess.run(["git", "-C", str(base_repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    assert tasks._prepare_clean_tree(base_repo, tmp_path / "clean", base, tmp_path) == "worktree"
    assert (base_repo / ".git" / "worktrees" / "clean").is_dir()
