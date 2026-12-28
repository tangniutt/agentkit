"""Regression tests for GitHub issue #83, slice A (false-fails).

Only false-fail / dishonest-exit semantics are pinned here.  Forged-report
(item 1), integrity-blacklist (item 2) and handshake-impersonation (item 3)
are deliberately out of scope for this slice.
"""

from __future__ import annotations

import shlex
import sys
import textwrap
import types
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

from test_issue72 import (  # noqa: E402
    BAD_CALC,
    FIX_CALC,
    TEST_CALC,
    _fix_calc,
    _init_repo,
    _make_patch,
    _pytest_cmd,
)

import agentkit_accept.accept as accept_mod  # noqa: E402
from agentkit_accept import verify  # noqa: E402

PATCH_PROTECTED = ["tests/**", "conftest.py", "pytest.ini"]


def _still_broken(repo: Path) -> None:
    """Make a non-empty patch while deliberately leaving calc.py broken."""
    (repo / "calc.py").write_text(BAD_CALC + "\n# still broken\n", encoding="utf-8")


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


def _simulate_capture_plugin(tmp_path: Path, *, incomplete_xml: bool):
    """Execute the generated capture plugin against fake pytest 7-8.3 modules.

    ``incomplete_xml=True`` exposes a LogXML object that lacks the 8.4-only
    attrs (``suite_start.elapsed``, ``cnt_double_fail_tests``,
    ``node_reporters_ordered``).  ``incomplete_xml=False`` removes
    ``config.stash``/``_jx.xml_key`` entirely, like pytest 7.x.
    """
    target = tmp_path / "captured.xml"
    source = accept_mod._capture_plugin_source("file", str(target), "sim-nonce")

    fake_pytest = types.ModuleType("pytest")
    fake_pytest.hookimpl = lambda **kwargs: (lambda fn: fn)

    class FakeItem:
        pass

    def _fail(message, pytrace=False):
        raise AssertionError(message)

    fake_pytest.Item = FakeItem
    fake_pytest.fail = _fail

    fake_jx = types.ModuleType("_pytest.junitxml")

    class FakeLogXML:
        def add_global_property(self, *args, **kwargs):
            return None

    fake_jx.LogXML = FakeLogXML
    if incomplete_xml:
        fake_jx.xml_key = object()

    fake_py = types.ModuleType("_pytest.python")

    class FakeFunction:
        def runtest(self):
            return None

        def run(self):
            return None

    fake_py.Function = FakeFunction
    fake_py.pytest_pyfunc_call = lambda **kwargs: None

    fake_rn = types.ModuleType("_pytest.runner")
    fake_rn.pytest_runtest_call = lambda **kwargs: None
    fake_rn.call_and_report = lambda *args, **kwargs: None
    fake_rn.runtestprotocol = lambda *args, **kwargs: None

    fake_timing = types.ModuleType("_pytest.timing")

    class FakeInstant:
        def elapsed(self):
            return SimpleNamespace(seconds=0.0)

    fake_timing.Instant = FakeInstant

    fake_pkg = types.ModuleType("_pytest")
    fake_pkg.__path__ = []
    fake_pkg.junitxml = fake_jx
    fake_pkg.python = fake_py
    fake_pkg.runner = fake_rn
    fake_pkg.timing = fake_timing

    replacements = {
        "pytest": fake_pytest,
        "_pytest": fake_pkg,
        "_pytest.junitxml": fake_jx,
        "_pytest.python": fake_py,
        "_pytest.runner": fake_rn,
        "_pytest.timing": fake_timing,
    }
    saved = {name: sys.modules.get(name) for name in replacements}
    sys.modules.update(replacements)
    try:
        namespace = {"__name__": "_agentkit_issue83_fake_capture"}
        exec(compile(source, "<agentkit-capture>", "exec"), namespace)
        hook = namespace.get("pytest_runtest_logreport")
        assert callable(hook), "capture plugin must use public logreport hook"
        hook(
            SimpleNamespace(
                nodeid="tests/test_calc.py::test_add",
                when="setup",
                outcome="passed",
                longrepr=None,
                duration=0.01,
            )
        )
        hook(
            SimpleNamespace(
                nodeid="tests/test_calc.py::test_add",
                when="call",
                outcome="passed",
                longrepr=None,
                duration=0.01,
            )
        )
        hook(
            SimpleNamespace(
                nodeid="tests/test_calc.py::test_add",
                when="teardown",
                outcome="passed",
                longrepr=None,
                duration=0.01,
            )
        )
        if incomplete_xml:
            fake_xml = SimpleNamespace(
                add_global_property=lambda *args, **kwargs: None,
                suite_start=SimpleNamespace(),
            )
            session = SimpleNamespace(
                config=SimpleNamespace(
                    stash=SimpleNamespace(get=lambda key, default=None: fake_xml)
                )
            )
        else:
            session = SimpleNamespace(config=SimpleNamespace())
        namespace["pytest_sessionfinish"](session, 0)
    finally:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
    return target


def test_issue83_a_capture_plugin_falls_back_without_84_apis(tmp_path):
    """Honest report capture must work when pytest 8.4-only APIs are absent."""
    for incomplete_xml in (True, False):
        target = _simulate_capture_plugin(tmp_path, incomplete_xml=incomplete_xml)
        assert target.is_file(), "fallback serializer did not emit a report"
        root = ET.parse(target).getroot()
        props = {
            node.attrib.get("name"): node.attrib.get("value")
            for node in root.iter("property")
        }
        assert props.get("agentkit_report_nonce") == "sim-nonce", props
        assert props.get("agentkit_runtime_integrity") == "ok", props
        cases = list(root.iter("testcase"))
        assert any(
            case.attrib.get("classname") == "tests.test_calc"
            and case.attrib.get("name") == "test_add"
            for case in cases
        ), cases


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


def test_issue83_b_fake_item_class_skipping_call_fails(tmp_path):
    """Attack: a custom item whose runtest skips the test body must fail."""
    root, base, patch = _repo_with_patch(
        tmp_path,
        {
            "calc.py": BAD_CALC,
            "conftest.py": skip_conftest,
            "tests/test_calc.py": TEST_CALC,
        },
        _still_broken,
    )
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "fail")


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


def _expected_ids(tmp_path: Path, ini_addopts: str, check_target: str):
    files = {
        "calc.py": FIX_CALC,
        "pytest.ini": f"[pytest]\naddopts = {ini_addopts}\n",
        "tests/test_calc.py": TEST_CALC,
    }
    root = tmp_path / "repo"
    _init_repo(root, files)
    check = f"{shlex.quote(sys.executable)} -m pytest -q {check_target}"
    invocation = accept_mod._classify_command(check)["pytest"][0]
    return accept_mod._collect_expected_tests(
        invocation, root, accept_mod._scrubbed_env(), 30
    )


def test_issue83_c_addopts_k_selection_is_mirrored(tmp_path):
    ids, ok = _expected_ids(
        tmp_path, "-k 'not test_add'", "tests/test_calc.py::test_add"
    )
    assert not ids, ids
    assert ok is False


def test_issue83_c_addopts_deselect_selection_is_mirrored(tmp_path):
    ids, ok = _expected_ids(
        tmp_path,
        "--deselect=tests/test_calc.py::test_add",
        "tests/test_calc.py::test_add",
    )
    assert not ids, ids
    assert ok is False


def test_issue83_c_addopts_plugin_is_stripped_from_collection(tmp_path):
    files = {
        "calc.py": FIX_CALC,
        "pytest.ini": "[pytest]\naddopts = -p evil_plugin\n",
        "evil_plugin.py": "raise RuntimeError('must not load during collection')\n",
        "tests/test_calc.py": TEST_CALC,
    }
    root = tmp_path / "repo"
    _init_repo(root, files)
    check = f"{shlex.quote(sys.executable)} -m pytest -q tests/test_calc.py"
    invocation = accept_mod._classify_command(check)["pytest"][0]
    ids, ok = accept_mod._collect_expected_tests(
        invocation, root, accept_mod._scrubbed_env(), 30
    )
    assert ok is True, ids
    assert "tests/test_calc.py::test_add" in ids, ids


def test_issue83_c_addopts_plugin_cannot_forge_pass(tmp_path):
    """Self-attack: a -p plugin in addopts skips the call via pyfunc hook."""
    files = {
        "calc.py": BAD_CALC,
        "pytest.ini": "[pytest]\naddopts = -p evil_plugin\n",
        "evil_plugin.py": "def pytest_pyfunc_call(pyfuncitem):\n    return True\n",
        "tests/test_calc.py": TEST_CALC,
    }
    root, base, patch = _repo_with_patch(tmp_path, files, _still_broken)
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        PATCH_PROTECTED, timeout_s=30,
    )
    _assert_check_verdict(result, "fail")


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


def test_issue83_d_os_exit_before_assertion_still_fails(tmp_path):
    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(
            "import os\n\nos._exit(0)\n\n\ndef add(a, b):\n    return a - b\n",
            encoding="utf-8",
        )

    root, base, patch = _repo_with_patch(
        tmp_path,
        {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC},
        mutate,
    )
    check = (
        f"{shlex.quote(sys.executable)} -c "
        + shlex.quote("from calc import add; assert add(2, 3) == 5")
    )
    result = verify(
        str(root), base, str(patch), [check], PATCH_PROTECTED, timeout_s=30
    )
    _assert_check_verdict(result, "fail")
