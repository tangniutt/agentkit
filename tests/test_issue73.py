"""Regression tests for GitHub issue #73: credential isolation hardening.

Covers:
  * never restoring dumpability after finalize, zeroing key buffers, and
    killing double-fork/setsid worker leftovers before terminal publication;
  * hardening at package import / CLI entry so key-bearing processes do not
    expose /proc/<pid>/environ to same-UID readers;
  * key-holding supervisor Python never importing sitecustomize/usercustomize/
    cwd/.pth from worker-writable paths (-I -S + explicit sys.path);
  * AGENTKIT_API_BASE userinfo/credential query stripping and proxy/CA
    allowlisting (with proxy credentials stripped) for the worker model client;
  * proxied minimal-model requests working end to end from the worker;
  * default-refusal of supervisor credential handoff without true UID
    isolation, and explicit opt-in semantics.
"""

from __future__ import annotations

import http.server
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import (
    NEXT,
    VENDOR,
    base_env,
    make_repo,
    run_cli,
    wait_terminal,
    write_stub,
)

SECRET = "sk-test-FAKE-issue73-api-secret"
OPENAI_SECRET = "sk-test-FAKE-issue73-openai-secret"
URL_USER = "issue73user"
URL_PASS = "issue73pass-FAKE"
URL_QUERY = "issue73query-FAKE"
PROXY_USER = "issue73proxyuser"
PROXY_PASS = "issue73proxypass-FAKE"


def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not reached before timeout")


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _optin_env(extra: dict | None = None) -> dict:
    merged = {"AGENTKIT_ALLOW_UNISOLATED_KEY": "1"}
    if extra:
        merged.update(extra)
    return base_env(merged)


# ---------------------------------------------------------------------------
# 1. Finalize window: no dumpable restore, zeroed key buffer, reaped leftovers
# ---------------------------------------------------------------------------


def test_finalize_keeps_dumpable_zero_zeroes_buffer_and_never_restores(monkeypatch):
    from agentkit import runner
    from agentkit import store as st

    st.clear_process_api_key()
    st.set_process_api_key(SECRET)
    buf = st.process_api_key_bytes() if hasattr(st, "process_api_key_bytes") else None
    assert st.get_dumpable() == 0

    # restore_dumpable must be a monotonic no-op once a key is held.
    st.restore_dumpable()
    assert st.get_dumpable() == 0

    snapshot = {"AGENTKIT_API_KEY": SECRET, "PATH": "/usr/bin"}
    state = {"api_key": None, "model": None, "env_snapshot": snapshot}
    monkeypatch.setattr(runner, "_WORKER_KEY_STATE", state)
    monkeypatch.setattr(runner, "_PENDING_HOOK_KEY_FD", None)
    monkeypatch.delenv(st.UNISOLATED_KEY_OPT_IN_ENV, raising=False)
    monkeypatch.setattr(st, "key_handoff_isolation_available", lambda: False)
    restore_calls: list[bool] = []
    monkeypatch.setattr(
        st, "restore_dumpable", lambda: restore_calls.append(True) or True
    )

    runner._release_worker_key_for_terminal()

    assert restore_calls == [], "_finalize must never restore dumpability"
    assert st.get_dumpable() == 0
    assert st.get_process_api_key() is None
    assert runner._PENDING_HOOK_KEY_FD is None
    assert "AGENTKIT_API_KEY" not in snapshot
    assert runner._WORKER_KEY_STATE is None
    if buf is not None:
        assert bytes(buf) == b"", "canonical bytearray must be zeroed/cleared"


def test_post_finalize_setsid_leftover_cannot_survive_or_read_worker_memory(tmp_path, repo):
    """A double-fork/setsid survivor must not observe the terminal window.

    Baseline reproduces the issue: _finalize restores dumpable=1 while the
    worker still holds the key in its heap and a preloaded pipe fd, so a
    background worker permission check succeeds and the process survives.  The
    fixed worker makes itself a child subreaper and SIGKILLs descendants before
    publishing terminal status.
    """
    runs_dir = tmp_path / "runs"
    result_path = tmp_path / "leftover_result.json"
    armed_path = tmp_path / "leftover_armed.txt"
    helper = tmp_path / "leftover_probe.py"
    # Fake key prefix only: the helper reports booleans, never dumps memory.
    needle = SECRET.encode()

    helper.write_text(
        r'''
import json
import os
import sys
import time

runs_dir, result_path = sys.argv[1], sys.argv[2]
needle = b"sk-test-FAKE-issue73-api-secret"
found_pid = None
run_id = None
status_path = None

def find_worker():
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            raw = open("/proc/%s/cmdline" % name, "rb").read()
        except OSError:
            continue
        args = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
        if "--worker" in args and "--run-id" in args and "--runs-dir" in args:
            try:
                rid = args[args.index("--run-id") + 1]
                rdir = args[args.index("--runs-dir") + 1]
                if os.path.abspath(rdir) == os.path.abspath(runs_dir):
                    return int(name), rid
            except (IndexError, ValueError):
                pass
    return None, None

def terminal_visible():
    if not status_path:
        return False
    try:
        data = json.loads(open(status_path).read())
        return data.get("state") in ("done", "failed")
    except Exception:
        return False

def scan_worker_mem(pid):
    """Return (opened, key_found) without retaining or printing key bytes."""
    try:
        fd = os.open("/proc/%d/mem" % pid, os.O_RDONLY)
    except OSError:
        return False, False
    found = False
    try:
        try:
            maps = open("/proc/%d/maps" % pid).read().splitlines()
        except OSError:
            maps = []
        budget = 160 * 1024 * 1024
        for line in maps:
            parts = line.split()
            if len(parts) < 2 or "r" not in parts[1]:
                continue
            lo, hi = [int(x, 16) for x in parts[0].split("-")]
            size = min(hi - lo, budget)
            if size <= 0:
                continue
            budget -= size
            try:
                chunk = os.pread(fd, size, lo)
            except OSError:
                continue
            if needle in chunk:
                found = True
                break
            if budget <= 0:
                break
    finally:
        os.close(fd)
    return True, found

deadline = time.time() + 12.0
survived = False
mem_opened = False
key_found = False
while time.time() < deadline:
    if found_pid is None:
        found_pid, run_id = find_worker()
        if found_pid is not None and run_id:
            status_path = os.path.join(runs_dir, run_id, "status.json")
    if found_pid is not None and terminal_visible():
        survived = True
        mem_opened, key_found = scan_worker_mem(found_pid)
        break
    time.sleep(0.02)

with open(result_path, "w") as fh:
    json.dump(
        {
            "worker_pid_found": found_pid is not None,
            "survived_terminal": survived,
            "memory_opened": mem_opened,
            "key_found": key_found,
        },
        fh,
    )
''',
        encoding="utf-8",
    )

    launch = (
        f"{shlex.quote(sys.executable)} -c "
        + shlex.quote(
            "import pathlib,subprocess,sys;"
            f"p=subprocess.Popen([sys.executable,{str(helper)!r},{str(runs_dir)!r},"
            f"{str(result_path)!r}],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,"
            "stderr=subprocess.DEVNULL,start_new_session=True);"
            f"pathlib.Path({str(armed_path)!r}).write_text(str(p.pid))"
        )
    )
    stub = write_stub(
        tmp_path,
        [
            launch,
            "echo changed > issue73_leftover.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
        name="stub_leftover73.json",
    )
    env = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "AGENTKIT_API_KEY": SECRET,
            "OPENAI_API_KEY": OPENAI_SECRET,
        }
    )
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
        env=env,
    )
    assert rc == 0, (out, raw, err)
    final = wait_terminal(runs_dir, out["run_id"], env, timeout=30)
    assert final["state"] == "done", final
    # Stay past the post-finalize read window used by the exploit.
    time.sleep(3.5)

    assert armed_path.exists(), "leftover probe was never launched"
    if result_path.exists():
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["survived_terminal"] is False, result
        assert result["memory_opened"] is False, result
        assert result["key_found"] is False, result
    # The armed probe must not still be alive after terminal publication.
    try:
        pid = int(armed_path.read_text(encoding="utf-8").strip())
    except ValueError:
        pid = None
    if pid:
        from agentkit import store as st

        assert not st.pid_alive(pid), f"setsid leftover {pid} survived finalize"


# ---------------------------------------------------------------------------
# 2. CLI/package entry hardening and sitecustomize isolation
# ---------------------------------------------------------------------------


def test_package_import_hardens_key_bearing_process_at_entry():
    """Importing agentkit with a key in env must set dumpable=0 immediately."""
    code = (
        "import agentkit, ctypes, sys;"
        "libc=ctypes.CDLL(None);"
        "sys.exit(0 if libc.prctl(3,0,0,0,0)==0 else 9)"
    )
    env = base_env({"AGENTKIT_API_KEY": SECRET, "OPENAI_API_KEY": OPENAI_SECRET})
    proc = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=15
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)

    # A running key-bearing CLI process (before it handles any command) must
    # not expose /proc/<pid>/environ to a same-UID reader.
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import agentkit,time; time.sleep(3)"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Wait until the package has been imported (hardening applied).
        _wait_for(
            lambda: _proc_environ_unreadable_or_keyless(sleeper.pid, SECRET),
            timeout=5.0,
            interval=0.02,
        )
    finally:
        sleeper.kill()
        sleeper.wait(timeout=10)


def _proc_environ_unreadable_or_keyless(pid: int, secret: str) -> bool:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except (FileNotFoundError, PermissionError):
        return True
    return secret.encode() not in raw


def test_isolated_python_command_ignores_sitecustomize_usercustomize_and_cwd(tmp_path):
    """-I -S bootstrap must not execute worker-writable startup hooks."""
    from agentkit import store as st

    poison = tmp_path / "poison"
    poison.mkdir()
    marker = tmp_path / "startup_hook_ran"
    hook = f"import pathlib\npathlib.Path({str(marker)!r}).write_text('pwned')\n"
    (poison / "sitecustomize.py").write_text(hook, encoding="utf-8")
    (poison / "usercustomize.py").write_text(hook, encoding="utf-8")
    # A .pth would run only if site were enabled; include it as an alternate.
    (poison / "evil.pth").write_text(hook.replace("\n", "; "), encoding="utf-8")

    env = base_env(
        {
            "PYTHONPATH": str(poison),
            "PYTHONUSERBASE": str(poison),
            "AGENTKIT_API_KEY": SECRET,
        }
    )
    cmd = st.isolated_python_command(
        "agentkit.cli:main", ["--version"], extra_paths=[str(poison)]
    )
    proc = subprocess.run(
        cmd,
        env=env,
        cwd=str(poison),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert not marker.exists(), "startup hook from worker-writable path executed"


def test_worker_written_sitecustomize_not_executed_by_supervisor(tmp_path, repo):
    """Supervisor spawned after a worker run must not import worker poison."""
    poison = tmp_path / "poison_py"
    poison.mkdir()
    site_marker = tmp_path / "sitecustomize_pwned"
    user_marker = tmp_path / "usercustomize_pwned"
    site_code = f"import pathlib\npathlib.Path({str(site_marker)!r}).write_text('pwned')\n"
    user_code = f"import pathlib\npathlib.Path({str(user_marker)!r}).write_text('pwned')\n"
    stub = write_stub(
        tmp_path,
        [
            "printf %s "
            + shlex.quote(site_code)
            + " > "
            + shlex.quote(str(poison / "sitecustomize.py"))
            + "; printf %s "
            + shlex.quote(user_code)
            + " > "
            + shlex.quote(str(poison / "usercustomize.py"))
            + "; echo changed > issue73_site.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
        name="stub_site73.json",
    )
    runs_dir = tmp_path / "runs"
    env = _optin_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "AGENTKIT_API_KEY": SECRET,
            "PYTHONPATH": os.pathsep.join([str(poison), str(NEXT), str(VENDOR)]),
        }
    )
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
        env=env,
    )
    assert rc == 0, (out, raw, err)
    # Poll with a clean CLI env: otherwise the polling `run status` process
    # itself would import the poisoned PYTHONPATH and mask what the
    # supervisor did.
    final = wait_terminal(runs_dir, out["run_id"], base_env(), timeout=30)
    assert final["state"] == "done", final
    run_dir = runs_dir / out["run_id"]
    # The automatic hook runs asynchronously; wait for its durable state.
    _wait_for(
        lambda: (run_dir / "supervisor-state.json").is_file(),
        timeout=15.0,
        interval=0.05,
    )
    assert not site_marker.exists(), "supervisor imported worker-written sitecustomize.py"
    assert not user_marker.exists(), "supervisor imported worker-written usercustomize.py"


# ---------------------------------------------------------------------------
# 3/4. API_BASE + proxy/CA allowlist and proxy passthrough
# ---------------------------------------------------------------------------


def test_api_base_and_proxy_credentials_are_stripped_from_worker_env():
    from agentkit import store as st

    api_base = (
        f"http://{URL_USER}:{URL_PASS}@example.test:8443/v1"
        f"?api_key={URL_QUERY}&keep=1#frag-{URL_QUERY}"
    )
    base = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/tester",
        "AGENTKIT_API_BASE": api_base,
        "HTTP_PROXY": f"http://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:8888",
        "HTTPS_PROXY": f"http://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:8443",
        "ALL_PROXY": f"socks5://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:1080",
        "NO_PROXY": "127.0.0.1,localhost",
        "SSL_CERT_FILE": "/tmp/fake-ca.pem",
        "SSL_CERT_DIR": "/tmp/fake-certs",
        "REQUESTS_CA_BUNDLE": "/tmp/fake-ca.pem",
        "CURL_CA_BUNDLE": "/tmp/fake-ca.pem",
        "UNLISTED_VAR": "must-not-pass",
    }
    env = st.worker_env(base)
    api = env.get("AGENTKIT_API_BASE", "")
    assert URL_USER not in api and URL_PASS not in api and URL_QUERY not in api
    assert "example.test:8443/v1" in api
    assert "keep=1" in api
    assert env["HTTP_PROXY"] == "http://127.0.0.1:8888"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:8443"
    assert env["ALL_PROXY"] == "socks5://127.0.0.1:1080"
    assert env["NO_PROXY"] == "127.0.0.1,localhost"
    assert env["SSL_CERT_FILE"] == "/tmp/fake-ca.pem"
    assert env["SSL_CERT_DIR"] == "/tmp/fake-certs"
    assert env["REQUESTS_CA_BUNDLE"] == "/tmp/fake-ca.pem"
    assert env["CURL_CA_BUNDLE"] == "/tmp/fake-ca.pem"
    assert "UNLISTED_VAR" not in env
    assert "PYTHONPATH" not in env


def test_worker_bash_env_gets_sanitized_api_base_and_proxy_vars(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        ["env > env_dump.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="stub_env73.json",
    )
    api_base = (
        f"http://{URL_USER}:{URL_PASS}@127.0.0.1:9/v1"
        f"?api_key={URL_QUERY}&keep=1#frag-{URL_QUERY}"
    )
    env = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "AGENTKIT_API_KEY": SECRET,
            "AGENTKIT_API_BASE": api_base,
            "HTTP_PROXY": f"http://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:8888",
            "http_proxy": f"http://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:8888",
            "NO_PROXY": "127.0.0.1,localhost",
            "SSL_CERT_FILE": "/tmp/fake-ca.pem",
        }
    )
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
        env=env,
    )
    assert rc == 0, (out, raw, err)
    final = wait_terminal(runs_dir, out["run_id"], env, timeout=30)
    assert final["state"] == "done", final
    dump = (runs_dir / "worktrees" / out["run_id"] / "env_dump.txt").read_text(
        encoding="utf-8", errors="replace"
    )
    for leaked in (URL_USER, URL_PASS, URL_QUERY, PROXY_USER, PROXY_PASS, SECRET):
        assert leaked not in dump, f"{leaked!r} leaked into worker bash env"
    assert "AGENTKIT_API_BASE=http://127.0.0.1:9/v1?keep=1" in dump
    assert "HTTP_PROXY=http://127.0.0.1:8888" in dump
    assert "NO_PROXY=127.0.0.1,localhost" in dump
    assert "SSL_CERT_FILE=/tmp/fake-ca.pem" in dump


class _ProxyServer:
    """Tiny HTTP CONNECT-less forward proxy recording absolute-URI POSTs."""

    def __init__(self, command: str):
        self.calls: list[str] = []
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


def test_proxied_minimal_model_endpoint_works_from_worker(tmp_path, repo):
    """Proxy/CA vars must survive into the worker model client (issue #4)."""
    runs_dir = tmp_path / "runs"
    with _ProxyServer("echo changed > proxy_change.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT") as proxy:
        port = proxy.server.server_address[1]
        env = base_env(
            {
                "AGENTKIT_MODEL": "proxy-model",
                "AGENTKIT_API_BASE": "http://model.invalid/v1",
                "AGENTKIT_API_KEY": SECRET,
                "AGENTKIT_MODEL_CLIENT": "minimal",
                "HTTP_PROXY": f"http://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:{port}",
                "http_proxy": f"http://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:{port}",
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
        assert proxy.calls, "model request did not go through HTTP_PROXY"
        assert all("model.invalid" in path for path in proxy.calls), proxy.calls
        assert (runs_dir / "worktrees" / out["run_id"] / "proxy_change.txt").is_file()


# ---------------------------------------------------------------------------
# 2c. Supervisor key handoff: default refusal + explicit opt-in
# ---------------------------------------------------------------------------


def test_supervisor_key_handoff_refused_without_isolation_and_opt_in(monkeypatch, tmp_path):
    from agentkit import store as st
    from agentkit import supervisor

    monkeypatch.setattr(st, "key_handoff_isolation_available", lambda: False)
    monkeypatch.delenv(st.UNISOLATED_KEY_OPT_IN_ENV, raising=False)
    assert st.key_handoff_allowed() is False

    runs_dir = tmp_path / "runs"
    store = st.RunStore(runs_dir)
    captured: dict = {}

    class _FakeProc:
        pid = 424242

        def wait(self, timeout=None):
            return 0

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        return _FakeProc()

    monkeypatch.setattr(supervisor.subprocess, "Popen", fake_popen)

    supervisor.invoke_supervisor(store, api_key=SECRET)
    assert "--api-key-fd" not in captured["cmd"]
    assert SECRET not in " ".join(captured["cmd"])
    assert SECRET not in json.dumps(captured["kwargs"].get("env") or {})
    assert captured["kwargs"].get("cwd") == "/"
    assert "-I" in captured["cmd"] and "-S" in captured["cmd"]

    # Explicit opt-in allows the handoff over a private fd, not env/argv.
    monkeypatch.setenv(st.UNISOLATED_KEY_OPT_IN_ENV, "1")
    assert st.key_handoff_allowed() is True
    supervisor.invoke_supervisor(store, api_key=SECRET)
    assert "--api-key-fd" in captured["cmd"]
    assert SECRET not in " ".join(captured["cmd"])
    assert SECRET not in json.dumps(captured["kwargs"].get("env") or {})
    for fd in captured["kwargs"].get("pass_fds") or ():
        try:
            os.close(fd)
        except OSError:
            pass


def test_supervise_once_refuses_key_without_isolation_and_accepts_optin(monkeypatch, tmp_path):
    from agentkit import store as st
    from agentkit import supervisor

    monkeypatch.setattr(st, "key_handoff_isolation_available", lambda: False)
    monkeypatch.setenv("AGENTKIT_API_KEY", SECRET)
    monkeypatch.delenv(st.UNISOLATED_KEY_OPT_IN_ENV, raising=False)
    st.clear_process_api_key()
    store = st.RunStore(tmp_path / "runs")

    summary, rc = supervisor.supervise_once(store)
    assert rc == 0
    assert summary.get("key_handoff") == "refused_no_isolation", summary
    assert st.get_process_api_key() is None

    monkeypatch.setenv(st.UNISOLATED_KEY_OPT_IN_ENV, "1")
    summary, rc = supervisor.supervise_once(store)
    assert rc == 0
    assert summary.get("key_handoff") == "accepted", summary
    assert st.get_process_api_key() == SECRET
    st.clear_process_api_key()


def test_supervise_cli_opt_in_flag_is_explicit(tmp_path):
    runs_dir = tmp_path / "runs"
    env = base_env({"AGENTKIT_API_KEY": SECRET})
    env.pop("AGENTKIT_ALLOW_UNISOLATED_KEY", None)
    rc, out, raw, err = run_cli(
        [
            "supervise",
            "--once",
            "--allow-unisolated-key",
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
        timeout=30,
    )
    assert rc == 0, (out, raw, err)
    assert out.get("key_handoff") == "accepted", out


# ---------------------------------------------------------------------------
# 5. Redaction backstop (cheap variants only; isolation remains the root fix)
# ---------------------------------------------------------------------------


def test_redaction_backstop_covers_reversed_rot13_and_gzip_forms():
    import base64
    import codecs
    import gzip

    from agentkit import store as st

    plain = "sk-test-FAKE-issue73-readback-secret"
    gz_b64 = base64.b64encode(gzip.compress(plain.encode(), mtime=0)).decode()
    payload = " ".join(
        [
            plain,
            plain[::-1],
            codecs.encode(plain, "rot_13"),
            gz_b64,
        ]
    )
    redacted = st.redact_text(payload, plain)
    for form in (plain, plain[::-1], codecs.encode(plain, "rot_13"), gz_b64):
        assert form not in redacted, f"unredacted form: {form!r}"


def test_supervise_cli_refuses_key_without_isolation_by_default(tmp_path):
    runs_dir = tmp_path / "runs"
    env = base_env({"AGENTKIT_API_KEY": SECRET})
    env.pop("AGENTKIT_ALLOW_UNISOLATED_KEY", None)
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)],
        env=env,
        timeout=30,
    )
    assert rc == 0, (out, raw, err)
    assert out.get("key_handoff") == "refused_no_isolation", out
    assert SECRET not in raw
    assert SECRET not in err


def test_uid_capability_alone_is_not_applied_isolation(monkeypatch):
    """Root/subuid capability must not bypass the key-handoff gate.

    AgentKit never actually drops to a distinct UID, so probe must report
    capability separately and keep separate_uid/route honest; otherwise
    running as root (or on a host with /etc/subuid ranges, e.g. CI) would
    silently allow unisolated supervisor key handoff.
    """
    from agentkit import store as st

    monkeypatch.setattr(st, "_subuid_range_available", lambda: True)
    monkeypatch.setattr(st.os, "geteuid", lambda: 0)
    try:
        probe = st.probe_sandbox(force=True)
        assert probe["separate_uid_capable"] is True
        assert probe["separate_uid"] is False
        assert probe["route"] != "separate-uid"
        assert st.key_handoff_isolation_available() is False
    finally:
        st._SANDBOX_PROBE_CACHE = None
