"""Regression tests for GitHub issue #71.

Covers the Python 3.10 collection fix (tomllib/tomli shim), the hostname
resolution fallback in the dashboard machine-IP helper, the uninstalled-tree
version fallback, and the ``agentkit --version`` CLI flag.  It also pins the
intent of the /proc environ leak check when the kernel hides the file.
"""

from __future__ import annotations

import builtins
import importlib
import importlib.metadata
import json
import pathlib
import re
import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest

from conftest import NEXT, base_env

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

_REAL_TOML_LOADS = tomllib.loads
_FAKE_KEY = "sk-test-FAKE-issue71-not-a-real-secret"


def _run_raw(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "agentkit", *args],
        capture_output=True,
        text=True,
        env=base_env(),
        cwd=str(NEXT),
        timeout=30,
    )


def _pyproject() -> dict:
    return tomllib.loads((NEXT / "pyproject.toml").read_text(encoding="utf-8"))


def test_dev_extra_declares_tomli_for_python_310():
    """The tomllib fallback import needs a real parser on Python 3.10."""
    dev = _pyproject()["project"]["optional-dependencies"]["dev"]
    matches = [req for req in dev if re.match(r"\s*tomli(?:\s|;|$)", req)]
    assert matches, f"tomli missing from dev extras: {dev!r}"
    normalized = re.sub(r"\s+", "", matches[0]).replace('"', "'").lower()
    assert "python_version<'3.11'" in normalized, matches[0]


def test_issue61_toml_parsing_uses_tomli_shim_when_tomllib_is_missing(monkeypatch):
    """Load test_issue61 with `tomllib` unavailable; its _pyproject() must still parse."""
    issue61 = NEXT / "tests" / "test_issue61.py"
    calls: list[str] = []
    fake_tomli = types.ModuleType("tomli")

    def fake_loads(text: str) -> dict:
        calls.append(text)
        return _REAL_TOML_LOADS(text)

    fake_tomli.loads = fake_loads  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tomli", fake_tomli)

    real_import = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "tomllib" or name.startswith("tomllib."):
            raise ModuleNotFoundError("No module named 'tomllib'", name="tomllib")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    namespace = {"__file__": str(issue61), "__name__": "_issue61_fallback_probe"}
    exec(compile(issue61.read_text(encoding="utf-8"), str(issue61), "exec"), namespace)

    parsed = namespace["_pyproject"]()
    assert parsed["project"]["version"] == "0.4.7"
    assert calls, "the fallback tomli.loads path was not exercised"


class _FakeUDPSocket:
    def __init__(self, *args, **kwargs):
        self.closed = False
        self.addr = None

    def connect(self, addr):
        self.addr = addr

    def getsockname(self):
        return ("192.0.2.55", 12345)

    def close(self):
        self.closed = True


def test_machine_ipv4_survives_unresolvable_hostname(monkeypatch):
    """A gaierror from hostname resolution falls through to the UDP probe."""
    from test_issue65 import _machine_ipv4

    def fail_resolve(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "gethostname", fail_resolve)
    monkeypatch.setattr(socket, "getaddrinfo", fail_resolve)
    monkeypatch.setattr(socket, "socket", lambda *a, **k: _FakeUDPSocket())

    assert _machine_ipv4() == "192.0.2.55"


def test_machine_ipv4_handles_other_oserror_subclasses(monkeypatch):
    """Any OSError subclass during resolution/UDP fallback is handled, not raised."""
    from test_issue65 import _machine_ipv4

    class OtherOSError(OSError):
        pass

    def fail_os(*args, **kwargs):
        raise OtherOSError(101, "Network is unreachable")

    monkeypatch.setattr(socket, "gethostname", fail_os)
    monkeypatch.setattr(socket, "getaddrinfo", fail_os)
    monkeypatch.setattr(socket, "socket", fail_os)

    assert _machine_ipv4() is None


def test_dashboard_wildcard_still_checks_explicit_allow_host_without_machine_ip(
    tmp_path, monkeypatch
):
    """No machine IP must not skip the wildcard-bind explicit --allow-host checks."""
    import test_issue65

    monkeypatch.setattr(test_issue65, "_machine_ipv4", lambda: None)
    real_get = test_issue65._get_with_host
    seen_hosts: list[str] = []

    def spy_get(port: int, host: str):
        seen_hosts.append(host)
        return real_get(port, host)

    monkeypatch.setattr(test_issue65, "_get_with_host", spy_get)
    test_issue65.test_dashboard_wildcard_bind_allows_machine_ip_and_explicit_host(tmp_path)
    assert {"localhost", "dashboard.example", "evil.example"} <= set(seen_hosts)


def test_import_agentkit_survives_missing_distribution_metadata(monkeypatch):
    """An uninstalled source tree must import agentkit with a non-empty version."""
    import agentkit

    def missing_version(name, *args, **kwargs):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing_version)
    try:
        reloaded = importlib.reload(agentkit)
        assert isinstance(reloaded.__version__, str)
        assert reloaded.__version__.strip()
    finally:
        monkeypatch.undo()
        importlib.reload(agentkit)


def test_import_agentkit_still_prefers_installed_metadata(monkeypatch):
    """The fallback must not shadow real installed package metadata."""
    import agentkit

    real_version = importlib.metadata.version

    def fake_version(name: str) -> str:
        if name == "agentkit":
            return "9.9.9"
        return real_version(name)

    monkeypatch.setattr(importlib.metadata, "version", fake_version)
    try:
        reloaded = importlib.reload(agentkit)
        assert reloaded.__version__ == "9.9.9"
    finally:
        monkeypatch.undo()
        importlib.reload(agentkit)


def test_cli_version_exits_zero_and_prints_package_version():
    import agentkit

    proc = _run_raw(["--version"])
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1, proc.stdout
    assert lines[0].strip() == agentkit.__version__
    assert "Traceback" not in proc.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["--version", "--bogus"],
        ["--version", "run"],
        ["run", "--version"],
    ],
)
def test_cli_version_bad_combinations_are_json_usage_errors(args):
    proc = _run_raw(args)
    assert "Traceback" not in proc.stderr, proc.stderr
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1, proc.stdout
    payload = json.loads(lines[0])
    assert payload.get("reason") == "env_error"
    assert payload.get("next") == "agentkit --help"


def test_proc_environ_assertion_ignores_unreadable_but_checks_readable(monkeypatch):
    """PermissionError means the kernel hides environ; readable data must still fail."""
    from test_issue58_key_leaks import _assert_proc_environ_does_not_contain

    real_read_bytes = pathlib.Path.read_bytes

    def deny(self):
        if str(self).startswith("/proc/"):
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", deny)
    _assert_proc_environ_does_not_contain(12345, _FAKE_KEY)

    monkeypatch.setattr(
        pathlib.Path,
        "read_bytes",
        lambda self: b"PATH=/usr/bin\x00" + f"AGENTKIT_API_KEY={_FAKE_KEY}".encode(),
    )
    with pytest.raises(AssertionError):
        _assert_proc_environ_does_not_contain(12345, _FAKE_KEY)
