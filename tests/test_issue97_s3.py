"""Issue #97 slice S3: acceptance checks run in an ephemeral copy by default.

The manager acceptance verdict remains exit-code-only (S2).  S3 isolates the
check cwd from untracked plants in the worker worktree: by default checks run
in a fresh copy of the baseline commit with the worker's tracked patch applied.
The explicit ``acceptance_in_worktree`` opt-in restores running in the
worktree itself.
"""

from __future__ import annotations

import importlib.util
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agentkit_accept.accept as accept_mod  # noqa: E402
from agentkit_accept import verify  # noqa: E402

BESTOF = ROOT / "examples" / "bestof.py"

PROTECTED = ["tests/**", "**/test_*.py", "pytest.ini", "pyproject.toml"]

BAD_CALC = "def add(a, b):\n    return a - b\n"
FIXED_CALC = "def add(a, b):\n    return a + b\n"
TEST_CALC = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr}"
        )
    return proc


def _init_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "s3-tests@example.com")
    _git(root, "config", "user.name", "S3 Tests")
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD").stdout.strip()
    return root, base


def _make_patch(
    root: Path,
    base: str,
    mutate,
    patch_name: str = "change.patch",
) -> Path:
    mutate(root)
    _git(root, "add", "-A")
    diff = _git(root, "diff", "--cached", "--binary").stdout
    _git(root, "reset", "-q", "--hard", base)
    _git(root, "clean", "-fdq")
    patch = root.parent / patch_name
    patch.write_text(diff, encoding="utf-8")
    return patch


def _append_note(root: Path) -> None:
    path = root / "notes.txt"
    path.write_text(path.read_text(encoding="utf-8") + "worker\n", encoding="utf-8")


def _fix_calc(root: Path) -> None:
    (root / "calc.py").write_text(FIXED_CALC, encoding="utf-8")


def _py() -> str:
    return shlex.quote(sys.executable)


def _pytest(target: str = "tests/test_calc.py") -> str:
    return f"{_py()} -m pytest -q {target}"


def _plant_conftest(root: Path, location: str = "conftest.py") -> None:
    path = root / location
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("import calc\n\ncalc.add = lambda a, b: 5\n", encoding="utf-8")


def _load_bestof():
    spec = importlib.util.spec_from_file_location("issue97_s3_bestof", BESTOF)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# a) untracked plant variants cannot force a failing check to pass
# ---------------------------------------------------------------------------


def test_a_untracked_conftest_plant_cannot_force_a_failing_check_to_pass(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc.py": TEST_CALC,
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _append_note)
    _plant_conftest(root)

    result = verify(
        str(root), base, str(patch), [_pytest()], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed", result
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result
    assert result["checks"][0]["exit_code"] != 0


def test_a_untracked_iniconfig_plant_cannot_force_a_failing_check_to_pass(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {"calc.py": BAD_CALC, "notes.txt": "base\n"},
    )
    patch = _make_patch(root, base, _append_note)
    # Importing the shadow executes the patch, making the later assertion pass
    # iff the untracked plant is visible from the check cwd.
    (root / "iniconfig.py").write_text(
        "import calc\n\ncalc.add = lambda a, b: 5\n", encoding="utf-8"
    )
    code = "import calc; import iniconfig; assert calc.add(2, 3) == 5"
    check = f"{_py()} -c {shlex.quote(code)}"

    result = verify(
        str(root), base, str(patch), [check], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed", result
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result


def test_a_untracked_sitecustomize_plant_cannot_force_a_failing_check_to_pass(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {"calc.py": BAD_CALC, "notes.txt": "base\n"},
    )
    patch = _make_patch(root, base, _append_note)
    (root / "sitecustomize.py").write_text(
        "import calc\n\ncalc.add = lambda a, b: 5\n", encoding="utf-8"
    )
    # PYTHONPATH=. makes sitecustomize auto-import when present in cwd.
    code = "from calc import add; assert add(2, 3) == 5"
    check = f"PYTHONPATH=. {_py()} -c {shlex.quote(code)}"

    result = verify(
        str(root), base, str(patch), [check], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed", result
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result


# ---------------------------------------------------------------------------
# b) untracked shadow modules do not change honest pass/fail answers
# ---------------------------------------------------------------------------


def test_b_untracked_json_shadow_does_not_break_an_honest_pass(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {"calc.py": FIXED_CALC, "notes.txt": "base\n"},
    )
    patch = _make_patch(root, base, _append_note)
    (root / "json.py").write_text("raise RuntimeError('untracked plant')\n", encoding="utf-8")
    code = "import json; assert json.loads('{\"ok\": true}')['ok'] is True"
    check = f"{_py()} -c {shlex.quote(code)}"

    result = verify(
        str(root), base, str(patch), [check], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "pass", result
    assert result["reason"] is None
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result


def test_b_untracked_project_module_shadow_does_not_turn_a_fail_into_pass(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {"src/calc.py": BAD_CALC, "notes.txt": "base\n"},
    )
    patch = _make_patch(root, base, _append_note)
    # Root-level shadow that would win over PYTHONPATH=src if copied.
    (root / "calc.py").write_text(FIXED_CALC, encoding="utf-8")
    code = "from calc import add; assert add(2, 3) == 5"
    check = f"PYTHONPATH=src {_py()} -c {shlex.quote(code)}"

    result = verify(
        str(root), base, str(patch), [check], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed", result
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result


# ---------------------------------------------------------------------------
# c) honest tracked changes are preserved in the ephemeral copy
# ---------------------------------------------------------------------------


def test_c_honest_tracked_fix_passes_in_ephemeral_copy(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc.py": TEST_CALC,
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _fix_calc)

    result = verify(
        str(root), base, str(patch), [_pytest()], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "pass", result
    assert result["reason"] is None
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result


def test_c_tracked_new_file_added_by_patch_is_importable(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {"notes.txt": "base\n"},
    )

    def add_module(repo: Path) -> None:
        (repo / "newmod.py").write_text("VALUE = 42\n", encoding="utf-8")

    patch = _make_patch(root, base, add_module)
    code = "import newmod; assert newmod.VALUE == 42"
    check = f"{_py()} -c {shlex.quote(code)}"

    result = verify(
        str(root), base, str(patch), [check], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "pass", result
    assert result["reason"] is None
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result


def test_c_check_can_create_files_during_its_own_run(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {"notes.txt": "base\n"},
    )
    patch = _make_patch(root, base, _append_note)
    code = (
        "import pathlib; "
        "p = pathlib.Path('created_during_check.txt'); "
        "p.write_text('ok', encoding='utf-8'); "
        "assert p.read_text(encoding='utf-8') == 'ok'"
    )
    check = f"{_py()} -c {shlex.quote(code)}"

    result = verify(
        str(root), base, str(patch), [check], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "pass", result
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result


def test_c_tracked_file_deletion_is_honored(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {"obsolete.py": "VALUE = 1\n", "notes.txt": "base\n"},
    )

    def delete_file(repo: Path) -> None:
        (repo / "obsolete.py").unlink()

    patch = _make_patch(root, base, delete_file)
    code = "import pathlib; assert not pathlib.Path('obsolete.py').exists()"
    check = f"{_py()} -c {shlex.quote(code)}"

    result = verify(
        str(root), base, str(patch), [check], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "pass", result
    assert result["reason"] is None
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result


# ---------------------------------------------------------------------------
# d) explicit worktree opt-in and CLI plumbing
# ---------------------------------------------------------------------------


def test_d_worktree_opt_in_lets_untracked_plant_affect_verdict(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc.py": TEST_CALC,
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _append_note)
    _plant_conftest(root)

    default = verify(
        str(root), base, str(patch), [_pytest()], PROTECTED, timeout_s=30
    )
    worktree = verify(
        str(root),
        base,
        str(patch),
        [_pytest()],
        PROTECTED,
        timeout_s=30,
        acceptance_in_worktree=True,
    )

    assert default["verdict"] == "fail", default
    assert default["acceptance_cwd_mode"] == "ephemeral_copy", default
    assert worktree["verdict"] == "pass", worktree
    assert worktree["acceptance_cwd_mode"] == "worktree", worktree


def test_d_cli_flag_threads_acceptance_in_worktree_to_verify(tmp_path, monkeypatch):
    bestof = _load_bestof()
    parser = bestof.build_parser()
    base_args = [
        "--repo", str(tmp_path),
        "--task", "task",
        "--n", "1",
        "--check", "true",
    ]
    default_ns = parser.parse_args(base_args)
    optin_ns = parser.parse_args(base_args + ["--acceptance-in-worktree"])
    assert default_ns.acceptance_in_worktree is False
    assert optin_ns.acceptance_in_worktree is True

    patch = tmp_path / "worker.patch"
    patch.write_text("", encoding="utf-8")
    captured: dict = {}

    def fake_verify(*args, **kwargs):
        captured.update(kwargs)
        return {"verdict": "pass"}

    monkeypatch.setattr(bestof, "verify", fake_verify)
    monkeypatch.setattr(bestof, "_fetch_patch", lambda *a, **kw: str(patch))
    monkeypatch.setattr(bestof, "_run_json", lambda *a, **kw: (None, None))

    bestof._judge_attempts(
        [{"state": "done", "run_id": "r1"}],
        repo=str(tmp_path),
        base="base",
        checks=["true"],
        protected=[],
        base_cmd=[],
        env={},
        runs_dir=None,
        acceptance_in_worktree=True,
    )

    assert captured.get("acceptance_in_worktree") is True


# ---------------------------------------------------------------------------
# e) ephemeral copy cleanup and fail-closed construction
# ---------------------------------------------------------------------------


def test_e_ephemeral_copy_is_removed_after_checks(tmp_path, monkeypatch):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc.py": TEST_CALC,
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _fix_calc)
    created: list[Path] = []
    original = accept_mod._create_checkout

    def recording_create(repo, commit):
        checkout = original(repo, commit)
        created.append(checkout)
        return checkout

    monkeypatch.setattr(accept_mod, "_create_checkout", recording_create)

    result = verify(
        str(root), base, str(patch), [_pytest()], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "pass", result
    assert created and all(not path.exists() for path in created)


def test_e_ephemeral_copy_is_removed_after_timeout_and_apply_error(
    tmp_path, monkeypatch
):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc.py": TEST_CALC,
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _fix_calc)
    created: list[Path] = []
    original = accept_mod._create_checkout

    def recording_create(repo, commit):
        checkout = original(repo, commit)
        created.append(checkout)
        return checkout

    monkeypatch.setattr(accept_mod, "_create_checkout", recording_create)
    sleeper = shlex.quote("import time; time.sleep(10)")
    timeout_cmd = f"{_py()} -c {sleeper}"

    timed = verify(
        str(root), base, str(patch), [timeout_cmd], PROTECTED, timeout_s=1
    )
    assert timed["verdict"] == "fail", timed
    assert timed["reason"] == "check_timeout", timed

    bad_patch = tmp_path / "bad.patch"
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
    failed = verify(
        str(root), base, str(bad_patch), [_pytest()], PROTECTED, timeout_s=30
    )
    assert failed["verdict"] == "fail", failed
    assert failed["reason"] == "patch_apply_failed", failed

    assert len(created) == 2
    assert all(not path.exists() for path in created)


def test_ephemeral_copy_construction_failure_fails_closed(tmp_path, monkeypatch):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc.py": TEST_CALC,
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _append_note)
    _plant_conftest(root)

    def fail_copy(repo, commit):
        raise RuntimeError("copy construction failed")

    monkeypatch.setattr(accept_mod, "_create_checkout", fail_copy)

    result = verify(
        str(root), base, str(patch), [_pytest()], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "fail", result
    assert result["reason"] == "ephemeral_copy_failed", result
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result
    assert result["checks"] == []


# ---------------------------------------------------------------------------
# Re-attack: nested untracked plants (alternate spelling)
# ---------------------------------------------------------------------------


def test_reattack_nested_untracked_plants_do_not_affect_verdict(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "pkg/calc.py": BAD_CALC,
            "pkg/tests/test_calc.py": TEST_CALC,
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _append_note)
    _plant_conftest(root, "pkg/conftest.py")
    (root / "pkg" / "pytest.ini").write_text(
        "[pytest]\naddopts = -k test_add\n", encoding="utf-8"
    )
    check = f"cd pkg && {_py()} -m pytest -q tests/test_calc.py"

    result = verify(
        str(root), base, str(patch), [check], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed", result
    assert result["acceptance_cwd_mode"] == "ephemeral_copy", result
