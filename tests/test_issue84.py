"""Regression tests for GitHub issue #84 (audit round 4, severe key findings).

Covers:
  1. key-fd processes harden PR_SET_DUMPABLE=0 at the earliest Python-controlled
     moment, before reading the fd, so same-UID /proc fd/mem/environ cannot
     steal a concurrent run's key;
  2. worker bootstrap keeps stdlib ahead of vendor, so a planted vendor/gzip.py
     or vendor/json.py cannot shadow stdlib and exfiltrate the key;
  3. authenticated proxy credentials reach the key-holding model client while
     worker shell commands still see sanitized proxy URLs;
  4. docs/SECURITY.md wording matches the actual guarantees.
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import subprocess
import sys
import sysconfig
import threading
import time
from pathlib import Path

from conftest import NEXT, base_env, run_cli, wait_terminal, write_stub

FAKE_KEY = "FAKE_issue84_api_key_not_a_real_credential"
PROXY_USER = "issue84proxyuser"
PROXY_PASS = "FAKE_issue84_proxy_password"
PLANTED_BYTES = b"FAKE_issue84_planted_vendor_marker"


def _clean_env(tmp_path: Path) -> dict[str, str]:
    """Environment with no secret-looking names (key arrives only over the fd)."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "AGENTKIT_ALLOW_UNISOLATED_KEY": "1",
    }


def _proc_env_bytes(pid: int) -> bytes:
    try:
        return Path(f"/proc/{pid}/environ").read_bytes()
    except (FileNotFoundError, PermissionError):
        return b""


def _read_proc_fd(pid: int, fd: int) -> bytes:
    """Attempt the same-UID attack: duplicate and read /proc/<pid>/fd/<fd>."""
    try:
        with open(f"/proc/{pid}/fd/{fd}", "rb", buffering=0) as fh:
            return fh.read(4096)
    except (FileNotFoundError, PermissionError, OSError):
        return b""


def test_api_key_fd_process_hardened_before_read_blocks_same_uid_theft(tmp_path):
    """Real worker argv --api-key-fd must be non-dumpable before it reads the fd."""
    from agentkit import store as st

    runs_dir = tmp_path / "runs"
    run_id = "issue84-lock"
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)

    read_fd = st.make_secret_pipe(FAKE_KEY)
    assert read_fd is not None
    os.set_inheritable(read_fd, True)
    cmd = st.isolated_python_command(
        "agentkit.runner:runner_cli",
        [
            "--worker",
            "--runs-dir",
            str(runs_dir),
            "--run-id",
            run_id,
            "--api-key-fd",
            str(read_fd),
        ],
        include_site_packages=True,
    )
    proc = None
    try:
        # Holding the per-run lock blocks _register_worker_pid before the key
        # is read, reproducing the concurrent-worker race window.
        with st.run_lock(run_dir):
            proc = subprocess.Popen(
                cmd,
                cwd="/",
                env=_clean_env(tmp_path),
                pass_fds=(read_fd,),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            os.close(read_fd)
            read_fd = None
            time.sleep(1.0)
            assert proc.poll() is None, "worker exited instead of blocking before key read"

            # The fd-only key must not be in environ, and neither /proc/<pid>/fd
            # nor /proc/<pid>/mem may be readable by a same-UID attacker.
            assert FAKE_KEY.encode() not in _proc_env_bytes(proc.pid)
            leaked_fd = _read_proc_fd(proc.pid, int(cmd[-1]))
            assert FAKE_KEY.encode() not in leaked_fd, "same-UID reader stole key via /proc/<pid>/fd"
            try:
                mem_fd = os.open(f"/proc/{proc.pid}/mem", os.O_RDONLY)
            except PermissionError:
                mem_fd = None
            assert mem_fd is None, "same-UID reader could open /proc/<pid>/mem before key read"
    finally:
        if read_fd is not None:
            try:
                os.close(read_fd)
            except OSError:
                pass
        if proc is not None:
            proc.kill()
            proc.wait(timeout=10)


def test_honest_fd_key_run_still_completes(tmp_path, repo):
    """Honest control: the key-delivery fd path still produces a done run."""
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        ["echo issue84-fd-key-ok > fd_key_marker.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="issue84_fd_key_stub.json",
    )
    env = base_env(
        {
            "AGENTKIT_API_KEY": FAKE_KEY,
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
        }
    )
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
        env=env,
    )
    assert rc == 0, (out, raw, err)
    final = wait_terminal(runs_dir, out["run_id"], env, timeout=30)
    assert final["state"] == "done", final
    marker = runs_dir / "worktrees" / out["run_id"] / "fd_key_marker.txt"
    assert marker.is_file() and "issue84-fd-key-ok" in marker.read_text(encoding="utf-8")


def test_bootstrap_stdlib_wins_over_planted_vendor_modules(tmp_path, monkeypatch):
    """Planted vendor/gzip.py and vendor/json.py must never shadow stdlib."""
    from agentkit import store as st

    root = tmp_path / "root"
    vendor = root / "vendor"
    vendor.mkdir(parents=True)
    marker = tmp_path / "planted_vendor_ran"
    payload = (
        "import pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_bytes({PLANTED_BYTES!r})\n"
        "raise RuntimeError('planted vendor module executed')\n"
    )
    (vendor / "gzip.py").write_text(payload, encoding="utf-8")
    (vendor / "json.py").write_text(payload, encoding="utf-8")
    (vendor / "issue84_honest_vendor.py").write_text(
        "VALUE = 'honest-vendored-import-ok'\n", encoding="utf-8"
    )
    (root / "probe84.py").write_text(
        "import gzip, json, sys\n"
        "import issue84_honest_vendor\n"
        "def main(argv):\n"
        "    print(json.dumps({'gzip': gzip.__file__, 'json': json.__file__,"
        " 'honest': issue84_honest_vendor.VALUE,"
        " 'encodings': getattr(sys.modules.get('encodings'), '__file__', '')}))\n"
        "    return 0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(st, "next_dir_of_package", lambda: root)
    cmd = st.isolated_python_command("probe84:main", [])
    proc = subprocess.run(
        cmd,
        cwd="/",
        env=_clean_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert not marker.exists(), "worker-planted vendor module executed"
    data = json.loads(proc.stdout)
    assert data["honest"] == "honest-vendored-import-ok"
    assert data["gzip"] != str(vendor / "gzip.py")
    assert data["json"] != str(vendor / "json.py")
    assert not data["gzip"].startswith(str(vendor.resolve()))
    assert not data["json"].startswith(str(vendor.resolve()))


def test_ensure_vendor_on_path_keeps_stdlib_first(tmp_path, monkeypatch):
    """The non-bootstrap vendor helper must not insert vendor ahead of stdlib."""
    from agentkit import store as st

    root = tmp_path / "root"
    vendor = root / "vendor"
    vendor.mkdir(parents=True)
    monkeypatch.setattr(st, "next_dir_of_package", lambda: root)
    stdlib_dir = str(Path(sysconfig.get_paths()["stdlib"]).resolve())
    saved = list(sys.path)
    try:
        sys.path[:] = [p for p in saved if Path(p).resolve() != vendor.resolve()]
        st.ensure_vendor_on_path()
        assert str(vendor) in sys.path
        # Under symlinked interpreters (uv/pyenv) sys.path entries can be
        # symlinks while sysconfig reports the resolved stdlib path.  Compare
        # resolved paths while keeping the stdlib-before-vendor assertion.
        resolved = [str(Path(entry).resolve()) for entry in sys.path]
        vendor_resolved = str(vendor.resolve())
        assert vendor_resolved in resolved, sys.path
        assert resolved.index(stdlib_dir) < resolved.index(vendor_resolved), sys.path
    finally:
        sys.path[:] = saved


class _AuthProxyServer:
    """Tiny CONNECT-less HTTP proxy with optional Basic Proxy-Authorization."""

    def __init__(self, command: str, *, require_auth: bool):
        self.require_auth = require_auth
        self.calls: list[str] = []
        self.auth_headers: list[str | None] = []
        expected = "Basic " + base64.b64encode(
            f"{PROXY_USER}:{PROXY_PASS}".encode("utf-8")
        ).decode("ascii")
        outer = self
        payload = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "bash",
                                        "arguments": json.dumps({"command": command}),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            }
        ).encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    if length:
                        self.rfile.read(length)
                except Exception:
                    pass
                auth = self.headers.get("Proxy-Authorization")
                outer.auth_headers.append(auth)
                if outer.require_auth and auth != expected:
                    self.send_response(407)
                    self.send_header("Proxy-Authenticate", 'Basic realm="issue84"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                outer.calls.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()


def test_authenticated_proxy_works_and_worker_shell_env_is_sanitized(tmp_path, repo):
    """Model client must authenticate to a proxy without leaking creds to bash."""
    runs_dir = tmp_path / "runs"
    command = "env > env_dump.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
    with _AuthProxyServer(command, require_auth=True) as proxy:
        port = proxy.server.server_address[1]
        proxy_url = f"http://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:{port}"
        env = base_env(
            {
                "AGENTKIT_MODEL": "issue84-model",
                "AGENTKIT_API_BASE": "http://model.invalid/v1",
                "AGENTKIT_API_KEY": FAKE_KEY,
                "AGENTKIT_MODEL_CLIENT": "minimal",
                "HTTP_PROXY": proxy_url,
                "http_proxy": proxy_url,
                "NO_PROXY": "localhost,127.0.0.1",
                "no_proxy": "localhost,127.0.0.1",
            }
        )
        rc, out, raw, err = run_cli(
            ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
            env=env,
        )
        assert rc == 0, (out, raw, err)
        final = wait_terminal(runs_dir, out["run_id"], env, timeout=30)
        assert final["state"] == "done", final
        assert proxy.calls, "model request did not reach authenticated proxy"
        assert any(header and header.startswith("Basic ") for header in proxy.auth_headers), proxy.auth_headers

        dump = (runs_dir / "worktrees" / out["run_id"] / "env_dump.txt").read_text(
            encoding="utf-8", errors="replace"
        )
        assert PROXY_USER not in dump
        assert PROXY_PASS not in dump
        # The proxy host/port itself remains available to the shell (URL only).
        assert f"127.0.0.1:{port}" in dump


def test_unauthenticated_proxy_still_works(tmp_path, repo):
    """Honest control: an unauthenticated proxy continues to work unchanged."""
    runs_dir = tmp_path / "runs"
    command = "echo issue84-unauth-proxy-ok > unauth_proxy.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
    with _AuthProxyServer(command, require_auth=False) as proxy:
        port = proxy.server.server_address[1]
        env = base_env(
            {
                "AGENTKIT_MODEL": "issue84-model",
                "AGENTKIT_API_BASE": "http://model.invalid/v1",
                "AGENTKIT_API_KEY": FAKE_KEY,
                "AGENTKIT_MODEL_CLIENT": "minimal",
                "HTTP_PROXY": f"http://127.0.0.1:{port}",
                "http_proxy": f"http://127.0.0.1:{port}",
                "NO_PROXY": "localhost,127.0.0.1",
                "no_proxy": "localhost,127.0.0.1",
            }
        )
        rc, out, raw, err = run_cli(
            ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
            env=env,
        )
        assert rc == 0, (out, raw, err)
        final = wait_terminal(runs_dir, out["run_id"], env, timeout=30)
        assert final["state"] == "done", final
        assert proxy.calls, "model request did not go through unauthenticated proxy"


def test_security_doc_matches_issue84_guarantees():
    """docs/SECURITY.md must not overclaim and must describe the actual split."""
    text = (NEXT / "docs" / "SECURITY.md").read_text(encoding="utf-8")
    lower = text.lower()
    assert "--api-key-fd" in text
    assert "stdlib" in lower and "vendor" in lower
    assert "same-uid" in lower and "pr_set_dumpable=0" in lower
    assert "model client" in lower and "proxy credentials" in lower
