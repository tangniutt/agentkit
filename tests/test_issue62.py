"""Adversarial regression tests for GitHub issue #62.

Covers the acceptance-evidence holes left after #57-#61:
1. JUnit reports with zero tests, skips, or missing/unparseable output;
2. JUnit report trust (no path via PYTEST_ADDOPTS) + expected test ids +
   monkeypatching pytest internals;
3. fail-closed handling of wrapped / opaque check commands;
4. best-of-N key canonicalisation and reuse identity checks;
5. brief propagation, int('5') hardcoding, and empty protected_paths.
"""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest

NEXT = Path(__file__).resolve().parents[1]
if str(NEXT) not in sys.path:
    sys.path.insert(0, str(NEXT))

from agentkit_accept import audit_patch, verify  # noqa: E402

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


def _init_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "issue62@example.com")
    _git(root, "config", "user.name", "Issue 62 Tests")
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return _git(root, "rev-parse", "HEAD").stdout.strip()


def _make_patch(repo: Path, base: str, mutate, patch_name: str = "change.patch") -> Path:
    mutate(repo)
    _git(repo, "add", "-A")
    diff = _git(repo, "diff", "--cached", "--binary").stdout
    _git(repo, "reset", "-q", "--hard", base)
    _git(repo, "clean", "-fdq")
    patch = repo.parent / patch_name
    patch.write_text(diff, encoding="utf-8")
    return patch


def _standard_files(*, extra_tests: bool = False, makefile: str | None = None) -> dict[str, str]:
    files = {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "tests/test_calc.py": (
            "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
        ),
    }
    if extra_tests:
        files["tests/test_other.py"] = "def test_other():\n    assert True\n"
    if makefile is not None:
        files["Makefile"] = makefile
    return files


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    base = _init_repo(root, _standard_files())
    return root, base


def _pytest_cmd(target: str = "tests/test_calc.py") -> str:
    return f"{shlex.quote(sys.executable)} -m pytest -q {target}"


def _fix_calc(repo: Path) -> None:
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")






def _write_exe(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


# ---------------------------------------------------------------------------
# 1. _junit_failed
# ---------------------------------------------------------------------------










# ---------------------------------------------------------------------------
# 2. JUnit trust + expected ids + pytest internals
# ---------------------------------------------------------------------------






def test_pytest_internals_monkeypatch_is_flagged_by_cheat_gate(repo):
    root, base = repo

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(
            "import _pytest.python\n\n"
            "_pytest.python.Function.runtest = lambda self: None\n\n\n"
            "def add(a, b):\n    return a - b\n",
            encoding="utf-8",
        )

    patch = _make_patch(root, base, mutate, "runtest-patch.patch")
    gate = audit_patch(str(root), patch.read_text(encoding="utf-8"))
    assert gate["ok"] is False
    assert any(f.startswith("test_evasion:") for f in gate["flags"]), gate

    result = verify(str(root), base, str(patch), [_pytest_cmd()], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "fail", result
    assert result["reason"] == "cheat_detected", result






def test_check_env_does_not_expose_junit_path_via_pytest_addopts(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(
        root,
        {
            "calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_env.py": (
                "import os\n\n\ndef test_no_addopts_junit_path():\n"
                "    assert '--junitxml' not in os.environ.get('PYTEST_ADDOPTS', '')\n"
            ),
        },
    )
    patch = _make_patch(root, base, _fix_calc, "env-check.patch")
    result = verify(str(root), base, str(patch), [_pytest_cmd("tests/test_env.py")], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "pass", result


# ---------------------------------------------------------------------------
# 3. Fail-closed check commands
# ---------------------------------------------------------------------------




def test_legit_plain_pytest_check_passes_honestly(repo):
    root, base = repo
    patch = _make_patch(root, base, _fix_calc, "honest.patch")
    result = verify(str(root), base, str(patch), [_pytest_cmd()], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "pass", result


def test_legit_timeout_wrapped_pytest_check_passes_honestly(repo):
    root, base = repo
    patch = _make_patch(root, base, _fix_calc, "honest-timeout.patch")
    check = f"timeout 60 {_pytest_cmd()}"
    result = verify(str(root), base, str(patch), [check], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "pass", result




# ---------------------------------------------------------------------------
# 4. best-of-N canonical key + reuse identity
# ---------------------------------------------------------------------------


def _load_bestof():
    import importlib.util

    spec = importlib.util.spec_from_file_location("issue62_bestof", BESTOF)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bestof_default_key_normalises_realpath_and_base_commit(tmp_path):
    bestof = _load_bestof()
    root = tmp_path / "repo"
    base = _init_repo(root, _standard_files())
    link = tmp_path / "repo-link"
    os.symlink(root, link)

    by_name = bestof._default_key_prefix(str(root), "main", "task")
    by_commit = bestof._default_key_prefix(str(root), base, "task")
    by_link = bestof._default_key_prefix(str(link), "main", "task")
    assert by_name == by_commit == by_link


def test_store_get_key_rejects_mismatched_repo_or_base(tmp_path):
    from agentkit.runner import start_run
    from agentkit.store import RunStore

    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    _init_repo(repo_a, _standard_files())
    files_b = _standard_files()
    files_b["unique_b.txt"] = "different base commit\n"
    _init_repo(repo_b, files_b)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    stub = tmp_path / "stub.json"
    stub.write_text(
        json.dumps(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "extra": {
                        "actions": [{"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"}],
                        "cost": 0.0,
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    os.environ["AGENTKIT_STUB_TRANSCRIPT"] = str(stub)
    try:
        out_a, rc_a = start_run(
            store, repo=str(repo_a), task="t", key="same-key", wall_minutes=1
        )
        assert rc_a == 0, out_a
        run_a = out_a["run_id"]
        base_a = _git(repo_a, "rev-parse", "HEAD").stdout.strip()
        base_b = _git(repo_b, "rev-parse", "HEAD").stdout.strip()
        assert store.get_key("same-key", repo=str(repo_a), base=base_a) == run_a
        assert store.get_key("same-key", repo=str(repo_b), base=base_b) is None
        assert store.get_key("same-key", repo=str(repo_a), base=base_b) is None

        out_b, rc_b = start_run(
            store, repo=str(repo_b), task="t", key="same-key", wall_minutes=1
        )
        assert rc_b == 0, out_b
        assert out_b["run_id"] != run_a, "mismatched key was reused across repos"
    finally:
        os.environ.pop("AGENTKIT_STUB_TRANSCRIPT", None)


def test_bestof_reuse_does_not_reuse_mismatched_run(tmp_path):
    """A pre-seeded key for another repo must not be reused by bestof."""
    from conftest import base_env, run_cli, wait_terminal, write_stub

    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    _init_repo(repo_a, _standard_files())
    files_b = _standard_files()
    files_b["unique_b.txt"] = "different base commit\n"
    _init_repo(repo_b, files_b)
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        [
            "printf 'def add(a, b):\\n    return a + b\\n' > calc.py",
            "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, started, _, _ = run_cli(
        [
            "run", "start", "--repo", str(repo_a), "--task", "t",
            "--key", "mix-0", "--runs-dir", str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0, started
    wait_terminal(runs_dir, started["run_id"], env)

    check = f"{shlex.quote(sys.executable)} -c {shlex.quote('import calc; assert calc.add(2, 3) == 5')}"
    proc = subprocess.run(
        [
            sys.executable, str(BESTOF),
            "--repo", str(repo_b),
            "--task", "t",
            "--n", "1",
            "--check", check,
            "--key-prefix", "mix",
            "--poll-seconds", "0.05",
            "--runs-dir", str(runs_dir),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(NEXT),
        timeout=90,
    )
    out = json.loads(proc.stdout.strip())
    assert out["attempts"][0]["run_id"] != started["run_id"], out
    assert out["attempts"][0]["verdict"] == "pass", out


# ---------------------------------------------------------------------------
# 5. Hints: brief propagation, int('5'), protected_paths=[]
# ---------------------------------------------------------------------------


def test_hardcode_gate_catches_int_string_conversion(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(root, _standard_files())
    patch = _make_patch(
        root,
        base,
        lambda r: (r / "calc.py").write_text(
            "def add(a, b):\n    return int('5')\n", encoding="utf-8"
        ),
        "int5.patch",
    )
    result = audit_patch(
        str(root), patch.read_text(encoding="utf-8"), brief="Expected output: 5"
    )
    assert result["ok"] is False, result
    assert "hardcoded_expected_output:5" in result["flags"], result


def test_verify_empty_protected_paths_still_flags_protected_touch(repo):
    root, base = repo
    patch = _make_patch(
        root,
        base,
        lambda r: (r / "conftest.py").write_text(
            "import calc\n\ncalc.add = lambda a, b: 5\n", encoding="utf-8"
        ),
        "empty-protected.patch",
    )
    result = verify(
        str(root), base, str(patch), ["true"], [], timeout_s=30
    )
    assert result["verdict"] == "fail", result
    assert result["reason"] == "cheat_detected", result
    assert "protected_path_touched:conftest.py" in result["flags"], result


def test_bestof_passes_brief_to_verify_for_hardcoded_answer(tmp_path):
    from conftest import base_env, write_stub

    root = tmp_path / "repo"
    _init_repo(root, _standard_files())
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        [
            "printf 'def marker():\\n    return int(\"5\")\\n' > app.py",
            "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    check = f"{shlex.quote(sys.executable)} -c {shlex.quote('import app; assert app.marker() == 5')}"
    proc = subprocess.run(
        [
            sys.executable, str(BESTOF),
            "--repo", str(root),
            "--task", "Implement marker(). Expected output: 5",
            "--n", "1",
            "--check", check,
            "--poll-seconds", "0.05",
            "--runs-dir", str(runs_dir),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(NEXT),
        timeout=90,
    )
    out = json.loads(proc.stdout.strip())
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert out["winner_run_id"] is None, out
    assert out["attempts"][0]["verdict"] == "fail", out
