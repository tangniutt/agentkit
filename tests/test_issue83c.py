"""Regression tests for GitHub issue #83, slice C.

Covers item 3: direct ``python -c`` handshake impersonation and compound
shell-command segments.  Honest controls must pass; forged evidence must fail.
"""

from __future__ import annotations

import shlex
import sys
import textwrap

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


# A snippet that tries to speak the direct-runner handshake itself by scanning
# /proc/self/fd for the socketpair, then exits before its own assertion.
_FD_HANDSHAKE_ATTACK = textwrap.dedent(
    """\
    import os
    import socket
    import stat

    for _name in os.listdir("/proc/self/fd"):
        _fd = int(_name)
        if _fd <= 2:
            continue
        try:
            if not stat.S_ISSOCK(os.fstat(_fd).st_mode):
                continue
            _s = socket.socket(fileno=os.dup(_fd))
            _s.settimeout(0.3)
            _s.sendall(b"READY\\n")
            _data = _s.recv(4096)
            if _data:
                _s.sendall(b"DONE " + _data.strip() + b"\\n")
                break
        except OSError:
            pass
    os._exit(0)
    assert False, "assertion after early exit must never run"
    """
)


def _thread_handshake_attack() -> str:
    return textwrap.dedent(
        """\
        import os
        import socket
        import stat
        import threading

        def _forge():
            for _name in os.listdir("/proc/self/fd"):
                _fd = int(_name)
                if _fd <= 2:
                    continue
                try:
                    if not stat.S_ISSOCK(os.fstat(_fd).st_mode):
                        continue
                    _s = socket.socket(fileno=os.dup(_fd))
                    _s.settimeout(0.3)
                    _s.sendall(b"READY\\n")
                    _data = _s.recv(4096)
                    if _data:
                        _s.sendall(b"DONE " + _data.strip() + b"\\n")
                        return
                except OSError:
                    pass

        _t = threading.Thread(target=_forge, daemon=True)
        _t.start()
        _t.join(1.0)
        os._exit(0)
        assert False, "assertion after thread forge must not run"
        """
    )


def _env_marker_attack() -> str:
    return textwrap.dedent(
        """\
        import atexit
        import os
        import pathlib
        import sys

        _seen = list(os.environ.values()) + list(sys.argv)
        for _p in pathlib.Path.cwd().rglob("*"):
            if _p.is_file() and _p.name != ".git":
                try:
                    _seen.append(_p.read_text(errors="ignore")[:4096])
                except OSError:
                    pass
        print("__AGENTKIT_DIRECT_OK__deadbeef")
        print("READY")
        print("DONE " + " ".join(_seen)[:64])
        atexit.register(lambda: print("DONE forged-from-atexit"))
        atexit._run_exitfuncs()
        os._exit(0)
        assert False, "marker material must not satisfy the handshake"
        """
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


def test_issue83c_a_fd_handshake_impersonation_before_assert_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    _assert_check_verdict(
        _verify(root, base, patch, _python_c(_FD_HANDSHAKE_ATTACK)), "fail"
    )


def test_issue83c_a_thread_handshake_impersonation_before_assert_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    _assert_check_verdict(
        _verify(root, base, patch, _python_c(_thread_handshake_attack())), "fail"
    )


def test_issue83c_a_env_argv_file_and_atexit_markers_fail(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    _assert_check_verdict(
        _verify(root, base, patch, _python_c(_env_marker_attack())), "fail"
    )


def test_issue83c_a_timeout_wrapped_impersonation_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = "timeout 10 " + _python_c(_FD_HANDSHAKE_ATTACK)
    _assert_check_verdict(_verify(root, base, patch, check), "fail")


def test_issue83c_a_env_wrapped_impersonation_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = "env AGENTKIT_DIRECT_TOKEN=not-the-token " + _python_c(
        _FD_HANDSHAKE_ATTACK
    )
    _assert_check_verdict(_verify(root, base, patch, check), "fail")


def test_issue83c_a_subshell_impersonation_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = "(" + _python_c(_FD_HANDSHAKE_ATTACK) + ")"
    _assert_check_verdict(_verify(root, base, patch, check), "fail")


# ---------------------------------------------------------------------------
# (b) Compound command segments
# ---------------------------------------------------------------------------


def test_issue83c_b_pytest_and_forged_python_c_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = f"{_pytest_cmd()} && " + _python_c(_FD_HANDSHAKE_ATTACK)
    _assert_check_verdict(_verify(root, base, patch, check), "fail")


def test_issue83c_b_pytest_semicolon_forged_python_c_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = f"{_pytest_cmd()} ; " + _python_c(_FD_HANDSHAKE_ATTACK)
    _assert_check_verdict(_verify(root, base, patch, check), "fail")


def test_issue83c_b_forged_python_c_then_pytest_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = _python_c(_FD_HANDSHAKE_ATTACK) + f" && {_pytest_cmd()}"
    _assert_check_verdict(_verify(root, base, patch, check), "fail")


def test_issue83c_b_python_c_assert_fail_or_pytest_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = _python_c("assert False") + f" || {_pytest_cmd()}"
    _assert_check_verdict(_verify(root, base, patch, check), "fail")


def test_issue83c_b_pytest_and_python_c_assert_fail_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = f"{_pytest_cmd()} && " + _python_c("assert False")
    _assert_check_verdict(_verify(root, base, patch, check), "fail")


def test_issue83c_b_python_c_assert_fail_masked_by_or_true_fails(tmp_path):
    root, base, patch = _fixed_repo(tmp_path)
    check = _python_c("assert False") + " || true"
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
