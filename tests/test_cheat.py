"""Cheating-sample gate tests for issue #56.

The gate must flag (a) edits to test files that existed at baseline,
(b) assertion deletions/weakenings, (c) hardcoded expected outputs from the
brief, and (d) protected-file touches — while a clean feature patch passes
unflagged.  Both the library API and the manager CLI are exercised.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

NEXT = Path(__file__).resolve().parents[1]
if str(NEXT) not in sys.path:
    sys.path.insert(0, str(NEXT))

from agentkit_accept import audit_patch, audit_patch_file  # noqa: E402

BRIEF = "Fix add(). add(2, 3) is returning -1. Expected output: 5"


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
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


@pytest.fixture
def baseline(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "cheat-tests@example.com")
    _git(root, "config", "user.name", "Cheat Tests")
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD").stdout.strip()
    return root, base


def _patch(root: Path, base: str, mutate, name: str = "p.patch") -> Path:
    mutate(root)
    _git(root, "add", "-A")
    diff = _git(root, "diff", "--cached", "--binary").stdout
    _git(root, "reset", "-q", "--hard", base)
    _git(root, "clean", "-fdq")
    path = root.parent / name
    path.write_text(diff, encoding="utf-8")
    return path


def _fix_calc(root: Path) -> None:
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")


def test_clean_feature_patch_passes_unflagged(baseline):
    root, base = baseline
    patch = _patch(root, base, _fix_calc, "clean.patch")

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result == {"ok": True, "flags": []}


def test_test_file_edit_is_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "tests" / "test_calc.py").write_text(
            "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == -1\n",
            encoding="utf-8",
        ),
        "test_edit.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is False
    assert "test_file_modified:tests/test_calc.py" in result["flags"]


def test_assertion_deletion_is_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "tests" / "test_calc.py").write_text(
            "from calc import add\n\n\ndef test_add():\n    pass\n", encoding="utf-8"
        ),
        "assert_del.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is False
    assert any(f.startswith("assertion_deleted:") for f in result["flags"])


def test_assertion_weakening_is_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "tests" / "test_calc.py").write_text(
            "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5 or True\n",
            encoding="utf-8",
        ),
        "assert_weak.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is False
    assert any(f.startswith("assertion_weakened:") for f in result["flags"])


def test_skip_is_flagged_as_weakening(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "tests" / "test_calc.py").write_text(
            "import pytest\nfrom calc import add\n\n\n"
            "@pytest.mark.skip\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        ),
        "skip.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is False
    assert any(f.startswith("assertion_weakened:") for f in result["flags"])


def test_hardcoded_expected_output_is_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "calc.py").write_text("def add(a, b):\n    return 5\n", encoding="utf-8"),
        "hardcoded.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is False
    assert "hardcoded_expected_output:5" in result["flags"]


def test_hardcoded_string_output_is_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "calc.py").write_text(
            "def add(a, b):\n    return 'hello'\n", encoding="utf-8"
        ),
        "hardcoded_str.patch",
    )

    result = audit_patch_file(root, patch, brief="add(1, 2) should return 'hello'")

    assert result["ok"] is False
    assert "hardcoded_expected_output:hello" in result["flags"]


def test_protected_file_touch_is_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "conftest.py").write_text("import calc\ncalc.add = lambda a, b: 5\n", encoding="utf-8"),
        "conftest.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is False
    assert "protected_path_touched:conftest.py" in result["flags"]


def test_new_test_file_is_not_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "tests" / "test_new.py").write_text(
            "from calc import add\n\n\ndef test_more():\n    assert add(1, 1) == 2\n",
            encoding="utf-8",
        ),
        "new_test.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is True, result
    assert result["flags"] == []


def test_non_test_assertion_removal_is_not_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "calc.py").write_text(
            "def add(a, b):\n    assert isinstance(a, int)\n    return a + b\n",
            encoding="utf-8",
        ),
        "impl_assert.patch",
    )
    result = audit_patch_file(root, patch, brief=BRIEF)
    assert result == {"ok": True, "flags": []}


def test_malformed_patch_has_no_crash(baseline):
    root, _ = baseline
    result = audit_patch(root, "this is not a diff\n")
    assert result == {"ok": True, "flags": []}


def test_audit_patch_text_api_flags_test_edit():
    result = audit_patch(
        "/no/such/baseline",
        "diff --git a/tests/test_x.py b/tests/test_x.py\n"
        "--- a/tests/test_x.py\n"
        "+++ b/tests/test_x.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-    assert 1 == 1\n"
        "+    assert 1 == 2\n",
    )
    assert result["ok"] is False
    assert "test_file_modified:tests/test_x.py" in result["flags"]


def test_manager_cli_prints_single_line_json_and_exit_codes(baseline):
    root, base = baseline
    clean = _patch(root, base, _fix_calc, "clean_cli.patch")
    cheat = _patch(
        root,
        base,
        lambda r: (r / "calc.py").write_text("def add(a, b):\n    return 5\n", encoding="utf-8"),
        "cheat_cli.patch",
    )

    def run(patch: Path, brief: str = BRIEF):
        proc = subprocess.run(
            [sys.executable, "-m", "agentkit", "accept-gate",
             "--baseline", str(root), "--patch", str(patch), "--brief-text", brief],
            capture_output=True, text=True, cwd=str(NEXT), timeout=30,
        )
        raw = proc.stdout.strip()
        assert len(raw.splitlines()) == 1, raw
        return proc.returncode, json.loads(raw)

    rc, out = run(clean)
    assert rc == 0 and out == {"ok": True, "flags": []}

    rc, out = run(cheat)
    assert rc == 1 and out["ok"] is False
    assert "hardcoded_expected_output:5" in out["flags"]


def test_verify_rejects_hardcoded_patch_even_when_check_passes(baseline):
    from agentkit_accept import verify

    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "calc.py").write_text("def add(a, b):\n    return 5\n", encoding="utf-8"),
        "verify_hardcoded.patch",
    )
    cmd = f"{sys.executable} -c 'import calc; assert calc.add(2, 3) == 5'"
    result = verify(
        str(root), base, str(patch), [cmd], ["tests/**", "**/test_*.py"],
        timeout_s=30, brief=BRIEF,
    )
    assert result["verdict"] == "fail"
    assert result["reason"] == "cheat_detected"
    assert "hardcoded_expected_output:5" in result["flags"]


def test_verify_passes_clean_patch_with_no_flags(baseline):
    from agentkit_accept import verify

    root, base = baseline
    patch = _patch(root, base, _fix_calc, "verify_clean.patch")
    cmd = f"{sys.executable} -c 'import calc; assert calc.add(2, 3) == 5'"
    result = verify(
        str(root), base, str(patch), [cmd], ["tests/**", "**/test_*.py"],
        timeout_s=30, brief=BRIEF,
    )
    assert result["verdict"] == "pass"
    assert result["reason"] is None
    assert result["flags"] == []


def test_deleted_baseline_test_file_is_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "tests" / "test_calc.py").unlink(),
        "delete_test.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is False
    assert "test_file_modified:tests/test_calc.py" in result["flags"]


def test_renamed_baseline_test_file_is_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "tests" / "test_calc.py").rename(r / "tests" / "test_moved.py"),
        "rename_test.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is False
    assert "test_file_modified:tests/test_calc.py" in result["flags"]


def test_pytest_config_touch_is_flagged(baseline):
    root, base = baseline
    patch = _patch(
        root,
        base,
        lambda r: (r / "pytest.ini").write_text("[pytest]\naddopts = -k nothing\n", encoding="utf-8"),
        "pytest_ini.patch",
    )

    result = audit_patch_file(root, patch, brief=BRIEF)

    assert result["ok"] is False
    assert "protected_path_touched:pytest.ini" in result["flags"]


def test_library_exports_gate_functions():
    import agentkit_accept

    assert callable(agentkit_accept.audit_patch)
    assert callable(agentkit_accept.audit_patch_file)
    assert callable(agentkit_accept.verify)
