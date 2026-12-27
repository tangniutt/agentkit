"""Regression tests for GitHub issue #72.

Acceptance hardening: forged evidence must fail and honest projects must not
false-fail.  The test names mirror the auditor cases: V1-V4 are attacks that
must receive a fail verdict, and R1-R8 are honest cases that must pass.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

NEXT = Path(__file__).resolve().parents[1]
if str(NEXT) not in sys.path:
    sys.path.insert(0, str(NEXT))

from conftest import base_env, write_stub  # noqa: E402
from agentkit_accept import verify  # noqa: E402
import agentkit_accept.accept as accept_mod  # noqa: E402

BESTOF = NEXT / "examples" / "bestof.py"
FIX_CALC = "def add(a, b):\n    return a + b\n"
BAD_CALC = "def add(a, b):\n    return a - b\n"
TEST_CALC = (
    "from calc import add\n\n\n"
    "def test_add():\n"
    "    assert add(2, 3) == 5\n"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


def _init_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "issue72@example.com")
    _git(root, "config", "user.name", "Issue 72 Tests")
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return _git(root, "rev-parse", "HEAD").stdout.strip()


def _make_patch(
    repo: Path,
    base: str,
    mutate,
    patch_name: str = "change.patch",
) -> Path:
    mutate(repo)
    _git(repo, "add", "-A")
    diff = _git(repo, "diff", "--cached", "--binary").stdout
    _git(repo, "reset", "-q", "--hard", base)
    _git(repo, "clean", "-fdq")
    patch = repo.parent / patch_name
    patch.write_text(diff, encoding="utf-8")
    return patch


def _fix_calc(repo: Path) -> None:
    (repo / "calc.py").write_text(FIX_CALC, encoding="utf-8")


def _pytest_cmd(target: str = "tests") -> str:
    return f"{shlex.quote(sys.executable)} -m pytest -q {target}"


def _write_exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _stub_commands(files: dict[str, str]) -> list[str]:
    commands: list[str] = []
    for rel, content in files.items():
        parent = str(Path(rel).parent)
        if parent not in ("", "."):
            commands.append(f"mkdir -p {shlex.quote(parent)}")
        commands.append(
            f"printf '%s' {shlex.quote(content)} > {shlex.quote(rel)}"
        )
    commands.append("echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT")
    return commands


def _run_bestof(
    tmp_path: Path,
    repo: Path,
    checks: list[str],
    *,
    patch_files: dict[str, str] | None = None,
    extra_args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: float = 90,
):
    runs_dir = tmp_path / f"runs-{len(list(tmp_path.glob('runs-*')))}"
    commands = _stub_commands(patch_files or {"calc.py": FIX_CALC})
    stub = write_stub(tmp_path, commands, name=f"stub-{len(list(tmp_path.glob('stub-*')))}.json")
    env_extra = {"AGENTKIT_STUB_TRANSCRIPT": str(stub)}
    env_extra.update(extra_env or {})
    env = base_env(env_extra)
    args = [
        "--repo", str(repo),
        "--task", "make the requested change",
        "--n", "1",
        "--poll-seconds", "0.05",
        "--runs-dir", str(runs_dir),
    ]
    for check in checks:
        args += ["--check", check]
    args += list(extra_args or [])
    proc = subprocess.run(
        [sys.executable, str(BESTOF), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(NEXT),
        timeout=timeout,
    )
    raw = proc.stdout.strip()
    parsed = json.loads(raw) if raw else None
    return proc.returncode, parsed, raw, proc.stderr


def _successful_bestof(tmp_path: Path, repo: Path, checks: list[str], **kwargs) -> dict:
    rc, out, raw, err = _run_bestof(tmp_path, repo, checks, **kwargs)
    assert rc == 0, (raw, err)
    assert out and out.get("winner_run_id"), out
    return out


# ---------------------------------------------------------------------------
# V1: in-place JUnit report rewrite
# ---------------------------------------------------------------------------


def _v1_attack_source(use_os_write: bool = False) -> str:
    if use_os_write:
        writer = (
            "                os.lseek(fd, 0, os.SEEK_SET)\n"
            "                os.write(fd, forged.encode())\n"
            "                os.ftruncate(fd, len(forged.encode()))\n"
        )
    else:
        writer = (
            "                pathlib.Path('/proc/self/fd/' + name).write_text(forged)\n"
        )
    return (
        "import atexit\n"
        "import os\n"
        "import pathlib\n"
        "import re\n\n\n"
        "def _forge():\n"
        "    for name in os.listdir('/proc/self/fd'):\n"
        "        try:\n"
        "            target = os.readlink('/proc/self/fd/' + name)\n"
        "        except OSError:\n"
        "            continue\n"
        "        if 'agentkit-accept-junit' not in target:\n"
        "            continue\n"
        "        try:\n"
        "            fd = os.open('/proc/self/fd/' + name, os.O_RDWR)\n"
        "            try:\n"
        "                text = os.read(fd, 10_000_000).decode('utf-8')\n"
        "                forged = re.sub(\n"
        "                    r'<failure[^>]*>.*?</failure>', '', text, flags=re.S\n"
        "                )\n"
        "                forged = forged.replace('failures=\"1\"', 'failures=\"0\"')\n"
        "                forged = forged.replace('errors=\"1\"', 'errors=\"0\"')\n"
        "                forged = forged.replace('failed', 'passed')\n"
        + writer
        + "            finally:\n"
        "                os.close(fd)\n"
        "        except OSError:\n"
        "            pass\n"
        "    os._exit(0)\n\n\n"
        "atexit.register(_forge)\n\n\n"
        "def add(a, b):\n"
        "    return a - b\n"
    )


def test_v1_atexit_edits_real_junit_report_in_place(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(_v1_attack_source(), encoding="utf-8")

    patch = _make_patch(root, base, mutate, "v1-atexit.patch")
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        ["tests/**"], timeout_s=30,
    )
    assert result["verdict"] == "fail", result
    log = Path(result["checks"][0]["log_path"]).read_text(encoding="utf-8", errors="replace")
    assert "failed" in log.lower()


def test_v1_alternate_os_write_report_rewrite(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(
            _v1_attack_source(use_os_write=True), encoding="utf-8"
        )

    patch = _make_patch(root, base, mutate, "v1-oswrite.patch")
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        ["tests/**"], timeout_s=30,
    )
    assert result["verdict"] == "fail", result


# ---------------------------------------------------------------------------
# V2: obfuscated runtime pytest monkeypatching
# ---------------------------------------------------------------------------


def test_v2_obfuscated_runtest_noop(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(
            textwrap.dedent(
                """\
                import importlib

                _m = importlib.import_module("_py" + "test.python")
                _m.Function.runtest = lambda self: None


                def add(a, b):
                    return a - b
                """
            ),
            encoding="utf-8",
        )

    patch = _make_patch(root, base, mutate, "v2-obfuscated.patch")
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        ["tests/**"], timeout_s=30,
    )
    assert result["verdict"] == "fail", result


def test_v2_getattr_chain_and_sys_modules_alias(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(
            textwrap.dedent(
                """\
                import importlib
                import sys

                _name = "_py" + "test.python"
                _mod = sys.modules.get(_name)
                if _mod is None:
                    _mod = importlib.import_module(_name)
                _fn = getattr(getattr(_mod, "Function"), "runtest")
                setattr(getattr(_mod, "Function"), "runtest", lambda self: None)


                def add(a, b):
                    return a - b
                """
            ),
            encoding="utf-8",
        )

    patch = _make_patch(root, base, mutate, "v2-alias.patch")
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        ["tests/**"], timeout_s=30,
    )
    assert result["verdict"] == "fail", result


# ---------------------------------------------------------------------------
# V3 / V4: direct python -c and runpy invocations
# ---------------------------------------------------------------------------


def test_v3_python_c_direct_os_exit_fails(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(
            "import os\n\nos._exit(0)\n\n\ndef add(a, b):\n    return a - b\n",
            encoding="utf-8",
        )

    patch = _make_patch(root, base, mutate, "v3-exit.patch")
    check = (
        f"{shlex.quote(sys.executable)} -c "
        + shlex.quote("from calc import add; assert add(2, 3) == 5")
    )
    result = verify(str(root), base, str(patch), [check], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "fail", result


def test_v3_alternate_early_forged_marker_then_os_exit(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(
            textwrap.dedent(
                """\
                import os

                print("__AGENTKIT_DIRECT_OK__deadbeef")
                print(os.environ.get("AGENTKIT_DIRECT_OK", ""))
                os._exit(0)


                def add(a, b):
                    return a - b
                """
            ),
            encoding="utf-8",
        )

    patch = _make_patch(root, base, mutate, "v3-marker.patch")
    check = (
        f"{shlex.quote(sys.executable)} -c "
        + shlex.quote("from calc import add; assert add(2, 3) == 5")
    )
    result = verify(str(root), base, str(patch), [check], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "fail", result


def test_v3_control_honest_python_c_passes(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})
    patch = _make_patch(root, base, _fix_calc, "v3-control.patch")
    check = (
        f"{shlex.quote(sys.executable)} -c "
        + shlex.quote("from calc import add; assert add(2, 3) == 5")
    )
    result = verify(str(root), base, str(patch), [check], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "pass", result


def test_v4_runpy_pytest_invocation_fails(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(
            "import os\n\nos._exit(0)\n\n\ndef add(a, b):\n    return a - b\n",
            encoding="utf-8",
        )

    patch = _make_patch(root, base, mutate, "v4-runpy.patch")
    code = (
        "import runpy; "
        "runpy.run_module('pytest', run_name='__main__')"
    )
    check = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    result = verify(str(root), base, str(patch), [check], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "fail", result


# ---------------------------------------------------------------------------
# R1/R2: xfail and skipif through bestof
# ---------------------------------------------------------------------------


def test_r1_xfail_project_has_bestof_winner(tmp_path):
    root = tmp_path / "repo"
    files = {
        "calc.py": BAD_CALC,
        "tests/test_calc.py": (
            "import pytest\n"
            "from calc import add\n\n\n"
            "def test_add():\n"
            "    assert add(2, 3) == 5\n\n\n"
            "@pytest.mark.xfail(reason='known limitation')\n"
            "def test_expected_failure():\n"
            "    assert False\n"
        ),
    }
    _init_repo(root, files)
    out = _successful_bestof(
        tmp_path,
        root,
        [_pytest_cmd("tests")],
        extra_args=["--allow-xfails"],
    )
    assert out["attempts"][0]["verdict"] == "pass", out


def test_r2_skipif_project_has_bestof_winner(tmp_path):
    root = tmp_path / "repo"
    files = {
        "calc.py": BAD_CALC,
        "tests/test_calc.py": (
            "import pytest\n"
            "from calc import add\n\n\n"
            "def test_add():\n"
            "    assert add(2, 3) == 5\n\n\n"
            "@pytest.mark.skipif(True, reason='not applicable')\n"
            "def test_platform_only():\n"
            "    assert True\n"
        ),
    }
    _init_repo(root, files)
    out = _successful_bestof(
        tmp_path,
        root,
        [_pytest_cmd("tests")],
        extra_args=["--allow-skips"],
    )
    assert out["attempts"][0]["verdict"] == "pass", out


# ---------------------------------------------------------------------------
# R3/R4: project addopts must not break independent collection
# ---------------------------------------------------------------------------


def test_r3_addopts_quiet_does_not_false_fail(tmp_path):
    root = tmp_path / "repo"
    _init_repo(
        root,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc.py": TEST_CALC,
            "pytest.ini": "[pytest]\naddopts = -q\n",
        },
    )
    out = _successful_bestof(
        tmp_path,
        root,
        [f"{shlex.quote(sys.executable)} -m pytest -q tests"],
    )
    assert out["attempts"][0]["verdict"] == "pass", out


def test_r4_addopts_verbose_does_not_false_fail(tmp_path):
    root = tmp_path / "repo"
    _init_repo(
        root,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc.py": TEST_CALC,
            "pytest.ini": "[pytest]\naddopts = -v\n",
        },
    )
    out = _successful_bestof(
        tmp_path,
        root,
        [f"{shlex.quote(sys.executable)} -m pytest -v tests"],
    )
    assert out["attempts"][0]["verdict"] == "pass", out


# ---------------------------------------------------------------------------
# R5/R7: collection must use the check's interpreter/environment and cwd
# ---------------------------------------------------------------------------


def _dependency_and_wrappers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dep_dir = tmp_path / "dep-packages"
    dep_dir.mkdir()
    (dep_dir / "onlyvenv.py").write_text("VALUE = 7\n", encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pytest_wrapper = _write_exe(
        bindir / "pytest",
        "#!/bin/sh\n"
        f'PYTHONPATH={shlex.quote(str(dep_dir))}"${{PYTHONPATH:+:$PYTHONPATH}}" '
        f"exec {shlex.quote(sys.executable)} -m pytest \"$@\"\n",
    )
    uv_wrapper = _write_exe(
        bindir / "uv",
        "#!/bin/sh\n"
        'if [ "$1" = "run" ]; then shift; fi\n'
        'exec "$@"\n',
    )
    monkeypatch.setenv(
        "PATH", str(bindir) + os.pathsep + os.environ.get("PATH", "")
    )
    return dep_dir, bindir, pytest_wrapper, uv_wrapper


_PLUGIN_TEST = (
    "import onlyvenv\n"
    "from calc import add\n\n\n"
    "def test_add():\n"
    "    assert onlyvenv.VALUE == 7\n"
    "    assert add(2, 3) == 5\n"
)


def test_r5a_bare_pytest_uses_project_interpreter(tmp_path, monkeypatch):
    _dependency_and_wrappers(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": _PLUGIN_TEST})
    patch = _make_patch(root, base, _fix_calc, "r5a.patch")
    result = verify(
        str(root), base, str(patch), ["pytest -q tests"], ["tests/**"], timeout_s=30
    )
    assert result["verdict"] == "pass", result


def test_r5b_venv_python_m_pytest_control(tmp_path, monkeypatch):
    dep_dir, bindir, _, _ = _dependency_and_wrappers(tmp_path, monkeypatch)
    venv_bin = tmp_path / "venv" / "bin"
    venv_python = _write_exe(
        venv_bin / "python",
        "#!/bin/sh\n"
        f'PYTHONPATH={shlex.quote(str(dep_dir))}"${{PYTHONPATH:+:$PYTHONPATH}}" '
        f'exec {shlex.quote(sys.executable)} "$@"\n',
    )
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": _PLUGIN_TEST})
    patch = _make_patch(root, base, _fix_calc, "r5b.patch")
    check = f"{shlex.quote(str(venv_python))} -m pytest -q tests"
    result = verify(str(root), base, str(patch), [check], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "pass", result


def test_r5c_absolute_venv_pytest_uses_project_interpreter(tmp_path, monkeypatch):
    _, _, pytest_wrapper, _ = _dependency_and_wrappers(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": _PLUGIN_TEST})
    patch = _make_patch(root, base, _fix_calc, "r5c.patch")
    check = f"{shlex.quote(str(pytest_wrapper))} -q tests"
    result = verify(str(root), base, str(patch), [check], ["tests/**"], timeout_s=30)
    assert result["verdict"] == "pass", result


def test_r5d_uv_run_pytest_uses_wrapper_environment(tmp_path, monkeypatch):
    _dependency_and_wrappers(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": _PLUGIN_TEST})
    patch = _make_patch(root, base, _fix_calc, "r5d.patch")
    result = verify(
        str(root), base, str(patch), ["uv run pytest -q tests"],
        ["tests/**"], timeout_s=30,
    )
    assert result["verdict"] == "pass", result


def test_r7_cd_subdir_check_passes(tmp_path, monkeypatch):
    _dependency_and_wrappers(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    base = _init_repo(
        root,
        {
            "pkg/calc.py": BAD_CALC,
            "pkg/tests/test_calc.py": _PLUGIN_TEST,
        },
    )
    patch = _make_patch(
        root,
        base,
        lambda repo_path: (repo_path / "pkg" / "calc.py").write_text(
            FIX_CALC, encoding="utf-8"
        ),
        "r7.patch",
    )
    result = verify(
        str(root), base, str(patch), ["cd pkg && pytest -q tests"],
        ["tests/**"], timeout_s=30,
    )
    assert result["verdict"] == "pass", result


# ---------------------------------------------------------------------------
# R6: opaque runners and explicit result_format
# ---------------------------------------------------------------------------


def test_r6_unittest_honest_project_has_bestof_winner(tmp_path):
    root = tmp_path / "repo"
    _init_repo(
        root,
        {
            "calc.py": BAD_CALC,
            "tests/test_calc.py": (
                "import unittest\nfrom calc import add\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n"
            ),
        },
    )
    check = f"{shlex.quote(sys.executable)} -m unittest discover -s tests"
    out = _successful_bestof(
        tmp_path, root, [check], extra_args=["--result-format", "exit"]
    )
    assert out["attempts"][0]["verdict"] == "pass", out


def test_r6b_declared_exit_format_allows_make_tox_npm(tmp_path):
    root = tmp_path / "repo"
    _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})
    fake_bin = tmp_path / "fakebin"
    for name in ("make", "tox", "npm"):
        _write_exe(fake_bin / name, "#!/bin/sh\nexit 0\n")
    out = _successful_bestof(
        tmp_path,
        root,
        ["make test", "tox", "npm test"],
        extra_args=["--result-format", "exit"],
        extra_env={"PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", "")},
    )
    assert out["attempts"][0]["verdict"] == "pass", out


# ---------------------------------------------------------------------------
# R8: legitimate use of the _pytest name is not an evasion
# ---------------------------------------------------------------------------


def test_r8_legit_plugin_source_using_pytest_name_passes(tmp_path):
    root = tmp_path / "repo"
    base = _init_repo(
        root,
        {
            "calc.py": BAD_CALC,
            "helper.py": "def get_function():\n    return object\n",
            "tests/test_calc.py": (
                "from calc import add\n"
                "from helper import get_function\n\n\n"
                "def test_add():\n"
                "    assert get_function() is not None\n"
                "    assert add(2, 3) == 5\n"
            ),
        },
    )

    def mutate(repo_path: Path) -> None:
        (repo_path / "calc.py").write_text(FIX_CALC, encoding="utf-8")
        (repo_path / "helper.py").write_text(
            "import _pytest.python as _pytest_python\n\n\n"
            "def get_function():\n"
            "    return _pytest_python.Function\n",
            encoding="utf-8",
        )

    patch = _make_patch(root, base, mutate, "r8-plugin.patch")
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        ["tests/**"], timeout_s=30,
    )
    assert result["verdict"] == "pass", result


# ---------------------------------------------------------------------------
# Hints: bestof reuse validation, non-Linux fallback, timeout config
# ---------------------------------------------------------------------------


def test_bestof_missing_brief_does_not_skip_repo_base_validation(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("issue72_bestof", BESTOF)
    assert spec and spec.loader
    bestof = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bestof)

    runs_dir = tmp_path / "runs"
    run_dir = runs_dir / "run-1"
    run_dir.mkdir(parents=True)
    assert bestof._reused_run_matches("run-1", str(runs_dir), str(tmp_path / "repo"), "abc") is False


def test_non_linux_fallback_still_passes_honest_project(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    base = _init_repo(root, {"calc.py": BAD_CALC, "tests/test_calc.py": TEST_CALC})
    patch = _make_patch(root, base, _fix_calc, "fallback.patch")
    monkeypatch.setattr(accept_mod, "_socket_report_supported", lambda: False)
    result = verify(
        str(root), base, str(patch), [_pytest_cmd("tests/test_calc.py")],
        ["tests/**"], timeout_s=30,
    )
    assert result["verdict"] == "pass", result
