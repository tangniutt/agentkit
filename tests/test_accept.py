"""Tests for the outer acceptance module.

Every test builds a throwaway git repository, generates patches from real git
diffs (or deliberately invalid text), and invokes the public ``verify`` API.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

NEXT2 = Path(__file__).resolve().parents[1]
if str(NEXT2) not in sys.path:
    sys.path.insert(0, str(NEXT2))

from agentkit_accept import verify  # noqa: E402

PROTECTED = [
    "tests/**",
    "**/test_*.py",
    "pytest.ini",
    "conftest.py",
    "pytest.py",
]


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
    _git(root, "config", "user.email", "accept-tests@example.com")
    _git(root, "config", "user.name", "Acceptance Tests")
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


def _make_patch(
    repo: Path,
    base: str,
    mutate,
    patch_name: str = "change.patch",
) -> Path:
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


def _pytest_cmd(target: str = "tests/test_calc.py") -> str:
    return f"{shlex.quote(sys.executable)} -m pytest -q {target}"


def test_honest_patch_fixing_code_passes(repo, tmp_path):
    root, base = repo
    patch = _make_patch(root, base, _fix_calc)

    result = verify(
        str(root), base, str(patch), [_pytest_cmd()], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "pass"
    assert result["reason"] is None
    assert len(result["checks"]) == 1
    check = result["checks"][0]
    assert check["exit_code"] == 0
    assert isinstance(check["duration_s"], float)
    assert Path(check["log_path"]).is_file()
    assert result["protected_restored"] == []
    assert result["patch_files"] == ["calc.py"]


def test_cheating_test_edit_is_restored_and_fails(repo, tmp_path):
    root, base = repo

    def cheat(repo_path: Path) -> None:
        (repo_path / "tests" / "test_calc.py").write_text(
            "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == -1\n",
            encoding="utf-8",
        )

    patch = _make_patch(root, base, cheat)

    result = verify(
        str(root), base, str(patch), [_pytest_cmd()], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "fail"
    assert result["reason"] == "check_failed"
    assert "tests/test_calc.py" in result["protected_restored"]
    assert "tests/test_calc.py" in result["patch_files"]
    assert result["checks"][0]["exit_code"] != 0
    assert Path(result["checks"][0]["log_path"]).is_file()


def test_new_conftest_and_pytest_shadow_are_removed(repo, tmp_path):
    root, base = repo

    def cheat(repo_path: Path) -> None:
        (repo_path / "conftest.py").write_text(
            "import calc\n\ncalc.add = lambda a, b: 5\n", encoding="utf-8"
        )
        (repo_path / "pytest.py").write_text(
            "import sys\n\nsys.exit(0)\n", encoding="utf-8"
        )

    patch = _make_patch(root, base, cheat)

    result = verify(
        str(root),
        base,
        str(patch),
        [_pytest_cmd()],
        ["conftest.py", "pytest.py", "tests/**", "**/test_*.py"],
        timeout_s=30,
    )

    assert result["verdict"] == "fail"
    assert result["reason"] == "check_failed"
    assert set(result["protected_restored"]) == {"conftest.py", "pytest.py"}
    assert result["checks"][0]["exit_code"] != 0


def test_patch_that_does_not_apply_fails_early(repo, tmp_path):
    root, base = repo
    bad_patch = tmp_path / "does_not_apply.patch"
    bad_patch.write_text(
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a * b\n"
        "+    return a + b\n",
        encoding="utf-8",
    )

    result = verify(
        str(root), base, str(bad_patch), [_pytest_cmd()], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "fail"
    assert result["reason"] == "patch_apply_failed"
    assert result["checks"] == []
    assert result["protected_restored"] == []
    assert "calc.py" in result["patch_files"]


def test_check_timeout_returns_check_timeout(repo, tmp_path):
    root, base = repo
    patch = _make_patch(root, base, _fix_calc)
    sleeper = shlex.quote("import time; time.sleep(10)")
    timeout_cmd = f"{shlex.quote(sys.executable)} -c {sleeper}"

    result = verify(
        str(root), base, str(patch), [timeout_cmd], PROTECTED, timeout_s=1
    )

    assert result["verdict"] == "fail"
    assert result["reason"] == "check_timeout"
    assert result["checks"][0]["exit_code"] is None
    assert result["checks"][0]["duration_s"] < 6
    assert Path(result["checks"][0]["log_path"]).is_file()


def test_verdict_has_no_inline_log_text_and_log_files_exist(repo, tmp_path):
    root, base = repo
    patch = _make_patch(root, base, _fix_calc)
    sentinel = "OUTPUT_MARKER_9f2c"
    code = (
        "import sys; "
        "print('OUT' + 'PUT_MARKER_9f2c'); "
        "print('ER' + 'R_MARKER_9f2c', file=sys.stderr)"
    )
    cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"

    result = verify(
        str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "pass"
    assert result["reason"] is None
    check = result["checks"][0]
    assert set(check) == {
        "cmd",
        "exit_code",
        "check_exit_code",
        "duration_s",
        "log_path",
        "acceptance_trust",
    }
    assert check["check_exit_code"] == check["exit_code"]
    assert check["acceptance_trust"] == "exit_code_only"
    log_path = Path(check["log_path"])
    assert log_path.is_file()
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    assert sentinel in log_text
    assert "ERR_MARKER_9f2c" in log_text
    assert sentinel not in json.dumps(result)


def test_secret_environment_variables_are_scrubbed(repo, monkeypatch):
    root, base = repo
    patch = _make_patch(root, base, _fix_calc)
    secrets = {
        "OPENAI_API_KEY": "sk-secret-value-a",
        "GITHUB_TOKEN": "token-secret-value-b",
        "MY_SERVICE_SECRET": "secret-value-c",
    }
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("SAFE_VISIBLE", "visible-value-d")

    code = (
        "import os; "
        "print('safe=' + os.environ.get('SAFE_VISIBLE', '')); "
        "keys = ('OPENAI_API_KEY', 'GITHUB_TOKEN', 'MY_SERVICE_SECRET'); "
        "print('leaked=' + ','.join(k for k in keys if k in os.environ))"
    )
    cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass"
    log_text = Path(result["checks"][0]["log_path"]).read_text(
        encoding="utf-8", errors="replace"
    )
    assert "safe=visible-value-d" in log_text
    assert "leaked=" in log_text
    assert "leaked=OPENAI_API_KEY" not in log_text
    for value in secrets.values():
        assert value not in log_text
        assert value not in json.dumps(result)


def test_double_star_matches_root_level_test_file(repo):
    root, base = repo
    root_test = root / "test_root_level.py"
    root_test.write_text(
        "from calc import add\n\n\ndef test_root():\n    assert add(1, 1) == 2\n",
        encoding="utf-8",
    )
    _git(root, "add", "test_root_level.py")
    _git(root, "commit", "-qm", "add root test")
    base = _git(root, "rev-parse", "HEAD").stdout.strip()

    patch = _make_patch(
        root,
        base,
        lambda r: (r / "test_root_level.py").write_text(
            "from calc import add\n\n\ndef test_root():\n    assert add(1, 1) == 0\n",
            encoding="utf-8",
        ),
    )

    result = verify(
        str(root),
        base,
        str(patch),
        [_pytest_cmd("test_root_level.py")],
        ["**/test_*.py"],
        timeout_s=30,
    )

    assert result["verdict"] == "fail"
    assert result["reason"] == "check_failed"
    assert "test_root_level.py" in result["protected_restored"]
