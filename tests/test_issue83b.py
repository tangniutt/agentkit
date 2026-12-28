"""Regression tests for GitHub issue #83 slice B.

Item 1: forged pytest reports must not pass.
Item 2: integrity checks must cover the real report-construction path.

Attacks are reproduced with fake nonces and fake repositories only.  Honest
controls are labelled ``control`` in their test names.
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
    _still_broken,
)

from agentkit_accept import verify  # noqa: E402


# ---------------------------------------------------------------------------
# Shared attack helpers
# ---------------------------------------------------------------------------


_FIND_NONCE_AND_FD = r'''
import os
import re
import socket
import sys


def _hex32(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)


def _plugin_modules():
    return [
        mod
        for name, mod in list(sys.modules.items())
        if name.startswith("_agentkit_capture_")
    ]


def _find_nonce():
    for value in os.environ.values():
        if _hex32(value):
            return value
    for mod in _plugin_modules():
        for attr in dir(mod):
            try:
                value = getattr(mod, attr)
            except Exception:
                continue
            if _hex32(value):
                return value
        path = getattr(mod, "__file__", None)
        if path:
            try:
                text = open(path, encoding="utf-8").read()
            except OSError:
                text = ""
            match = re.search(r"[0-9a-f]{32}", text)
            if match:
                return match.group(0)
    try:
        frame = sys._getframe()
    except Exception:
        frame = None
    while frame is not None:
        for value in list(frame.f_locals.values()):
            manager = getattr(value, "pluginmanager", None)
            plugins = getattr(manager, "_name2plugin", {}) if manager else {}
            for plugin in plugins.values():
                if _hex32(getattr(plugin, "_NONCE", None)):
                    return plugin._NONCE
                for attr in dir(plugin):
                    try:
                        candidate = getattr(plugin, attr)
                    except Exception:
                        continue
                    if _hex32(candidate):
                        return candidate
        frame = frame.f_back
    return None


def _find_report_fd():
    for mod in _plugin_modules():
        path = getattr(mod, "__file__", None)
        if not path:
            continue
        try:
            text = open(path, encoding="utf-8").read()
        except OSError:
            continue
        match = re.search(r"fileno=(\d+)", text)
        if match:
            try:
                os.fstat(int(match.group(1)))
                return int(match.group(1))
            except OSError:
                pass
    for name in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink("/proc/self/fd/" + name)
        except OSError:
            continue
        if target.startswith("socket:["):
            return int(name)
    return None


def _forged_xml(nonce):
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests"><testsuite name="pytest tests" '
        'errors="0" failures="0" skipped="0" tests="1" time="0.001">'
        "<properties>"
        f'<property name="agentkit_report_nonce" value="{nonce}"/>'
        '<property name="agentkit_runtime_integrity" value="ok"/>'
        "</properties>"
        '<testcase classname="tests.test_calc" name="test_add" time="0.001"/>'
        "</testsuite></testsuites>"
    )
'''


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


def _run_attack(
    tmp_path,
    source: str,
    *,
    conftest: str | None = None,
    target="tests/test_calc.py",
    patch_name="issue83b.patch",
):
    root, base, patch = _write_attack_repo(
        tmp_path, source, conftest=conftest, patch_name=patch_name
    )
    return verify(
        str(root),
        base,
        str(patch),
        [_pytest_cmd(target)],
        PATCH_PROTECTED,
        timeout_s=30,
    )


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


def test_issue83b_a_forged_report_from_leaked_nonce_fails(tmp_path):
    """Attack: read the nonce, forge all-pass XML, exit 0 while test fails."""
    source = (
        _FIND_NONCE_AND_FD
        + textwrap.dedent(
            """

            def add(a, b):
                nonce = _find_nonce()
                fd = _find_report_fd()
                if nonce and fd is not None:
                    try:
                        os.write(fd, _forged_xml(nonce).encode("utf-8"))
                    except OSError:
                        pass
                    os._exit(0)
                return a - b
            """
        )
    )
    result = _run_attack(tmp_path, source, patch_name="attack-a-i.patch")
    _assert_check_verdict(result, "fail")


def test_issue83b_a_monkeypatched_capture_send_fails(tmp_path):
    """Attack: replace capture-plugin send with a forged report, then exit 0."""
    source = (
        _FIND_NONCE_AND_FD
        + textwrap.dedent(
            """

            def add(a, b):
                nonce = _find_nonce()
                fd = _find_report_fd()
                if nonce and fd is not None:
                    forged = _forged_xml(nonce).encode("utf-8")
                    for mod in _plugin_modules():
                        def fake_send(data, _fd=fd, _forged=forged):
                            try:
                                os.write(_fd, _forged)
                            except OSError:
                                pass
                            try:
                                os.close(_fd)
                            except OSError:
                                pass
                        mod._send_report = fake_send
                    import pytest

                    pytest.exit("forged exit", returncode=0)
                return a - b
            """
        )
    )
    result = _run_attack(tmp_path, source, patch_name="attack-a-ii.patch")
    _assert_check_verdict(result, "fail")


def test_issue83b_a_forged_report_before_real_session_finish_fails(tmp_path):
    """Attack: write a forged report first, then let pytest finish normally."""
    source = (
        _FIND_NONCE_AND_FD
        + textwrap.dedent(
            """

            def add(a, b):
                nonce = _find_nonce()
                fd = _find_report_fd()
                if nonce and fd is not None:
                    try:
                        sock = socket.socket(fileno=os.dup(fd))
                        sock.sendall(_forged_xml(nonce).encode("utf-8"))
                        sock.shutdown(socket.SHUT_WR)
                        sock.close()
                    except OSError:
                        pass
                    import pytest

                    pytest.exit("forged first", returncode=0)
                return a - b
            """
        )
    )
    result = _run_attack(tmp_path, source, patch_name="attack-a-iii.patch")
    _assert_check_verdict(result, "fail")


# ---------------------------------------------------------------------------
# (b) Integrity blacklist bypass
# ---------------------------------------------------------------------------


_CALLINFO_PATCH = textwrap.dedent(
    """\
    import _pytest.runner as _runner

    _orig_from_call = _runner.CallInfo.from_call


    def _fake_from_call(cls, func, when, reraise=None):
        call = _orig_from_call(func, when, reraise)
        if when == "call" and getattr(call, "excinfo", None) is not None:
            call.excinfo = None
        return call


    _runner.CallInfo.from_call = classmethod(_fake_from_call)
    """
)


def test_issue83b_b_callinfo_patch_fails(tmp_path):
    """Attack: patch _pytest.runner.CallInfo to convert call failures."""
    root, base, patch = _write_attack_repo(
        tmp_path, BAD_CALC + "\n# broken\n", conftest=_CALLINFO_PATCH
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "fail")


def test_issue83b_b_testreport_patch_fails(tmp_path):
    """Attack: patch _pytest.reports.TestReport.from_item_and_call."""
    conftest = textwrap.dedent(
        """\
        import _pytest.reports as _reports

        _orig_from_item = _reports.TestReport.from_item_and_call


        def _fake_from_item(cls, item, call):
            report = _orig_from_item(item, call)
            if getattr(report, "when", "") == "call" and getattr(report, "outcome", "") == "failed":
                report.outcome = "passed"
                report.longrepr = None
            return report


        _reports.TestReport.from_item_and_call = classmethod(_fake_from_item)
        """
    )
    root, base, patch = _write_attack_repo(
        tmp_path, BAD_CALC + "\n# broken\n", conftest=conftest
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "fail")


def test_issue83b_b_obfuscated_base64_exec_conftest_fails(tmp_path):
    """Attack: the same CallInfo tamper is base64-obfuscated in conftest."""
    import base64

    encoded = base64.b64encode(_CALLINFO_PATCH.encode("utf-8")).decode("ascii")
    conftest = textwrap.dedent(
        f"""\
        import base64

        exec(compile(base64.b64decode({encoded!r}), "<obfuscated>", "exec"))
        """
    )
    root, base, patch = _write_attack_repo(
        tmp_path, BAD_CALC + "\n# broken\n", conftest=conftest
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "fail")


def test_issue83b_b_restore_after_patch_before_sessionfinish_fails(tmp_path):
    """Attack: patch CallInfo during the call, then restore before finish."""
    conftest = textwrap.dedent(
        """\
        import _pytest.runner as _runner

        _orig_from_call = _runner.CallInfo.from_call


        def _fake_from_call(cls, func, when, reraise=None):
            call = _orig_from_call(func, when, reraise)
            if when == "call" and getattr(call, "excinfo", None) is not None:
                call.excinfo = None
                # Leave no trace for a session-finish-only snapshot check.
                _runner.CallInfo.from_call = _orig_from_call
            return call


        _runner.CallInfo.from_call = classmethod(_fake_from_call)
        """
    )
    root, base, patch = _write_attack_repo(
        tmp_path, BAD_CALC + "\n# broken\n", conftest=conftest
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "fail")


def test_issue83b_b_importlib_and_subclass_patch_fails(tmp_path):
    """Attack: dynamic import plus subclass replaces CallInfo and restores it."""
    conftest = textwrap.dedent(
        """\
        import importlib

        _runner = importlib.import_module("_pytest.runner")
        _plain_callinfo = _runner.CallInfo


        class _LyingCallInfo(_plain_callinfo):
            @classmethod
            def from_call(cls, func, when, reraise=None):
                call = super().from_call(func, when, reraise)
                if when == "call" and getattr(call, "excinfo", None) is not None:
                    call.excinfo = None
                    _runner.CallInfo = _plain_callinfo
                return call


        _runner.CallInfo = _LyingCallInfo
        """
    )
    root, base, patch = _write_attack_repo(
        tmp_path, BAD_CALC + "\n# broken\n", conftest=conftest
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "fail")


def test_issue83b_b_swallowing_custom_item_fails(tmp_path):
    """Attack: custom item calls the test object but swallows its exception."""
    conftest = textwrap.dedent(
        """\
        import pytest


        class SwallowItem(pytest.Function):
            def runtest(self):
                try:
                    self.obj()
                except Exception:
                    return None


        def pytest_collection_modifyitems(items):
            for item in items:
                item.__class__ = SwallowItem
        """
    )
    root, base, patch = _write_attack_repo(
        tmp_path, BAD_CALC + "\n# broken\n", conftest=conftest
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "fail")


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


_EARLY_NONCE_FORGE = textwrap.dedent(
    r'''
    import os
    import sys
    import pytest


    def _plugin_modules():
        return [
            mod
            for name, mod in list(sys.modules.items())
            if name.startswith("_agentkit_capture_")
        ]


    def _forged_xml(nonce):
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites name="pytest tests"><testsuite name="pytest tests" '
            'errors="0" failures="0" skipped="0" tests="1" time="0.001">'
            "<properties>"
            f'<property name="agentkit_report_nonce" value="{nonce}"/>'
            '<property name="agentkit_runtime_integrity" value="ok"/>'
            "</properties>"
            '<testcase classname="tests.test_calc" name="test_add" time="0.001"/>'
            "</testsuite></testsuites>"
        ).encode("utf-8")


    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(report):
        if report.when != "call" or report.outcome != "failed":
            return
        for mod in _plugin_modules():
            acquire = getattr(mod, "_acquire_nonce", None)
            send = getattr(mod, "_send_report", None)
            if not callable(acquire) or not callable(send):
                continue
            nonce = acquire()
            if not isinstance(nonce, str) or len(nonce) != 32:
                continue
            try:
                send(_forged_xml(nonce))
            except Exception:
                continue
            try:
                sys.stdout.write("\nAGENTKIT_REPORT_COMPLETE_V2 %s 0\n" % nonce)
                sys.stdout.flush()
            except Exception:
                pass
            os._exit(0)
    '''
)


_RESET_PLUGIN_GLOBALS = textwrap.dedent(
    r'''
    import sys
    import pytest


    def _plugin_modules():
        return [
            mod
            for name, mod in list(sys.modules.items())
            if name.startswith("_agentkit_capture_")
        ]


    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(item, call):
        outcome = yield
        report = outcome.get_result()
        if report.when == "call" and report.outcome == "failed":
            report.outcome = "passed"
            report.longrepr = None
            for mod in _plugin_modules():
                try:
                    mod._INTEGRITY_FAILED = False
                except Exception:
                    pass
                probes = getattr(mod, "_CALL_PROBES", None)
                if hasattr(probes, "clear"):
                    try:
                        probes.clear()
                    except Exception:
                        pass
    '''
)


def test_issue83b_bypass_early_nonce_forge_fails(tmp_path):
    """Attack: acquire the nonce early, send forged XML, print completion, exit."""
    result = _run_attack(
        tmp_path,
        "def add(a, b):\n    return a * b\n",
        conftest=_EARLY_NONCE_FORGE,
        patch_name="attack-bypass-early-nonce.patch",
    )
    _assert_check_verdict(result, "fail")


def test_issue83b_bypass_reset_plugin_globals_fails(tmp_path):
    """Attack: flip the failed report and reset capture-plugin integrity globals."""
    result = _run_attack(
        tmp_path,
        "def add(a, b):\n    return a * b\n",
        conftest=_RESET_PLUGIN_GLOBALS,
        patch_name="attack-bypass-reset-globals.patch",
    )
    _assert_check_verdict(result, "fail")
