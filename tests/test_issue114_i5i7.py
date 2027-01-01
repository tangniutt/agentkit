"""Regression tests for issue #114 I5 (best-of-n bounds) and I7 (dashboard bind)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BESTOF_PATH = ROOT / "examples" / "bestof.py"


def _load_bestof():
    spec = importlib.util.spec_from_file_location("bestof_issue114", BESTOF_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _bestof_argv(n: int) -> list[str]:
    return [
        "--repo", "/tmp/repo",
        "--task", "task",
        "--n", str(n),
        "--check", "true",
    ]


def _capture_bestof_main(monkeypatch, capsys, n: int) -> tuple[int, list[int], str]:
    module = _load_bestof()
    started: list[int] = []

    def fake_run(ns):
        started.append(ns.n)
        return 0

    monkeypatch.setattr(module, "_run", fake_run)
    rc = module.main(_bestof_argv(n))
    return rc, started, capsys.readouterr().out


def test_i5_huge_n_rejected_fast_with_zero_runs(monkeypatch, capsys):
    rc, started, out = _capture_bestof_main(monkeypatch, capsys, 10**20)
    assert rc != 0
    assert started == [], "invalid --n must be rejected before any run starts"
    payload = json.loads(out)
    error = payload["error"].lower()
    assert "--n" in error
    assert "64" in error


def test_i5_n_above_sane_cap_rejected(monkeypatch, capsys):
    # Documented sane cap: 64 parallel attempts.
    rc, started, out = _capture_bestof_main(monkeypatch, capsys, 65)
    assert rc != 0
    assert started == [], "over-cap --n must be rejected before any run starts"
    payload = json.loads(out)
    error = payload["error"].lower()
    assert "--n" in error
    assert "64" in error


def test_i5_n_three_still_accepted_at_parse_level():
    module = _load_bestof()
    ns = module.build_parser().parse_args(_bestof_argv(3))
    module._validate(ns)
    assert ns.n == 3


# --- Issue #114 I7: dashboard bind host validation / IPv6 ---

import http.client
import subprocess
import sys

from conftest import base_env


def _capture_dashboard_main(monkeypatch, capsys, tmp_path, host: str):
    import agentkit.cli as cli_mod

    serve_calls: list[str] = []

    def fake_serve(runs_dir, *, host, port, allow_hosts=None):
        serve_calls.append(host)
        return 0

    monkeypatch.setattr(cli_mod.dashboard_mod, "serve_runs", fake_serve)
    rc = cli_mod.main(
        [
            "dashboard",
            "--runs-dir", str(tmp_path / "runs"),
            "--serve",
            "--host", host,
            "--port", "0",
        ]
    )
    return rc, serve_calls, capsys.readouterr().out


@pytest.mark.parametrize("host", ["", "   "])
def test_i7_empty_host_rejected_before_bind(monkeypatch, capsys, tmp_path, host):
    rc, serve_calls, out = _capture_dashboard_main(monkeypatch, capsys, tmp_path, host)
    assert rc == 2
    assert serve_calls == [], "empty --host must be rejected before any bind"
    payload = json.loads(out)
    error = payload["error"].lower()
    assert "--host" in error
    assert "empty" in error


def test_i7_zero_host_rejected_before_bind(monkeypatch, capsys, tmp_path):
    rc, serve_calls, out = _capture_dashboard_main(monkeypatch, capsys, tmp_path, "0")
    assert rc == 2
    assert serve_calls == [], "'0' must be rejected before any bind"
    payload = json.loads(out)
    error = payload["error"].lower()
    assert "--host" in error
    assert "ambiguous" in error or "wildcard" in error


def test_i7_explicit_ipv4_wildcard_remains_allowed(monkeypatch, capsys, tmp_path):
    rc, serve_calls, _ = _capture_dashboard_main(
        monkeypatch, capsys, tmp_path, "0.0.0.0"
    )
    assert rc == 0
    assert serve_calls == ["0.0.0.0"]


def _start_serve_process(runs_dir: Path, host: str) -> subprocess.Popen:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agentkit",
            "dashboard",
            "--runs-dir",
            str(runs_dir),
            "--serve",
            "--host",
            host,
            "--port",
            "0",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=base_env(),
    )


def _read_serve_marker(proc: subprocess.Popen, host: str) -> dict:
    line = proc.stderr.readline().strip()
    if not line:
        stdout, stderr = proc.communicate(timeout=5)
        pytest.fail(
            f"dashboard did not start for host={host!r}: "
            f"rc={proc.returncode}, stdout={stdout!r}, stderr={stderr!r}"
        )
    return json.loads(line)


def _fetch_state(host: str, port: int) -> dict:
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", "/api/state", headers={"Host": authority})
        response = conn.getresponse()
        body = response.read().decode("utf-8")
        assert response.status == 200, body
        return json.loads(body)
    finally:
        conn.close()


def test_i7_ipv6_loopback_binds_and_serves(tmp_path):
    proc = _start_serve_process(tmp_path / "runs", "::1")
    try:
        info = _read_serve_marker(proc, "::1")
        assert int(info["port"]) > 0
        assert _fetch_state("::1", int(info["port"])) == {
            "runs": [],
            "cards": [],
            "queue_length": 0,
        }
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)


def test_i7_ipv4_loopback_control_unchanged(tmp_path):
    proc = _start_serve_process(tmp_path / "runs", "127.0.0.1")
    try:
        info = _read_serve_marker(proc, "127.0.0.1")
        assert int(info["port"]) > 0
        assert _fetch_state("127.0.0.1", int(info["port"])) == {
            "runs": [],
            "cards": [],
            "queue_length": 0,
        }
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)
