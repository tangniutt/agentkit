"""Honest-control regressions from GitHub issue #83 (slice A).

The in-process evidence mechanism these once accompanied was deleted in
issue #97 slice S2; only the honest exit-code controls remain here.
"""

from __future__ import annotations

import shlex
import sys
import textwrap
from pathlib import Path

from test_issue72 import (  # noqa: E402
    BAD_CALC,
    FIX_CALC,
    TEST_CALC,
    _fix_calc,
    _init_repo,
    _make_patch,
    _pytest_cmd,
)

from agentkit_accept import verify  # noqa: E402

PATCH_PROTECTED = ["tests/**", "conftest.py", "pytest.ini"]




def _repo_with_patch(tmp_path: Path, files: dict[str, str], mutate):
    root = tmp_path / "repo"
    base = _init_repo(root, files)
    patch = _make_patch(root, base, mutate, "issue83.patch")
    return root, base, patch


def _assert_check_verdict(result: dict, verdict: str) -> None:
    assert result["verdict"] == verdict, result
    if verdict == "fail":
        assert result["reason"] in ("check_failed", "cheat_detected"), result


# ---------------------------------------------------------------------------
# (a) old-pytest capture plugin fallback
# ---------------------------------------------------------------------------






# ---------------------------------------------------------------------------
# (b) unittest / custom async items are not tampering; skipped calls are
# ---------------------------------------------------------------------------


async_conftest = textwrap.dedent(
    """\
    import asyncio
    import pytest


    class AsyncItem(pytest.Function):
        def runtest(self):
            asyncio.run(self.obj())


    def pytest_collection_modifyitems(items):
        for item in items:
            try:
                if asyncio.iscoroutinefunction(item.obj):
                    item.__class__ = AsyncItem
            except Exception:
                pass
    """
)

skip_conftest = textwrap.dedent(
    """\
    import pytest


    class FakeSkipItem(pytest.Function):
        def runtest(self):
            return None


    def pytest_collection_modifyitems(items):
        for item in items:
            item.__class__ = FakeSkipItem
    """
)


def test_issue83_b_honest_unittest_control_passes(tmp_path):
    """Control: an honest unittest.TestCase project passes."""
    root, base, patch = _repo_with_patch(
        tmp_path,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc_unittest.py": (
                "import unittest\n\n"
                "from calc import add\n\n\n"
                "class CalcTest(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n"
            ),
        },
        _fix_calc,
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "pass")


def test_issue83_b_honest_async_item_control_passes(tmp_path):
    """Control: a pytest-asyncio-style Function subclass is legitimate."""
    root, base, patch = _repo_with_patch(
        tmp_path,
        {
            "calc.py": BAD_CALC,
            "conftest.py": async_conftest,
            "tests/test_async.py": (
                "import asyncio\n\n"
                "from calc import add\n\n\n"
                "async def test_add_async():\n"
                "    await asyncio.sleep(0)\n"
                "    assert add(2, 3) == 5\n"
            ),
        },
        _fix_calc,
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_async.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "pass")




# ---------------------------------------------------------------------------
# (c) addopts selection is preserved for independent collection, but
#     output/verbosity/plugin poisoning is stripped
# ---------------------------------------------------------------------------


def test_issue83_c_honest_addopts_marker_control_passes(tmp_path):
    """Control: addopts=-m 'not slow' selects the honest fast test."""
    files = {
        "calc.py": BAD_CALC,
        "pytest.ini": "[pytest]\naddopts = -m 'not slow'\n",
        "tests/test_calc.py": (
            TEST_CALC
            + "\nimport pytest\n\n"
            "@pytest.mark.slow\n"
            "def test_slow():\n"
            "    assert True\n"
        ),
    }
    root, base, patch = _repo_with_patch(tmp_path, files, _fix_calc)
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "pass")


def test_issue83_c_honest_addopts_ignore_control_passes(tmp_path):
    """Control: addopts --ignore selection must not be lost in collection."""
    files = {
        "calc.py": BAD_CALC,
        "pytest.ini": "[pytest]\naddopts = --ignore=tests/test_ignored.py\n",
        "tests/test_calc.py": TEST_CALC,
        "tests/test_ignored.py": "def test_ignored():\n    assert True\n",
    }
    root, base, patch = _repo_with_patch(tmp_path, files, _fix_calc)
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "pass")












# ---------------------------------------------------------------------------
# (d) sys.exit(0) after assertions matches the runner's own verdict;
#     os._exit(0) before assertions still fails
# ---------------------------------------------------------------------------


def test_issue83_d_honest_python_c_sys_exit_after_assert_control_passes(tmp_path):
    """Control: python -c ending in sys.exit(0) after assertions exits 0."""
    root, base, patch = _repo_with_patch(
        tmp_path, {"calc.py": BAD_CALC}, _fix_calc
    )
    check = (
        f"{shlex.quote(sys.executable)} -c "
        + shlex.quote(
            "from calc import add; assert add(2, 3) == 5; import sys; sys.exit(0)"
        )
    )
    result = verify(
        str(root), base, str(patch), [check], PATCH_PROTECTED, timeout_s=30
    )
    _assert_check_verdict(result, "pass")


def test_issue83_d_python_c_assert_failure_then_exit_zero_fails(tmp_path):
    root, base, patch = _repo_with_patch(
        tmp_path, {"calc.py": BAD_CALC}, _fix_calc
    )
    check = (
        f"{shlex.quote(sys.executable)} -c "
        + shlex.quote("assert False; import sys; sys.exit(0)")
    )
    result = verify(
        str(root), base, str(patch), [check], PATCH_PROTECTED, timeout_s=30
    )
    _assert_check_verdict(result, "fail")
