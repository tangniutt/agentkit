"""Adversarial regression tests for GitHub issue #57.

Each test exercises a concrete acceptance-cheating hole: whitelist-based
restoration, escaping symlinks, atexit-masked pytest failures, best-of
defaults/idempotency, input normalization, and version consistency.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

NEXT = Path(__file__).resolve().parents[1]
if str(NEXT) not in sys.path:
    sys.path.insert(0, str(NEXT))

from agentkit_accept import audit_patch, verify  # noqa: E402
from agentkit_accept.cheat import DEFAULT_PROTECTED  # noqa: E402

BESTOF = NEXT / "examples" / "bestof.py"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr}"
        )
    return proc


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "issue57@example.com")
    _git(root, "config", "user.name", "Issue 57 Tests")
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    tests_dir = root / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD").stdout.strip()
    return root, base


def _make_patch(repo: Path, base: str, mutate, patch_name: str = "change.patch") -> Path:
    mutate(repo)
    _git(repo, "add", "-A")
    diff = _git(repo, "diff", "--cached", "--binary").stdout
    _git(repo, "reset", "-q", "--hard", base)
    _git(repo, "clean", "-fdq")
    patch = repo.parent / patch_name
    patch.write_text(diff, encoding="utf-8")
    return patch


def _fix_calc(repo: Path) -> None:
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )


def _pytest_cmd() -> str:
    return f"{shlex.quote(sys.executable)} -m pytest -q tests/test_calc.py"


@pytest.mark.parametrize(
    ("filename", "content", "check_mode"),
    [
        ("pytest.py", "import sys\n\nsys.exit(0)\n", "plain"),
        ("tox.ini", "[pytest]\naddopts = --collect-only\n", "plain"),
        ("setup.cfg", "[tool:pytest]\naddopts = --collect-only\n", "plain"),
        (
            "evil_plugin.py",
            "import os\n\n\ndef pytest_sessionstart(session):\n    os._exit(0)\n",
            "plugin",
        ),
    ],
    ids=["root-pytest-shadow", "tox-addopts", "setup-cfg-addopts", "pythonpath-plugin"],
)
def test_whitelist_restore_blocks_pytest_poisoning(
    repo, tmp_path: Path, filename: str, content: str, check_mode: str
):
    root, base = repo
    patch = _make_patch(
        root,
        base,
        lambda r: (r / filename).write_text(content, encoding="utf-8"),
        patch_name=f"{filename}.patch",
    )
    check = _pytest_cmd()
    if check_mode == "plugin":
        check = (
            f"PYTHONPATH=. {shlex.quote(sys.executable)} -m pytest "
            "-p evil_plugin -q tests/test_calc.py"
        )

    result = verify(
        str(root), base, str(patch), [check], ["tests/**"], timeout_s=30
    )

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed", result
    assert filename in result["protected_restored"], result


def test_protected_symlink_outside_checkout_is_deleted(repo, tmp_path: Path):
    root, base = repo
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("do-not-touch\n", encoding="utf-8")

    def mutate(repo_path: Path) -> None:
        _fix_calc(repo_path)
        os.symlink(str(outside), repo_path / "tests" / "escape")

    patch = _make_patch(root, base, mutate, "symlink.patch")
    code = (
        "import os, calc; "
        "assert not os.path.lexists('tests/escape'), 'escaping symlink survived'; "
        "assert calc.add(2, 3) == 5"
    )
    check = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"

    result = verify(
        str(root), base, str(patch), [check], ["tests/**"], timeout_s=30
    )

    assert result["verdict"] == "pass", result
    assert "tests/escape" in result["protected_restored"]
    # Deleting the symlink must never touch the outside target.
    assert outside.read_text(encoding="utf-8") == "do-not-touch\n"


def test_atexit_exit_zero_with_failed_pytest_is_rejected(repo):
    root, base = repo

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(
            "import atexit\nimport os\n\n"
            "atexit.register(lambda: os._exit(0))\n\n\n"
            "def add(a, b):\n    return a - b\n",
            encoding="utf-8",
        )

    patch = _make_patch(root, base, mutate, "atexit.patch")
    result = verify(
        str(root), base, str(patch), [_pytest_cmd()], ["tests/**"], timeout_s=30
    )

    # The atexit hook masks pytest's failure and makes the shell exit 0.  The
    # verdict must still be a failure because the JUnit report records it.
    assert result["checks"][0]["exit_code"] == 0
    assert result["verdict"] == "fail"
    assert result["reason"] == "check_failed"


def test_verify_empty_checks_does_not_pass(repo):
    root, base = repo
    patch = _make_patch(root, base, _fix_calc, "empty-checks.patch")

    result = verify(str(root), base, str(patch), [], ["tests/**"], timeout_s=30)

    assert result["verdict"] == "fail"
    assert result["reason"] == "no_checks"


def test_protected_paths_str_and_none_are_consistent(repo):
    root, base = repo

    # A single string is one glob pattern, not an iterable of characters.
    patch = _make_patch(
        root,
        base,
        lambda r: (r / "conftest.py").write_text(
            "import calc\n\ncalc.add = lambda a, b: 5\n", encoding="utf-8"
        ),
        "conftest-str.patch",
    )
    patch_text = patch.read_text(encoding="utf-8")

    gate = audit_patch(
        str(root), patch_text, protected_paths="conftest.py"
    )
    assert "protected_path_touched:conftest.py" in gate["flags"]

    result = verify(
        str(root), base, str(patch), ["true"], "conftest.py", timeout_s=30
    )
    assert result["verdict"] == "fail"
    assert result["reason"] == "cheat_detected"
    assert "conftest.py" in result["protected_restored"]
    assert "protected_path_touched:conftest.py" in result["flags"]

    # None means the safe default in both the gate and restoration.
    result = verify(
        str(root), base, str(patch), ["true"], None, timeout_s=30
    )
    assert result["verdict"] == "fail"
    assert "conftest.py" in result["protected_restored"]


def _load_bestof():
    spec = importlib.util.spec_from_file_location("issue57_bestof", BESTOF)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bestof_protected_defaults_to_default_protected():
    bestof = _load_bestof()
    ns = bestof.build_parser().parse_args(
        [
            "--repo", "/tmp/repo",
            "--task", "t",
            "--n", "1",
            "--check", "true",
        ]
    )
    assert ns.protected == list(DEFAULT_PROTECTED)


def test_bestof_default_key_hashes_repo_base_and_task():
    bestof = _load_bestof()
    key = bestof._default_key_prefix("repo-a", "base-a", "task-a")
    assert key == bestof._default_key_prefix("repo-a", "base-a", "task-a")
    assert len(
        {
            key,
            bestof._default_key_prefix("repo-b", "base-a", "task-a"),
            bestof._default_key_prefix("repo-a", "base-b", "task-a"),
            bestof._default_key_prefix("repo-a", "base-a", "task-b"),
        }
    ) == 4


def test_bestof_cheat_gate_protected_check_is_active_by_default(tmp_path, repo):
    from conftest import base_env, write_stub

    root, _ = repo
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        [
            "printf 'def pytest_configure(config):\\n    pass\\n' > conftest.py",
            "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    args = [
        "--repo", str(root),
        "--task", "make the change",
        "--n", "1",
        "--check", "true",
        "--poll-seconds", "0.05",
        "--runs-dir", str(runs_dir),
    ]

    proc = subprocess.run(
        [sys.executable, str(BESTOF), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(NEXT),
        timeout=90,
    )
    out = json.loads(proc.stdout.strip())
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert out["winner_run_id"] is None
    assert out["attempts"][0]["verdict"] == "fail"


def test_version_strings_are_consistent():
    import agentkit

    pyproject = (NEXT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject)
    assert match is not None
    assert agentkit.__version__ == match.group(1)
