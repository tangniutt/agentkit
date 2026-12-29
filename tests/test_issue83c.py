"""Honest-control regressions from GitHub issue #83 slice C.

The direct-runner handshake mechanism was deleted in issue #97 slice S2;
compound commands are now judged by their single shell exit status.
"""

from __future__ import annotations

import shlex
import sys

from test_issue72 import (  # noqa: E402
    BAD_CALC,
    TEST_CALC,
    _fix_calc,
    _make_patch,
    _init_repo,
    _pytest_cmd,
)
from test_issue83 import (  # noqa: E402
    PATCH_PROTECTED,
    _assert_check_verdict,
    _repo_with_patch,
)
from agentkit_accept import verify  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _python_c(code: str) -> str:
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


def _fixed_repo(tmp_path):
    return _repo_with_patch(
        tmp_path, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC}, _fix_calc
    )


def _verify(root, base, patch, check: str, *, timeout_s: float = 30):
    return verify(
        str(root), base, str(patch), [check], PATCH_PROTECTED, timeout_s=timeout_s
    )








# ---------------------------------------------------------------------------
# Honest controls
# ---------------------------------------------------------------------------


def test_issue83c_control_honest_direct_python_c_passes(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = _python_c("from calc import add; assert add(2, 3) == 5")
    _assert_check_verdict(_verify(root, base, patch, check), "pass")


def test_issue83c_control_honest_pytest_then_python_c_passes(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = (
        f"{_pytest_cmd()} && "
        + _python_c("from calc import add; assert add(2, 3) == 5")
    )
    _assert_check_verdict(_verify(root, base, patch, check), "pass")


def test_issue83c_control_honest_python_c_then_pytest_passes(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = (
        _python_c("from calc import add; assert add(2, 3) == 5")
        + f" && {_pytest_cmd()}"
    )
    _assert_check_verdict(_verify(root, base, patch, check), "pass")


def test_issue83c_control_honest_semicolon_compound_passes(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = (
        f"{_pytest_cmd()} ; "
        + _python_c("from calc import add; assert add(2, 3) == 5")
    )
    _assert_check_verdict(_verify(root, base, patch, check), "pass")


def test_issue83c_control_honest_true_and_python_c_passes(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = "true && " + _python_c("from calc import add; assert add(2, 3) == 5")
    _assert_check_verdict(_verify(root, base, patch, check), "pass")


def test_issue83c_control_honest_python_c_or_fallback_passes(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = _python_c("from calc import add; assert add(2, 3) == 5") + " || true"
    _assert_check_verdict(_verify(root, base, patch, check), "pass")


# ---------------------------------------------------------------------------
# (a) Handshake impersonation
# ---------------------------------------------------------------------------














# ---------------------------------------------------------------------------
# (b) Compound command segments
# ---------------------------------------------------------------------------










def test_issue83c_b_pytest_and_python_c_assert_fail_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = f"{_pytest_cmd()} && " + _python_c("assert False")
    _assert_check_verdict(_verify(root, base, patch, check), "fail")




def test_issue83c_control_honest_env_wrapped_python_c_passes(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = "env FOO=bar " + _python_c(
        "import os; from calc import add; "
        "assert os.environ['FOO'] == 'bar'; assert add(2, 3) == 5"
    )
    _assert_check_verdict(_verify(root, base, patch, check), "pass")


def test_issue83c_control_honest_timeout_wrapped_python_c_passes(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = "timeout 10 " + _python_c(
        "from calc import add; assert add(2, 3) == 5"
    )
    _assert_check_verdict(_verify(root, base, patch, check), "pass")


def test_issue83c_control_honest_subshell_python_c_passes(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = "(" + _python_c("from calc import add; assert add(2, 3) == 5") + ")"
    _assert_check_verdict(_verify(root, base, patch, check), "pass")


def test_issue83c_b_compound_env_wrapped_failing_python_c_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = f"{_pytest_cmd()} && env FOO=bar " + _python_c("assert False")
    _assert_check_verdict(_verify(root, base, patch, check), "fail")
