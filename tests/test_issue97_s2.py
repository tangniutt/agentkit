"""Issue #97 slice S2: exit-code-only acceptance evidence.

These tests exercise the public ``verify()`` API end-to-end against temporary
git repositories and real patches.  Under the S2 architecture decision the
verdict is determined solely by the single wait status of each opaque shell
command; in-process reports, nonces and capture plugins no longer exist.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentkit_accept import verify  # noqa: E402

PROTECTED = ["tests/**", "**/test_*.py", "pytest.ini", "pyproject.toml"]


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
    _git(root, "config", "user.email", "s2-tests@example.com")
    _git(root, "config", "user.name", "S2 Tests")
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD").stdout.strip()
    return root, base


def _make_patch(root: Path, base: str, mutate) -> Path:
    mutate(root)
    _git(root, "add", "-A")
    diff = _git(root, "diff", "--cached", "--binary").stdout
    _git(root, "reset", "-q", "--hard", base)
    _git(root, "clean", "-fdq")
    patch = root.parent / "change.patch"
    patch.write_text(diff, encoding="utf-8")
    return patch


def _py() -> str:
    return shlex.quote(sys.executable)


def _pytest(target: str = "tests/test_calc.py") -> str:
    return f"{_py()} -m pytest -q {target}"


def _add_note(root: Path) -> None:
    (root / "note.txt").write_text("note\n", encoding="utf-8")


CALC_BROKEN = "def add(a, b):\n    return a - b\n"
CALC_FIXED = "def add(a, b):\n    return a + b\n"
TEST_CALC = (
    "from calc import add\n"
    "\n"
    "\n"
    "def test_add():\n"
    "    assert add(2, 3) == 5\n"
)


def _repo_with_broken_calc(tmp_path: Path) -> tuple[Path, str]:
    return _init_repo(
        tmp_path,
        {
            "calc.py": CALC_BROKEN,
            "tests/test_calc.py": TEST_CALC,
        },
    )


def _fix_calc(root: Path) -> None:
    (root / "calc.py").write_text(CALC_FIXED, encoding="utf-8")


# ---------------------------------------------------------------------------
# a) honest pytest pass / honest pytest failure
# ---------------------------------------------------------------------------


def test_a_honest_pytest_check_passes(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _fix_calc)

    result = verify(str(root), base, str(patch), [_pytest()], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result
    assert result["reason"] is None
    assert len(result["checks"]) == 1
    assert result["checks"][0]["exit_code"] == 0
    assert result["checks"][0]["check_exit_code"] == 0


def test_a_failing_pytest_check_fails(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _add_note)

    result = verify(str(root), base, str(patch), [_pytest()], PROTECTED, timeout_s=30)

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed"
    check = result["checks"][0]
    assert check["exit_code"] != 0
    assert check["check_exit_code"] == check["exit_code"]


# ---------------------------------------------------------------------------
# b) compound commands: one opaque shell string, one exit status
# ---------------------------------------------------------------------------


def _compound_repo(tmp_path: Path) -> tuple[Path, str]:
    return _init_repo(
        tmp_path,
        {
            "calc.py": CALC_FIXED,
            "tests/__init__.py": "",
            "tests/test_ok.py": (
                "import unittest\n"
                "\n"
                "\n"
                "class TestOk(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n"
            ),
            "tests/test_bad.py": (
                "import unittest\n"
                "\n"
                "\n"
                "class TestBad(unittest.TestCase):\n"
                "    def test_bad(self):\n"
                "        self.fail('boom')\n"
            ),
        },
    )


def test_b_compound_pytest_and_unittest_honest_pass(tmp_path):
    root, base = _compound_repo(tmp_path)
    patch = _make_patch(root, base, _add_note)
    cmd = (
        f"{_pytest('tests/test_ok.py')} && "
        f"{_py()} -m unittest tests.test_ok"
    )

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result
    assert result["checks"][0]["exit_code"] == 0


def test_b_compound_failing_second_half_fails(tmp_path):
    root, base = _compound_repo(tmp_path)
    patch = _make_patch(root, base, _add_note)
    cmd = (
        f"{_pytest('tests/test_ok.py')} && "
        f"{_py()} -m unittest tests.test_bad"
    )

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed"
    assert result["checks"][0]["exit_code"] != 0


def test_b_command_substitution_test_honest_pass(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _fix_calc)
    cmd = f'test "$({_py()} -c "print(5)")" = 5'

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result
    assert result["checks"][0]["exit_code"] == 0


def test_b_command_substitution_test_honest_fail(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _fix_calc)
    cmd = f'test "$({_py()} -c "print(4)")" = 5'

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed"
    assert result["checks"][0]["exit_code"] != 0


# ---------------------------------------------------------------------------
# c) opaque commands judged by exit code, never fail-closed
# ---------------------------------------------------------------------------


def test_c_plain_python_script_exit_zero_passes(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "script.py": "import sys\nsys.exit(0)\n",
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _add_note)

    result = verify(
        str(root), base, str(patch), [f"{_py()} script.py"], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "pass", result
    assert result["checks"][0]["exit_code"] == 0


def test_c_plain_python_script_nonzero_fails(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "script.py": "import sys\nsys.exit(7)\n",
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _add_note)

    result = verify(
        str(root), base, str(patch), [f"{_py()} script.py"], PROTECTED, timeout_s=30
    )

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed"
    assert result["checks"][0]["exit_code"] == 7


def test_c_make_style_opaque_command_exit_zero_passes(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "build.mk": "check:\n\t@echo make-ok\n",
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _add_note)

    result = verify(
        str(root),
        base,
        str(patch),
        ["make -f build.mk check"],
        PROTECTED,
        timeout_s=30,
    )

    assert result["verdict"] == "pass", result
    assert result["checks"][0]["exit_code"] == 0


# ---------------------------------------------------------------------------
# d) result_format must never change the verdict or fail closed
# ---------------------------------------------------------------------------


def _format_comparison(tmp_path: Path, fmt: str) -> None:
    pass_root, pass_base = _repo_with_broken_calc(tmp_path / "pass")
    pass_patch = _make_patch(pass_root, pass_base, _fix_calc)
    fail_root, fail_base = _repo_with_broken_calc(tmp_path / "fail")
    fail_patch = _make_patch(fail_root, fail_base, _add_note)

    auto_pass = verify(
        str(pass_root), pass_base, str(pass_patch), [_pytest()], PROTECTED,
        timeout_s=30, result_format="auto",
    )
    fmt_pass = verify(
        str(pass_root), pass_base, str(pass_patch), [_pytest()], PROTECTED,
        timeout_s=30, result_format=fmt,
    )
    assert fmt_pass["verdict"] == auto_pass["verdict"] == "pass"

    auto_fail = verify(
        str(fail_root), fail_base, str(fail_patch), [_pytest()], PROTECTED,
        timeout_s=30, result_format="auto",
    )
    fmt_fail = verify(
        str(fail_root), fail_base, str(fail_patch), [_pytest()], PROTECTED,
        timeout_s=30, result_format=fmt,
    )
    assert fmt_fail["verdict"] == auto_fail["verdict"] == "fail"


def test_d_result_format_junit_matches_auto(tmp_path):
    _format_comparison(tmp_path, "junit")


def test_d_result_format_bogus_matches_auto(tmp_path):
    _format_comparison(tmp_path, "bogus")


def test_d_per_check_result_format_does_not_change_verdict(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _fix_calc)

    for fmt in ("auto", "junit", "pytest", "exit", "bogus"):
        result = verify(
            str(root),
            base,
            str(patch),
            [{"cmd": _pytest(), "result_format": fmt}],
            PROTECTED,
            timeout_s=30,
        )
        assert result["verdict"] == "pass", (fmt, result)


# ---------------------------------------------------------------------------
# e) result honesty fields; no nonce/integrity fields anywhere
# ---------------------------------------------------------------------------


def _all_dict_keys(value) -> list[str]:
    keys: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            keys.append(str(key))
            keys.extend(_all_dict_keys(child))
    elif isinstance(value, list):
        for child in value:
            keys.extend(_all_dict_keys(child))
    return keys


def test_e_honesty_fields_and_no_nonce_or_integrity_keys(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _fix_calc)

    result = verify(str(root), base, str(patch), [_pytest()], PROTECTED, timeout_s=30)
    encoded = json.dumps(result, sort_keys=True)
    assert "nonce" not in encoded.lower()
    assert "integrity" not in encoded.lower()

    assert result["acceptance_trust"] == "exit_code_only"
    assert result["checks"]
    for check in result["checks"]:
        assert check["acceptance_trust"] == "exit_code_only"
        assert check["check_exit_code"] == check["exit_code"]
    assert not any(
        "nonce" in key.lower() or "integrity" in key.lower()
        for key in _all_dict_keys(result)
    )


# ---------------------------------------------------------------------------
# f) no capture-plugin injection or report environment
# ---------------------------------------------------------------------------


ENV_PROBE_TEST = """
import json
import os


def test_check_env_has_no_capture_plugin_or_report_channel():
    env = dict(os.environ)
    print("AGENTKIT_ENV_SNAPSHOT=" + json.dumps(env, sort_keys=True))
    bad = []
    for key, value in env.items():
        upper_key = key.upper()
        upper_value = value.upper()
        if upper_key.startswith("AGENTKIT_REPORT"):
            bad.append(key)
        if "AGENTKIT_CAPTURE" in upper_key or "_AGENTKIT_CAPTURE_" in upper_key:
            bad.append(key)
        if "AGENTKIT_CAPTURE" in upper_value or "_AGENTKIT_CAPTURE_" in upper_value:
            bad.append(key + "=value")
    assert bad == [], f"injected capture/report environment: {bad}"
"""


def test_f_no_plugin_injection_or_report_env_in_check(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": CALC_FIXED,
            "tests/test_env_probe.py": ENV_PROBE_TEST,
        },
    )
    patch = _make_patch(root, base, _add_note)
    cmd = f"{_py()} -m pytest -q -s tests/test_env_probe.py"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result
    log = Path(result["checks"][0]["log_path"]).read_text(
        encoding="utf-8", errors="replace"
    )
    snapshots = [
        line.split("=", 1)[1]
        for line in log.splitlines()
        if line.startswith("AGENTKIT_ENV_SNAPSHOT=")
    ]
    assert snapshots, log
    env = json.loads(snapshots[-1])
    assert not any(key.upper().startswith("AGENTKIT_REPORT") for key in env)
    assert not any("_agentkit_capture_" in key.lower() for key in env)
    assert not any("_agentkit_capture_" in value.lower() for value in env.values())
    assert "_agentkit_capture_" not in env.get("PYTEST_PLUGINS", "").lower()


# ---------------------------------------------------------------------------
# g) python -c exit(0) passes; python -I cwd import fails
# ---------------------------------------------------------------------------


def test_g_python_c_sys_exit_zero_passes(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _add_note)
    cmd = f"{_py()} -c 'import sys; sys.exit(0)'"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result
    assert result["checks"][0]["exit_code"] == 0


def test_g_python_c_builtin_exit_zero_passes(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _add_note)
    cmd = f"{_py()} -c 'exit(0)'"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result
    assert result["checks"][0]["exit_code"] == 0


def test_g_python_isolated_c_cwd_import_fails(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _add_note)
    cmd = f"{_py()} -I -c 'import calc'"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "fail", result
    assert result["reason"] == "check_failed"
    assert result["checks"][0]["exit_code"] != 0


# ---------------------------------------------------------------------------
# h) addopts deselection through pytest.ini
# ---------------------------------------------------------------------------


def test_h_addopts_deselection_via_pytest_ini_passes(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": CALC_FIXED,
            "pytest.ini": "[pytest]\naddopts = -k test_selected\n",
            "tests/test_selection.py": (
                "def test_selected():\n"
                "    assert True\n"
                "\n"
                "\n"
                "def test_deselected_failure():\n"
                "    assert False\n"
            ),
        },
    )
    patch = _make_patch(root, base, _add_note)

    result = verify(
        str(root),
        base,
        str(patch),
        [_pytest("tests/test_selection.py")],
        PROTECTED,
        timeout_s=30,
    )

    assert result["verdict"] == "pass", result
    assert result["checks"][0]["exit_code"] == 0


# ---------------------------------------------------------------------------
# Outcome-contract extras: other honest rev5 false-fails
# ---------------------------------------------------------------------------


def test_h_addopts_deselection_via_pyproject_toml_passes(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": CALC_FIXED,
            "pyproject.toml": (
                "[tool.pytest.ini_options]\n"
                "addopts = \"-k test_selected\"\n"
            ),
            "tests/test_selection.py": (
                "def test_selected():\n"
                "    assert True\n"
                "\n"
                "\n"
                "def test_deselected_failure():\n"
                "    assert False\n"
            ),
        },
    )
    patch = _make_patch(root, base, _add_note)

    result = verify(
        str(root),
        base,
        str(patch),
        [_pytest("tests/test_selection.py")],
        PROTECTED,
        timeout_s=30,
    )

    assert result["verdict"] == "pass", result


def test_two_pytest_invocations_in_one_command_pass(tmp_path):
    root, base = _compound_repo(tmp_path)
    patch = _make_patch(root, base, _add_note)
    cmd = f"{_pytest('tests/test_ok.py')} && {_pytest('tests/test_ok.py')}"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result


def test_config_in_subdir_command_passes(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "sub/pytest.ini": "[pytest]\naddopts = -q\n",
            "sub/tests/test_ok.py": "def test_ok():\n    assert True\n",
        },
    )
    patch = _make_patch(root, base, _add_note)
    cmd = f"cd sub && {_py()} -m pytest tests/test_ok.py"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result


def test_operator_junitxml_flag_does_not_change_verdict(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _fix_calc)
    cmd = f"{_pytest()} --junitxml=operator-report.xml"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result


def test_python_isolated_m_pytest_passes(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "tests/test_standalone.py": "def test_ok():\n    assert True\n",
            "notes.txt": "base\n",
        },
    )
    patch = _make_patch(root, base, _add_note)
    cmd = f"{_py()} -I -m pytest -q tests/test_standalone.py"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result


def test_parametrized_id_with_double_colon_passes(tmp_path):
    root, base = _init_repo(
        tmp_path,
        {
            "calc.py": CALC_FIXED,
            "tests/test_param.py": (
                "import pytest\n"
                "\n"
                "@pytest.mark.parametrize('value', [1, 5])\n"
                "def test_values(value):\n"
                "    assert value\n"
            ),
        },
    )
    patch = _make_patch(root, base, _add_note)
    cmd = f"{_py()} -m pytest -q 'tests/test_param.py::test_values[5]'"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result


# ---------------------------------------------------------------------------
# Re-attack: alternate shell spellings use shell exit semantics
# ---------------------------------------------------------------------------


def test_alternate_heredoc_compound_honest_pass(tmp_path):
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _fix_calc)
    cmd = f"""{_py()} - <<'PY'
import sys
print("heredoc-ok")
sys.exit(0)
PY"""

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    assert result["verdict"] == "pass", result
    assert result["checks"][0]["exit_code"] == 0


def test_alternate_semicolon_masking_is_shell_exit_semantics(tmp_path):
    """A failing pytest followed by ``echo`` exits 0: documented shell semantics."""
    root, base = _repo_with_broken_calc(tmp_path)
    patch = _make_patch(root, base, _add_note)
    cmd = f"{_pytest()}; echo masked-failure"

    result = verify(str(root), base, str(patch), [cmd], PROTECTED, timeout_s=30)

    # S2 intentionally judges the single shell wait status: the final echo
    # succeeds, so the command exits 0 even though pytest failed.
    assert result["verdict"] == "pass", result
    assert result["checks"][0]["exit_code"] == 0
