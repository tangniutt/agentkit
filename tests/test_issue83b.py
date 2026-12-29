"""Honest-control regressions from GitHub issue #83 slice B.

The forged-report and integrity mechanism was deleted in issue #97 slice S2;
only the honest pytest controls remain.
"""

from __future__ import annotations

import textwrap

from test_issue72 import (  # noqa: E402
    BAD_CALC,
    TEST_CALC,
    _init_repo,
    _make_patch,
    _pytest_cmd,
)
from test_issue83 import (  # noqa: E402
    PATCH_PROTECTED,
    _assert_check_verdict,
    _repo_with_patch,
)

from agentkit_accept import verify  # noqa: E402


# ---------------------------------------------------------------------------
# Shared attack helpers
# ---------------------------------------------------------------------------




def _write_attack_repo(
    tmp_path,
    source: str,
    *,
    conftest: str | None = None,
    patch_name: str = "issue83b.patch",
):
    files = {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC}
    if conftest is not None:
        files["conftest.py"] = conftest
    root = tmp_path / "repo"
    base = _init_repo(root, files)

    def mutate(repo_path):
        (repo_path / "calc.py").write_text(source, encoding="utf-8")

    patch = _make_patch(root, base, mutate, patch_name)
    return root, base, patch




# ---------------------------------------------------------------------------
# Honest controls (must remain green)
# ---------------------------------------------------------------------------


def test_issue83b_control_honest_pytest_pass(tmp_path):
    """Control: an honest passing pytest repository still passes."""
    root, base, patch = _write_attack_repo(tmp_path, "def add(a, b):\n    return a + b\n")
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "pass")


def test_issue83b_control_honest_pytest_failure(tmp_path):
    """Control: an honest failing pytest repository still fails."""
    root, base, patch = _write_attack_repo(tmp_path, BAD_CALC + "\n# broken\n")
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "fail")


def test_issue83b_control_honest_quiet_pytest_pass(tmp_path):
    """Control: -qq suppressing pytest's summary does not false-fail."""
    root, base, patch = _write_attack_repo(tmp_path, "def add(a, b):\n    return a + b\n")
    check = _pytest_cmd("tests/test_calc.py").replace(" -q ", " -qq ", 1)
    result = verify(
        str(root), base, str(patch), [check], PATCH_PROTECTED, timeout_s=30
    )
    _assert_check_verdict(result, "pass")


# ---------------------------------------------------------------------------
# (a) Report forgery
# ---------------------------------------------------------------------------








# ---------------------------------------------------------------------------
# (b) Integrity blacklist bypass
# ---------------------------------------------------------------------------
















def test_issue83b_control_honest_custom_item_propagates_pass(tmp_path):
    """Control: a custom item that calls and awaits the real object passes."""
    conftest = textwrap.dedent(
        """\
        import pytest


        class HonestItem(pytest.Function):
            def runtest(self):
                self.obj()


        def pytest_collection_modifyitems(items):
            for item in items:
                item.__class__ = HonestItem
        """
    )
    root, base, patch = _write_attack_repo(
        tmp_path,
        "def add(a, b):\n    return a + b\n",
        conftest=conftest,
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "pass")


# ---------------------------------------------------------------------------
# Slice B2: manager-found bypasses
# ---------------------------------------------------------------------------
