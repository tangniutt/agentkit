"""Issue #112 (round 6 slice A): holder key-boundary regressions.

K1 holder startup/seal ordering, K2 holder sys.path contamination, K3
read-only manager CLI must not require or expose the real API key.
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agentkit import key_holder, runner, store
from conftest import base_env, run_cli, write_stub

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pipe(data: bytes | None = None) -> tuple[int, int]:
    r, w = os.pipe()
    if data is not None:
        os.write(w, data)
        os.close(w)
        w = -1
    return r, w


def _read_fd_all(fd: int) -> bytes:
    chunks = []
    while True:
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        chunks.append(chunk)
    try:
        os.close(fd)
    except OSError:
        pass
    return b"".join(chunks)


def test_k1_seal_failure_is_fail_closed(monkeypatch, tmp_path):
    """A holder that cannot seal must refuse to run and never read the secret."""
    secret_r, secret_w = _pipe(b'{"api_key":"fake-k1-secret"}')
    ready_r, ready_w = os.pipe()
    ctrl_r, ctrl_w = _pipe(b"")
    reads: list[int] = []
    real_read = key_holder._read_all_fd

    def _recording_read(fd, *a, **kw):
        reads.append(int(fd))
        return real_read(fd, *a, **kw)

    monkeypatch.setattr(key_holder, "_seal_process", lambda: False)
    monkeypatch.setattr(key_holder, "_read_all_fd", _recording_read)
    rc = key_holder.main(
        [
            "--upstream", "https://example.invalid/v1",
            "--secret-fd", str(secret_r),
            "--ready-fd", str(ready_w),
            "--control-fd", str(ctrl_r),
        ]
    )
    ready = _read_fd_all(ready_r)
    assert rc != 0, "seal failure must fail closed"
    assert not reads, "secret fd must not be read when sealing fails"
    assert b"HOLDER_READY" not in ready
    assert b"fake-k1-secret" not in ready
    for fd in (secret_w, ctrl_w):
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def test_k1_seal_precedes_secret_read_and_ready_signal(monkeypatch):
    """Ordering contract: seal -> HOLDER_READY -> read secret, never reversed."""
    events: list[str] = []
    secret_r, secret_w = _pipe(b'{"api_key":"fake-k1-order","holder_token":"fake-holder-token"}')
    ready_r, ready_w = os.pipe()
    # EOF on control means no worker -> holder exits after ready handshake.
    ctrl_r, ctrl_w = _pipe(b"")

    def _seal():
        events.append("seal")
        return True

    def _read_all(fd, *a, **kw):
        events.append("read_secret")
        return _read_fd_all(fd)

    class _FakeHolder:
        port = 1
        base_url = "http://127.0.0.1:1"

        def __init__(self, *a, **kw):
            pass

        def start(self):
            return self.base_url

        def stop(self):
            pass

        def configure_secret(self, *a, **kw):
            events.append("configure_secret")

    monkeypatch.setattr(key_holder, "_seal_process", _seal)
    monkeypatch.setattr(key_holder, "_get_dumpable", lambda: 0)
    monkeypatch.setattr(key_holder, "_read_all_fd", _read_all)
    monkeypatch.setattr(key_holder, "KeyHolder", _FakeHolder)
    rc = key_holder.main(
        [
            "--upstream", "https://example.invalid/v1",
            "--secret-fd", str(secret_r),
            "--ready-fd", str(ready_w),
            "--control-fd", str(ctrl_r),
        ]
    )
    ready = _read_fd_all(ready_r)
    assert rc == 0
    assert events[:2] == ["seal", "read_secret"], f"seal must precede secret read, got {events}"
    assert b"HOLDER_READY" in ready
    assert b"fake-k1-order" not in ready
    for fd in (secret_w, ctrl_w):
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def test_k1_traced_holder_refuses(monkeypatch):
    """A traced holder must fail closed rather than load the key."""
    secret_r, secret_w = _pipe(b'{"api_key":"fake-k1-trace"}')
    ready_r, ready_w = os.pipe()
    ctrl_r, ctrl_w = _pipe(b"")
    events: list[str] = []

    def _seal():
        events.append("seal")
        return True

    monkeypatch.setattr(key_holder, "_seal_process", _seal)
    monkeypatch.setattr(key_holder, "_get_dumpable", lambda: 0)
    monkeypatch.setattr(key_holder, "_is_traced", lambda: True)
    monkeypatch.setattr(
        key_holder,
        "_read_all_fd",
        lambda *a, **kw: events.append("read_secret") or b'{"api_key":"x"}',
    )
    rc = key_holder.main(
        [
            "--upstream", "https://example.invalid/v1",
            "--secret-fd", str(secret_r),
            "--ready-fd", str(ready_w),
            "--control-fd", str(ctrl_r),
        ]
    )
    ready = _read_fd_all(ready_r)
    assert rc != 0
    assert "read_secret" not in events
    assert b"HOLDER_READY" not in ready
    for fd in (secret_w, ctrl_w):
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def test_k2_holder_command_never_loads_from_workspace(tmp_path):
    """The holder entrypoint must not use cwd/repo/package root on sys.path."""
    cmd = runner._holder_command(
        upstream="https://api.example.invalid/v1",
        secret_fd=3,
        ready_fd=4,
        control_fd=5,
        max_requests=10,
        max_bytes=1024,
        wall_seconds=1.0,
        runs_dir=tmp_path,
        run_id="run-1",
    )
    joined = " ".join(cmd)
    assert "agentkit.key_holder" not in joined, "holder module must not be imported from repo path"
    assert str(REPO_ROOT) not in joined, "repo/package path must not be on holder command line"
    assert "-I" in cmd
    assert "-S" in cmd
    assert "-B" in cmd


# ---------------------------------------------------------------------------
# Shared real-holder harness (default holder path, never a stub transcript and
# never AGENTKIT_ALLOW_UNISOLATED_KEY).
# ---------------------------------------------------------------------------

FAKE_KEY = "sk-issue112-fake-credential-not-real"


def _start_real_holder(tmp_path, monkeypatch, *, upstream="http://127.0.0.1:9/v1"):
    monkeypatch.delenv("AGENTKIT_ALLOW_UNISOLATED_KEY", raising=False)
    monkeypatch.delenv("AGENTKIT_STUB_TRANSCRIPT", raising=False)
    runs_dir = tmp_path / "runs"
    store_obj = store.RunStore(runs_dir)
    store_obj.ensure()
    run_id = "r112-holder"
    run_dir = store_obj.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "brief.json").write_text(
        json.dumps({"run_id": run_id, "model": "issue112-model"}),
        encoding="utf-8",
    )
    (run_dir / "status.json").write_text(
        json.dumps({"run_id": run_id, "state": "running", "key_mode": "holder"}),
        encoding="utf-8",
    )
    proc, info, ctrl_w = runner._spawn_holder(
        store_obj,
        run_id,
        api_key=FAKE_KEY,
        upstream=upstream,
        brief={"model": "issue112-model"},
    )
    return store_obj, run_id, proc, info, ctrl_w


def _stop_holder(proc, ctrl_w):
    if ctrl_w is not None:
        try:
            os.close(ctrl_w)
        except OSError:
            pass
    runner._terminate_holder_process(proc)
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def _http_post(base_url: str, body: dict, headers: dict | None = None):
    import http.client

    port = int(base_url.rsplit(":", 1)[1].split("/", 1)[0])
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    try:
        conn.request("POST", "/v1/chat/completions", body=json.dumps(body), headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, data
    finally:
        conn.close()


def test_k1_manager_does_not_prefill_secret_pipe_before_holder_exec(tmp_path, monkeypatch):
    """At holder exec time every inherited FIFO must be empty (no secret yet)."""
    import select
    import stat

    seen: dict = {}
    real_spawn = runner._spawn_detached

    def _spy(cmd, cwd, env, log_path, pass_fds=()):
        readable = []
        for fd in pass_fds:
            try:
                mode = os.fstat(fd).st_mode
            except OSError:
                continue
            if stat.S_ISFIFO(mode):
                ready, _, _ = select.select([fd], [], [], 0)
                if ready:
                    readable.append(fd)
        seen["readable_fifos"] = readable
        seen["cmd"] = list(cmd)
        seen["env"] = dict(env)
        return real_spawn(cmd, cwd, env, log_path, pass_fds=pass_fds)

    monkeypatch.setattr(runner, "_spawn_detached", _spy)
    _, _, proc, info, ctrl_w = _start_real_holder(tmp_path, monkeypatch)
    try:
        assert seen.get("readable_fifos") == [], (
            "manager pre-filled a secret pipe before holder exec/seal: "
            f"{seen.get('readable_fifos')}"
        )
        assert info.get("ready") == "HOLDER_READY", info
        assert info.get("sealed") is True, info
        assert FAKE_KEY not in json.dumps(seen.get("env", {})), seen.get("env")
        assert all(FAKE_KEY not in str(a) for a in seen.get("cmd", [])), seen.get("cmd")
    finally:
        _stop_holder(proc, ctrl_w)


def test_k2_real_holder_sys_path_is_stdlib_only(tmp_path, monkeypatch):
    _, _, proc, info, ctrl_w = _start_real_holder(tmp_path, monkeypatch)
    try:
        paths = info.get("sys_path")
        assert isinstance(paths, list) and paths, info
        repo = os.path.realpath(str(REPO_ROOT))
        for raw in paths:
            real = os.path.realpath(str(raw))
            assert real not in ("", repo, os.path.join(repo, "vendor")), paths
            assert not real.startswith(repo + os.sep), f"worker-writable path on holder sys.path: {paths}"
            assert "site-packages" not in real and "dist-packages" not in real, paths
            assert "__pycache__" not in real, paths
        origin = str(info.get("holder_code_origin") or "")
        assert origin, "holder must report a sealed/non-repo code origin"
        assert origin.startswith("memfd:"), origin
        assert str(REPO_ROOT) not in origin, origin
    finally:
        _stop_holder(proc, ctrl_w)


@pytest.mark.parametrize("variant", ["source", "pyc"])
def test_k2_planted_winreg_and_winapi_never_execute_in_holder(
    tmp_path, monkeypatch, variant
):
    """Both source plants and timestamp-aligned cached bytecode must stay dead."""
    import importlib.util
    import py_compile

    poison = tmp_path / "poison"
    poison.mkdir()
    # Simulate a worker-writable package root that the old holder put on sys.path.
    (poison / "agentkit").symlink_to(REPO_ROOT / "agentkit", target_is_directory=True)
    (poison / "vendor").symlink_to(REPO_ROOT / "vendor", target_is_directory=True)
    marker = tmp_path / "planted.marker"
    for module in ("winreg", "_winapi"):
        body = f"open({str(marker)!r}, 'a').write({module!r})\n"
        src = poison / f"{module}.py"
        if variant == "source":
            src.write_text(body, encoding="utf-8")
            continue
        malicious = body + "#" + "x" * 240 + "\n"
        src.write_text(malicious, encoding="utf-8")
        stamp = 1_700_000_000
        os.utime(src, (stamp, stamp))
        cfile = Path(importlib.util.cache_from_source(str(src)))
        cfile.parent.mkdir(parents=True, exist_ok=True)
        py_compile.compile(str(src), cfile=str(cfile), doraise=True)
        # Same size + timestamp, different safe source: timestamp pyc still wins.
        safe = "# safe\n" + "y" * (len(malicious) - 7)
        assert len(safe) == len(malicious)
        src.write_text(safe, encoding="utf-8")
        os.utime(src, (stamp, stamp))

    monkeypatch.setattr(store, "next_dir_of_package", lambda: poison)
    _, _, proc, info, ctrl_w = _start_real_holder(tmp_path, monkeypatch)
    try:
        assert info.get("sealed") is True, info
        assert not marker.exists(), (
            f"planted {variant} winreg/_winapi executed in holder: "
            f"{marker.read_text(encoding='utf-8', errors='replace')}"
        )
    finally:
        _stop_holder(proc, ctrl_w)


def test_k1_bwrap_uses_new_pid_namespace(monkeypatch):
    """Issue #117: never enter a PID namespace even when its probe works.

    The historical function name is kept, but the corrected contract is the
    opposite: host-visible PIDs are required so timeout/cancel/finalize can
    identify and kill the bwrap process and every descendant.
    """
    from agentkit import doctor

    probe = {
        "unprivileged_userns": True,
        "bwrap": "/usr/bin/bwrap",
        "bwrap_version": "bwrap 0.9",
        "bwrap_basic": True,
        "bwrap_proc_mount": True,
        "nsjail": "",
        "separate_uid": False,
        "route": "bubblewrap",
    }
    monkeypatch.setattr(store, "probe_sandbox", lambda: dict(probe))
    monkeypatch.setattr(doctor, "probe_sandbox", lambda: dict(probe))
    cmd = store.sandbox_command(["true"])
    assert cmd and cmd[0] == "/usr/bin/bwrap", cmd
    assert "--unshare-pid" not in cmd, cmd
    assert "--proc" not in cmd, cmd
    assert cmd[-2:] == ["--", "true"], cmd
    status = store.sandbox_status()
    assert status["route"] == "bubblewrap", status
    assert status["pid_namespace"] is False, status
    assert status["degraded"] is True, status
    assert "pid-namespace-unavailable" in status["degraded_reason"], status
    warning = doctor._sandbox_warning()
    assert "pid-namespace=no" in warning, warning
    assert "degraded=yes" in warning, warning


def test_k1_bwrap_drops_pidns_when_proc_mount_unavailable(monkeypatch):
    """An unmountable procfs must fall back to the pre-salvage bwrap argv."""
    monkeypatch.setattr(
        store,
        "probe_sandbox",
        lambda: {
            "bwrap": "/usr/bin/bwrap",
            "bwrap_basic": True,
            "bwrap_proc_mount": False,
        },
    )
    cmd = store.sandbox_command(["true"])
    assert cmd and cmd[0] == "/usr/bin/bwrap", cmd
    assert "--unshare-pid" not in cmd, cmd
    assert "--proc" not in cmd, cmd
    assert cmd[-2:] == ["--", "true"], cmd


def test_k1_bwrap_proc_fallback_reports_degraded_status(monkeypatch):
    """Procfs fallback must be surfaced, never silently claimed as full isolation."""
    from agentkit import doctor

    probe = {
        "unprivileged_userns": True,
        "bwrap": "/usr/bin/bwrap",
        "bwrap_version": "bwrap 0.9",
        "bwrap_basic": True,
        "bwrap_proc_mount": False,
        "nsjail": "",
        "separate_uid": False,
        "route": "bubblewrap",
    }
    monkeypatch.setattr(store, "probe_sandbox", lambda: dict(probe))
    status = store.sandbox_status()
    assert status["route"] == "bubblewrap", status
    assert status["pid_namespace"] is False, status
    assert status["degraded"] is True, status
    assert "pid" in str(status.get("degraded_reason", "")).lower(), status
    warning = doctor._sandbox_warning()
    assert "degraded" in warning.lower(), warning
    assert "pid" in warning.lower(), warning


def test_k3_readonly_cli_never_loads_or_keeps_api_key(monkeypatch, tmp_path):
    from agentkit import cli

    for name in ("AGENTKIT_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, "fake-readonly-key-issue112")

    calls: list[tuple] = []

    def _must_not_read(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("read-only CLI loaded an API key")

    monkeypatch.setattr(store, "set_process_api_key", _must_not_read)
    monkeypatch.setattr(store, "get_process_api_key", lambda: None)
    for cmd_name in ("cmd_run_list", "cmd_run_status", "cmd_run_result", "cmd_run_cancel"):
        monkeypatch.setattr(cli, cmd_name, lambda ns: 0)

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    invocations = [
        ["run", "status", "r1", "--runs-dir", str(runs_dir)],
        ["run", "result", "r1", "--runs-dir", str(runs_dir)],
        ["run", "list", "--runs-dir", str(runs_dir)],
        ["run", "cancel", "r1", "--runs-dir", str(runs_dir)],
    ]
    for argv in invocations:
        assert cli.main(argv) == 0, argv
    assert calls == [], f"read-only commands touched the key: {calls}"
    assert "AGENTKIT_API_KEY" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ


def test_k3_readonly_cli_works_without_any_key_env(tmp_path):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    env = base_env()
    env.pop("AGENTKIT_ALLOW_UNISOLATED_KEY", None)
    env.pop("AGENTKIT_API_KEY", None)
    env.pop("OPENAI_API_KEY", None)
    rc, out, raw, err = run_cli(["run", "list", "--runs-dir", str(runs_dir)], env=env)
    assert rc == 0, (raw, err)
    assert out == {"runs": []}, out


def test_k3_docs_warn_against_exporting_api_key_in_long_lived_shells():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8").lower()
    security = (REPO_ROOT / "docs" / "SECURITY.md").read_text(encoding="utf-8").lower()
    for name, text in (("README.md", readme), ("docs/SECURITY.md", security)):
        assert "long-lived" in text or "long lived" in text, name
        assert "agentkit_api_key" in text, name
        assert ("do not export" in text or "don't export" in text or "never export" in text), name
        assert "status" in text and "list" in text, name


def test_m1_holder_requires_per_run_caller_token():
    from agentkit.key_holder import KeyHolder

    holder = KeyHolder("http://127.0.0.1:9/v1", "fake-real-key", pinned_model="m")
    base_url = holder.start()
    try:
        body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        assert _http_post(base_url, body)[0] == 403, "missing token must be 403"
        assert (
            _http_post(base_url, body, {"Authorization": "Bearer agentkit-holder-dummy"})[0]
            == 403
        ), "fixed dummy key alone must be 403"
        assert (
            _http_post(base_url, body, {"Authorization": "Bearer wrong-token"})[0] == 403
        ), "wrong token must be 403"
        token = getattr(holder, "caller_token", None)
        assert token and token != "agentkit-holder-dummy"
        assert len(token) >= 32, token
        assert re.fullmatch(r"agentkit-holder-[A-Za-z0-9_-]{16,}", token), token
        # Per-run tokens are random, not a fixed public dummy.
        other = KeyHolder("http://127.0.0.1:9/v1", "fake-real-key")
        assert other.caller_token and other.caller_token != token
        assert re.fullmatch(
            r"agentkit-holder-[A-Za-z0-9_-]{16,}", other.caller_token
        ), other.caller_token
        # Valid caller token is accepted; the unreachable pinned upstream -> 502.
        assert (
            _http_post(base_url, body, {"Authorization": f"Bearer {token}"})[0] == 502
        )
    finally:
        holder.stop()


def test_m3_holder_pins_model_n_and_max_tokens():
    from agentkit.key_holder import KeyHolder

    holder = KeyHolder(
        "http://127.0.0.1:9/v1",
        "fake-real-key",
        pinned_model="pinned-model",
        max_tokens_cap=128,
    )
    base_url = holder.start()
    try:
        token = getattr(holder, "caller_token", None)
        assert token
        auth = {"Authorization": f"Bearer {token}"}
        base = {
            "model": "pinned-model",
            "messages": [{"role": "user", "content": "hi"}],
        }
        assert _http_post(base_url, {**base, "model": "swapped-model"}, auth)[0] in (400, 403)
        assert _http_post(base_url, {**base, "n": 2}, auth)[0] in (400, 403)
        assert _http_post(base_url, {**base, "max_tokens": 10_000_000}, auth)[0] in (400, 403)
        assert _http_post(
            base_url, {**base, "max_completion_tokens": 10_000_000}, auth
        )[0] in (400, 403)
        # Within caps: accepted and forwarded to the (unreachable) upstream -> 502.
        assert _http_post(base_url, {**base, "n": 1, "max_tokens": 128}, auth)[0] == 502
    finally:
        holder.stop()


def test_m2_no_yama_warns_by_default_and_strict_refuses(monkeypatch):
    from agentkit.store import EnvError

    monkeypatch.setattr(runner, "read_ptrace_scope", lambda *_a, **_k: 0)
    info = runner._apply_ptrace_scope_policy(False)
    assert info.get("ptrace_scope") == 0
    assert "ptrace_scope=0" in str(info.get("ptrace_scope_warning") or "")
    with pytest.raises(EnvError, match="ptrace_scope=0"):
        runner._apply_ptrace_scope_policy(True)


# ---------------------------------------------------------------------------
# Issue #112 adversarial review round 8, items 1-2.
# ---------------------------------------------------------------------------


def test_a8_item1_bootstrap_sets_and_verifies_dumpable_before_code_read():
    src = runner._HOLDER_BOOTSTRAP
    assert "ctypes" in src
    set_pos = src.find("PR_SET_DUMPABLE")
    get_pos = src.find("PR_GET_DUMPABLE")
    read_pos = src.find("os.read(fd")
    assert set_pos >= 0, "bootstrap must set PR_SET_DUMPABLE"
    assert get_pos >= 0, "bootstrap must verify PR_GET_DUMPABLE"
    assert read_pos >= 0, "bootstrap must read the code fd"
    assert set_pos < read_pos, "dumpable must be cleared before code fd read"
    assert get_pos < read_pos, "dumpable must be verified before code fd read"
    assert "raise SystemExit(2)" in src


def _spawn_holder_expect_reject(monkeypatch, tmp_path, ready, *, tracer_pid=0):
    fake_key = "sk-a8-fake-credential-not-real"
    runs_dir = tmp_path / "runs"
    store_obj = store.RunStore(runs_dir)
    store_obj.ensure()
    run_id = "r8-bad-ready"
    run_dir = store_obj.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    code_fd = os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(runner, "_holder_source_memfd", lambda: (code_fd, "0" * 64))

    procs = []

    class _FakeProc:
        pid = 424242

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def _fake_spawn(*args, **kwargs):
        proc = _FakeProc()
        procs.append(proc)
        return proc

    monkeypatch.setattr(runner, "_spawn_detached", _fake_spawn)

    def _fake_read_ready(fd):
        try:
            return dict(ready)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    monkeypatch.setattr(runner, "_read_ready_pipe", _fake_read_ready)
    killed = []
    monkeypatch.setattr(runner, "_terminate_holder_process", lambda p: killed.append(p))
    monkeypatch.setattr(runner, "_holder_tracer_pid", lambda pid: tracer_pid)

    writes = []
    real_write = os.write

    def _recording_write(fd, data):
        writes.append(bytes(data))
        return real_write(fd, data)

    monkeypatch.setattr(runner.os, "write", _recording_write)
    with pytest.raises(runner.EnvError):
        runner._spawn_holder(
            store_obj,
            run_id,
            api_key=fake_key,
            upstream="http://127.0.0.1:9/v1",
            brief={},
        )
    assert procs, "fake holder was never spawned"
    assert killed and all(p is procs[0] for p in killed), "unsafe holder must be killed"
    assert not any(fake_key.encode() in chunk for chunk in writes), "secret must not be sent"


@pytest.mark.parametrize(
    "case",
    ["worktree_sys_path", "repo_sys_path", "vendor_sys_path", "sealed_false", "tracer_nonzero"],
)
def test_a8_item1_manager_rejects_unsafe_ready_payload(monkeypatch, tmp_path, case):
    stdlib = str(Path(sys.base_prefix) / "lib")
    ready = {
        "ready": "HOLDER_READY",
        "sealed": True,
        "port": 12345,
        "base_url": "http://127.0.0.1:12345",
        "sys_path": [stdlib],
        "holder_code_origin": "memfd:agentkit-key-holder",
    }
    tracer_pid = 0
    if case == "worktree_sys_path":
        ready["sys_path"] = [stdlib, str(REPO_ROOT / "worktrees" / "fake-worktree")]
    elif case == "repo_sys_path":
        ready["sys_path"] = [stdlib, str(REPO_ROOT)]
    elif case == "vendor_sys_path":
        ready["sys_path"] = [stdlib, str(REPO_ROOT / "vendor" / "lib")]
    elif case == "sealed_false":
        ready["sealed"] = False
    elif case == "tracer_nonzero":
        tracer_pid = 7
    _spawn_holder_expect_reject(monkeypatch, tmp_path, ready, tracer_pid=tracer_pid)


def test_a8_item2_memfd_create_requests_allow_sealing(monkeypatch):
    real_create = getattr(os, "memfd_create", None)
    assert real_create is not None
    seen: list[int] = []

    def _fake_memfd(name, flags=0):
        seen.append(flags)
        return real_create(name, flags)

    monkeypatch.setattr(runner.os, "memfd_create", _fake_memfd)
    fd, _digest = runner._holder_source_memfd()
    try:
        assert seen, "memfd_create was not called"
        assert (seen[0] & 2) == 2, f"MFD_ALLOW_SEALING missing from flags {seen[0]}"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def test_a8_item2_f_add_seals_failure_raises_env_error(monkeypatch):
    import errno
    import fcntl

    real_create = os.memfd_create
    created: list[int] = []

    def _fake_memfd(name, flags=0):
        fd = real_create(name, flags)
        created.append(fd)
        return fd

    monkeypatch.setattr(runner.os, "memfd_create", _fake_memfd)
    real_fcntl = fcntl.fcntl

    def _bad_fcntl(fd, cmd, arg):
        if cmd == 1033:
            raise OSError(errno.EINVAL, "fake F_ADD_SEALS failure")
        return real_fcntl(fd, cmd, arg)

    monkeypatch.setattr(fcntl, "fcntl", _bad_fcntl)
    with pytest.raises(runner.EnvError):
        runner._holder_source_memfd()
    assert created, "memfd was not created"
    with pytest.raises(OSError):
        os.fstat(created[0])


def test_a8_item2_bootstrap_closes_code_fd_after_read():
    src = runner._HOLDER_BOOTSTRAP
    read_pos = src.find("os.read(fd")
    close_pos = src.find("os.close(fd)")
    assert read_pos >= 0
    assert close_pos > read_pos, "bootstrap must close the code fd after reading it"


def _a9_valid_ready() -> dict:
    return {
        "ready": "HOLDER_READY",
        "sealed": True,
        "port": 12345,
        "base_url": "http://127.0.0.1:12345",
        "sys_path": [str(Path(sys.base_prefix) / "lib")],
        "holder_code_origin": "memfd:agentkit-key-holder",
    }


def test_a9_hardening_rejects_empty_sys_path(monkeypatch):
    monkeypatch.setattr(runner, "_holder_tracer_pid", lambda pid: 0)
    ready = _a9_valid_ready()
    ready["sys_path"] = []
    with pytest.raises(runner.EnvError):
        runner._validate_holder_ready(ready, 4242)


def test_a9_hardening_zip_sys_path_only_under_base_prefix(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "_holder_tracer_pid", lambda pid: 0)
    planted = tmp_path / "planted.zip"
    planted.write_bytes(b"not a real zip")
    assert not runner._holder_sys_path_entry_allowed(str(planted)), (
        "a .zip under /tmp must not be accepted as stdlib"
    )
    ready = _a9_valid_ready()
    ready["sys_path"].append(str(planted))
    with pytest.raises(runner.EnvError):
        runner._validate_holder_ready(ready, 4242)

    base_zip = Path(sys.base_prefix).resolve() / "lib" / "python-stdlib.zip"
    assert runner._holder_sys_path_entry_allowed(str(base_zip)), (
        "a .zip under base_prefix should remain allowed"
    )


def test_a9_item3_runner_never_imports_key_holder():
    import ast

    src = Path(runner.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "") not in ("key_holder", "agentkit.key_holder"), (
                f"runner must not import key_holder: {ast.unparse(node)}"
            )
            assert not any(alias.name == "key_holder" for alias in node.names), (
                f"runner must not import key_holder: {ast.unparse(node)}"
            )
        elif isinstance(node, ast.Import):
            assert not any(
                alias.name in ("key_holder", "agentkit.key_holder")
                for alias in node.names
            ), f"runner must not import key_holder: {ast.unparse(node)}"
    for forbidden in ("from .key_holder", "from . import key_holder", "import key_holder"):
        assert forbidden not in src


def test_a9_item3_holder_source_loaded_from_file_path(monkeypatch, tmp_path):
    import hashlib

    pkg = tmp_path / "agentkit"
    pkg.mkdir()
    payload = b"# fake key holder source for path test\nFAKE = 1\n"
    (pkg / "key_holder.py").write_bytes(payload)
    monkeypatch.setattr(runner, "__file__", str(pkg / "runner.py"))
    fd, digest = runner._holder_source_memfd()
    try:
        assert os.pread(fd, len(payload), 0) == payload
        assert digest == hashlib.sha256(payload).hexdigest()
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def test_a9_item3_package_root_inside_worktree_refuses(monkeypatch, tmp_path):
    worktree = tmp_path / "worktree"
    pkg = worktree / "install" / "agentkit"
    pkg.mkdir(parents=True)
    (pkg / "key_holder.py").write_bytes(b"# fake holder source\n")
    monkeypatch.setattr(runner, "__file__", str(pkg / "runner.py"))

    runs_dir = tmp_path / "runs"
    store_obj = store.RunStore(runs_dir)
    store_obj.ensure()
    run_id = "r9-pkg-in-worktree"
    run_dir = store_obj.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    brief = {"worktree": str(worktree), "repo": str(worktree)}
    (run_dir / "brief.json").write_text(json.dumps(brief), encoding="utf-8")

    fake_key = "sk-a9-fake-credential-in-worktree"
    code_fd = os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(runner, "_holder_source_memfd", lambda: (code_fd, "0" * 64))
    monkeypatch.setattr(runner, "_holder_tracer_pid", lambda pid: 0)

    spawned: list = []

    class _FakeProc:
        pid = 424242

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(
        runner, "_spawn_detached", lambda *a, **k: (spawned.append(1) or _FakeProc())
    )

    def _fake_read_ready(fd):
        try:
            return _a9_valid_ready()
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    monkeypatch.setattr(runner, "_read_ready_pipe", _fake_read_ready)
    monkeypatch.setattr(runner, "_terminate_holder_process", lambda p: None)

    writes: list[bytes] = []
    real_write = os.write

    def _recording_write(fd, data):
        writes.append(bytes(data))
        return real_write(fd, data)

    monkeypatch.setattr(runner.os, "write", _recording_write)
    with pytest.raises(runner.EnvError):
        runner._spawn_holder(
            store_obj,
            run_id,
            api_key=fake_key,
            upstream="http://127.0.0.1:9/v1",
            brief=brief,
        )
    assert not spawned, "holder must be refused before spawning"
    assert not any(fake_key.encode() in chunk for chunk in writes), "no secret may be sent"


def test_a9_item3_docs_honest_trust_boundary():
    for rel in ("README.md", "docs/SECURITY.md"):
        low = (REPO_ROOT / rel).read_text(encoding="utf-8").lower()
        assert "hash-verified" not in low, f"{rel} still overclaims hash-verified"
        assert "worker cannot read" not in low, f"{rel} still overclaims worker cannot read"
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8").lower()
    security = (REPO_ROOT / "docs/SECURITY.md").read_text(encoding="utf-8").lower()
    for text, label in ((readme, "README.md"), (security, "docs/SECURITY.md")):
        assert "install tree" in text, f"{label} must name the install-tree trust boundary"
        assert "worker-writable" in text, f"{label} must say install tree must not be worker-writable"
        assert "same-uid" in text and "bubblewrap" in text, (
            f"{label} must record the no-bwrap same-UID residual"
        )


def test_a9_item4_runner_stash_never_prefills_secret_pipe(monkeypatch):
    monkeypatch.setattr(runner.st, "key_handoff_allowed", lambda: True)
    monkeypatch.setattr(
        runner.st, "process_api_key_bytes", lambda: bytearray(b"fake-a9-stash-secret")
    )
    monkeypatch.setattr(runner.st, "clear_process_api_key", lambda: None)
    monkeypatch.setattr(runner, "_PENDING_HOOK_KEY_FD", None)
    monkeypatch.setattr(runner, "_PENDING_HOOK_KEY_REFUSED", False, raising=False)
    monkeypatch.setattr(runner, "_WORKER_KEY_STATE", None, raising=False)

    def _must_not_prefill(*args, **kwargs):
        raise AssertionError("runner prefilled a secret pipe before supervisor spawn")

    monkeypatch.setattr(runner.st, "make_secret_pipe", _must_not_prefill)
    runner._release_worker_key_for_terminal()
    assert runner._PENDING_HOOK_KEY_FD is None


def test_a9_item4_fake_supervisor_never_ready_gets_zero_key(monkeypatch, tmp_path):
    import select

    from agentkit import supervisor as duty

    monkeypatch.setattr(duty.st, "key_handoff_allowed", lambda: True)
    monkeypatch.setattr(duty, "SUPERVISOR_READY_TIMEOUT_S", 0.05, raising=False)
    runs_dir = tmp_path / "runs"
    store_obj = store.RunStore(runs_dir)
    store_obj.ensure()
    captured: dict = {}

    class _FakeProc:
        pid = 424243

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        cmd = list(cmd)
        captured["cmd"] = cmd
        if "--api-key-fd" in cmd:
            key_fd = int(cmd[cmd.index("--api-key-fd") + 1])
            captured["key_dup"] = os.dup(key_fd)
        return _FakeProc()

    monkeypatch.setattr(duty.subprocess, "Popen", fake_popen)
    duty.invoke_supervisor(store_obj, api_key="fake-a9-supervisor-secret")
    dup = captured.get("key_dup")
    assert dup is not None, "invoke_supervisor did not create a key handoff pipe"
    try:
        ready, _, _ = select.select([dup], [], [], 0.05)
        data = os.read(dup, 65536) if ready else b""
    finally:
        try:
            os.close(dup)
        except OSError:
            pass
    assert data == b"", "key bytes were written before supervisor sealed-ready"


def test_a9_item4_ready_signal_precedes_key_write(monkeypatch, tmp_path):
    import select
    import threading
    import time

    from agentkit import supervisor as duty

    monkeypatch.setattr(duty.st, "key_handoff_allowed", lambda: True)
    monkeypatch.setattr(duty, "SUPERVISOR_READY_TIMEOUT_S", 1.0, raising=False)
    runs_dir = tmp_path / "runs"
    store_obj = store.RunStore(runs_dir)
    store_obj.ensure()
    fake_key = "fake-a9-ready-order-secret"
    captured: dict = {}
    events: list[str] = []

    class _FakeProc:
        pid = 424244

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        cmd = list(cmd)
        captured["cmd"] = cmd
        if "--sealed-ready-fd" not in cmd or "--api-key-fd" not in cmd:
            captured["missing_ready_arg"] = True
            return _FakeProc()
        key_fd = int(cmd[cmd.index("--api-key-fd") + 1])
        ready_fd = int(cmd[cmd.index("--sealed-ready-fd") + 1])
        key_dup = os.dup(key_fd)
        ready_dup = os.dup(ready_fd)

        def _child():
            try:
                early, _, _ = select.select([key_dup], [], [], 0)
                if early:
                    events.append("key_before_ready")
                events.append("ready_signal")
                os.write(ready_dup, duty.SUPERVISOR_READY_MARKER)
                os.close(ready_dup)
                data = bytearray()
                while True:
                    chunk = os.read(key_dup, 4096)
                    if not chunk:
                        break
                    data.extend(chunk)
                if fake_key.encode() in data:
                    events.append("key_after_ready")
            finally:
                for fd in (key_dup, ready_dup):
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        thread = threading.Thread(target=_child, daemon=True)
        captured["thread"] = thread
        thread.start()
        return _FakeProc()

    monkeypatch.setattr(duty.subprocess, "Popen", fake_popen)
    duty.invoke_supervisor(store_obj, api_key=fake_key)
    thread = captured.get("thread")
    if thread is not None:
        thread.join(timeout=2.0)
    assert not captured.get("missing_ready_arg"), (
        "supervisor handoff must include an inherited sealed-ready fd"
    )
    assert "key_before_ready" not in events, events
    assert events == ["ready_signal", "key_after_ready"], events


def test_a9_item4_status_honest_when_supervisor_handoff(monkeypatch, tmp_path):
    runs_dir = tmp_path / "runs"
    store_obj = store.RunStore(runs_dir)
    store_obj.ensure()
    run_id = "r9-supervisor-mode"
    run_dir = store_obj.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "status.json").write_text(
        json.dumps({"run_id": run_id, "state": "running"}), encoding="utf-8"
    )

    code_fd = os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(runner, "_holder_source_memfd", lambda: (code_fd, "0" * 64))
    monkeypatch.setattr(runner, "_holder_tracer_pid", lambda pid: 0)
    held_fds: list[int] = []

    class _FakeProc:
        pid = 424245

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def _fake_spawn(*args, **kwargs):
        for fd in kwargs.get("pass_fds", ()):
            try:
                held_fds.append(os.dup(fd))
            except OSError:
                pass
        return _FakeProc()

    monkeypatch.setattr(runner, "_spawn_detached", _fake_spawn)

    def _fake_read_ready(fd):
        try:
            return _a9_valid_ready()
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    monkeypatch.setattr(runner, "_read_ready_pipe", _fake_read_ready)
    monkeypatch.setattr(runner, "_terminate_holder_process", lambda p: None)

    _, info, ctrl_w = runner._spawn_holder(
        store_obj,
        run_id,
        api_key="fake-a9-mode-secret",
        upstream="http://127.0.0.1:9/v1",
        brief={},
        key_via_supervisor=True,
    )
    try:
        assert info.get("key_mode") != "holder", info
        assert "supervisor" in str(info.get("key_mode")), info
        status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        assert status.get("key_mode") != "holder", status
        assert "supervisor" in str(status.get("key_mode")), status
    finally:
        for fd in held_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.close(ctrl_w)
        except OSError:
            pass


def test_a9_item4_supervisor_launch_propagates_honest_mode(tmp_path, repo, monkeypatch):
    from agentkit import supervisor

    monkeypatch.setattr(supervisor.st, "key_handoff_allowed", lambda: True)
    monkeypatch.setattr(runner, "resume_registered_runs", lambda *a, **k: [])
    monkeypatch.setattr(runner, "_ensure_worker_started", lambda *a, **k: None)
    runs_dir = tmp_path / "runs"
    store_obj = store.RunStore(runs_dir)
    store_obj.ensure()
    run_id = "r9-done-parent"
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)
    brief = {
        "run_id": run_id,
        "repo": str(repo),
        "task": "parent task",
        "key": "parent-key",
        "base": "HEAD",
        "wall_minutes": 1,
    }
    (run_dir / "brief.json").write_text(json.dumps(brief), encoding="utf-8")
    (run_dir / "status.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "state": "done",
                "reason": None,
                "detail": "",
                "diffstat": "",
                "elapsed_s": 1,
                "wall_limit_s": 60,
            }
        ),
        encoding="utf-8",
    )
    terminal = {
        "v": 1,
        "id": f"{run_id}:1",
        "seq": 1,
        "ts": 1.0,
        "run_id": run_id,
        "kind": "terminal",
        "state": "done",
        "reason": None,
        "next": f"agentkit run result {run_id}",
        "paths": {"status": "", "patch": ""},
        "diffstat": "",
    }
    (run_dir / "events.jsonl").write_text(json.dumps(terminal) + "\n", encoding="utf-8")
    qdir = runs_dir / "queue"
    qdir.mkdir()
    (qdir / "001.json").write_text(
        json.dumps(
            {"repo": str(repo), "task": "queued task", "wall_minutes": 2},
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENTKIT_API_KEY", "fake-a9-supervisor-handoff-key")
    runner.st.set_process_api_key("fake-a9-supervisor-handoff-key")
    captured: dict = {}

    def _fake_start_run(*args, **kwargs):
        captured.update(kwargs)
        return ({"run_id": "r9-next", "ok": True}, 0)

    monkeypatch.setattr(runner, "start_run", _fake_start_run)
    try:
        summary, rc = supervisor.supervise_once(store_obj)
    finally:
        runner.st.clear_process_api_key()
    assert rc == 0 and summary.get("ok"), summary
    assert captured.get("key_via_supervisor") is True, captured
    assert summary.get("key_mode") != "holder", summary
    assert "supervisor" in str(summary.get("key_mode")), summary


def test_a9_item4_holder_supervisor_handoff_pipe_not_prefilled(monkeypatch, tmp_path):
    import select

    from agentkit import key_holder

    runs_dir = tmp_path / "runs"
    run_id = "r9-holder-supervisor"
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "status.json").write_text(
        json.dumps({"run_id": run_id, "state": "done"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(key_holder, "_SUPERVISOR_READY_TIMEOUT_S", 0.05)
    captured: dict = {}

    class _FakeProc:
        pid = 424246

    def _fake_popen(cmd, **kwargs):
        cmd = list(cmd)
        captured["cmd"] = cmd
        if "--api-key-fd" in cmd:
            key_fd = int(cmd[cmd.index("--api-key-fd") + 1])
            captured["key_dup"] = os.dup(key_fd)
        return _FakeProc()

    monkeypatch.setattr(key_holder.subprocess, "Popen", _fake_popen)
    spec = {
        "cmd": ["/bin/true"],
        "env": {},
        "key_handoff_allowed": True,
        "key_handoff_refused": False,
    }
    key_holder._maybe_invoke_supervisor(
        str(runs_dir), run_id, "fake-a9-holder-supervisor-key", spec
    )
    assert "--sealed-ready-fd" in captured.get("cmd", []), captured
    dup = captured.get("key_dup")
    assert dup is not None
    try:
        ready, _, _ = select.select([dup], [], [], 0.05)
        data = os.read(dup, 65536) if ready else b""
    finally:
        try:
            os.close(dup)
        except OSError:
            pass
    assert data == b"", "holder pre-filled the supervisor key pipe"


# ---------------------------------------------------------------------------
# Issue #112 adversarial review a11, items 7-8.
# ---------------------------------------------------------------------------


class _RecordingUpstream:
    """Tiny local upstream that records every forwarded JSON body."""

    def __init__(self):
        self.bodies: list[object] = []
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    outer.bodies.append(json.loads(raw))
                except (ValueError, UnicodeError):
                    outer.bodies.append(raw)
                payload = b'{"id":"fake-upstream","object":"chat.completion","choices":[]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _http_post_raw(base_url: str, raw: str, headers: dict | None = None):
    import http.client

    port = int(base_url.rsplit(":", 1)[1].split("/", 1)[0])
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    try:
        conn.request("POST", "/v1/chat/completions", body=raw.encode("utf-8"), headers=hdrs)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["missing", "unparseable"])
def test_m2_unreadable_ptrace_scope_warns_and_surfaces_null(
    kind, tmp_path, monkeypatch, capsys
):
    from agentkit.store import EnvError

    target = tmp_path / "ptrace_scope"
    if kind == "unparseable":
        target.write_text("not-a-number\n", encoding="ascii")
    monkeypatch.setattr(runner, "PTRACE_SCOPE_PATH", target)
    assert runner.read_ptrace_scope() is None

    info = runner._apply_ptrace_scope_policy(False)
    captured = capsys.readouterr()
    assert "ptrace_scope" in info, info
    assert info.get("ptrace_scope") is None, info
    warning = str(info.get("ptrace_scope_warning") or "")
    assert warning.strip(), info
    assert "ptrace_scope" in warning.lower(), warning
    assert "warning" in captured.err.lower(), captured.err
    assert "ptrace_scope" in captured.err.lower(), captured.err
    assert "protected" not in warning.lower(), warning
    with pytest.raises(EnvError, match="ptrace_scope"):
        runner._apply_ptrace_scope_policy(True)


def test_m2_unreadable_ptrace_scope_status_json_surfaces_null_and_warning(
    tmp_path, repo, monkeypatch, capsys
):
    from agentkit.store import RunStore

    monkeypatch.setattr(runner, "PTRACE_SCOPE_PATH", tmp_path / "no-yama-file")
    for name in ("AGENTKIT_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    stub = write_stub(
        tmp_path,
        ["echo changed > ptrace-unknown.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    runs_dir = tmp_path / "runs"
    out, rc = runner.start_run(
        RunStore(runs_dir),
        repo=str(repo),
        task="ptrace unreadable",
        stub_transcript=str(stub),
    )
    assert rc == 0, out
    status_path = runs_dir / out["run_id"] / "status.json"
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert "ptrace_scope" in status, status
    assert status.get("ptrace_scope") is None, status
    assert "ptrace_scope" in str(status.get("ptrace_scope_warning") or "").lower(), status
    captured = capsys.readouterr()
    assert "ptrace_scope" in captured.err.lower(), captured.err
    assert "warning" in captured.err.lower(), captured.err
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.05)
            continue
        if status.get("state") in ("done", "failed"):
            break
        time.sleep(0.05)
    assert status.get("state") == "done", status


@pytest.mark.parametrize(
    "pinned_model",
    [pytest.param("", id="empty"), pytest.param(None, id="none")],
)
def test_m3_holder_refuses_when_pinned_model_missing_or_empty(pinned_model):
    from agentkit.key_holder import KeyHolder

    with _RecordingUpstream() as up:
        holder = KeyHolder(
            up.base_url,
            "sk-issue112-fake-item8",
            pinned_model=pinned_model,
            max_tokens_cap=128,
        )
        base_url = holder.start()
        try:
            code, data = _http_post(
                base_url,
                {"model": "unpinned-model", "messages": [{"role": "user", "content": "hi"}]},
                {"Authorization": f"Bearer {holder.caller_token}"},
            )
            assert code == 403, (code, data)
            assert up.bodies == [], "holder must never forward an unpinned request"
        finally:
            holder.stop()


def test_m3_holder_injects_max_tokens_cap_when_absent():
    from agentkit.key_holder import KeyHolder

    with _RecordingUpstream() as up:
        holder = KeyHolder(
            up.base_url,
            "sk-issue112-fake-item8",
            pinned_model="pinned-model",
            max_tokens_cap=128,
        )
        base_url = holder.start()
        try:
            code, data = _http_post(
                base_url,
                {"model": "pinned-model", "messages": [{"role": "user", "content": "hi"}]},
                {"Authorization": f"Bearer {holder.caller_token}"},
            )
            assert code == 200, (code, data)
            assert len(up.bodies) == 1, up.bodies
            assert up.bodies[0].get("max_tokens") == 128, up.bodies
        finally:
            holder.stop()


def test_m3_holder_preserves_present_max_tokens():
    from agentkit.key_holder import KeyHolder

    with _RecordingUpstream() as up:
        holder = KeyHolder(
            up.base_url,
            "sk-issue112-fake-item8",
            pinned_model="pinned-model",
            max_tokens_cap=128,
        )
        base_url = holder.start()
        try:
            code, data = _http_post(
                base_url,
                {
                    "model": "pinned-model",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 64,
                },
                {"Authorization": f"Bearer {holder.caller_token}"},
            )
            assert code == 200, (code, data)
            assert len(up.bodies) == 1, up.bodies
            assert up.bodies[0].get("max_tokens") == 64, up.bodies
        finally:
            holder.stop()


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            '{"model":"pinned-model","model":"unpinned-model","messages":[]}',
            id="duplicate-model-second-unpinned",
        ),
        pytest.param(
            '{"model":"pinned-model","messages":[{"role":"user","content":"hi","content":"x"}]}',
            id="duplicate-nested-key",
        ),
    ],
)
def test_m3_holder_rejects_duplicate_json_keys_before_forwarding(raw):
    from agentkit.key_holder import KeyHolder

    with _RecordingUpstream() as up:
        holder = KeyHolder(
            up.base_url,
            "sk-issue112-fake-item8",
            pinned_model="pinned-model",
            max_tokens_cap=128,
        )
        base_url = holder.start()
        try:
            code, data = _http_post_raw(
                base_url, raw, {"Authorization": f"Bearer {holder.caller_token}"}
            )
            assert code == 400, (code, data)
            assert "duplicate" in data.decode("utf-8", "replace").lower(), data
            assert up.bodies == [], "duplicate-key body must never be forwarded"
        finally:
            holder.stop()


# ---------------------------------------------------------------------------
# Issue #112 adversarial review a12, items 9-10.
# ---------------------------------------------------------------------------


class _AuthProxyModelServer:
    """Fake authenticated HTTP proxy/model upstream.

    The holder reaches it through HTTP_PROXY.  A missing or wrong
    Proxy-Authorization yields 502 so the holder's own 502 path is reproduced,
    while a correctly authenticated request gets a valid chat-completion.
    """

    USER = "issue112proxyuser"
    PASS = "FAKE_issue112_auth_proxy_password"

    def __init__(self, command: str = "echo m5 > m5.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"):
        self.require_auth = True
        self.requests: list[dict] = []
        self.auth_headers: list[str | None] = []
        expected = "Basic " + base64.b64encode(
            f"{self.USER}:{self.PASS}".encode("utf-8")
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
                                    "id": "call_m5",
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

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                auth = self.headers.get("Proxy-Authorization")
                outer.auth_headers.append(auth)
                outer.requests.append({"path": self.path, "auth": auth, "raw": raw})
                if outer.require_auth and auth != expected:
                    err = b'{"error":"proxy authentication required"}'
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.port = self._server.server_address[1]
        self.proxy_url = f"http://{self.USER}:{self.PASS}@127.0.0.1:{self.port}"

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _raw_auth_status(base_url: str, auth_header: bytes) -> int:
    hostport = base_url.split("://", 1)[1].split("/", 1)[0]
    host, port_s = hostport.rsplit(":", 1)
    port = int(port_s)
    req = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Host: 127.0.0.1:" + str(port).encode("ascii") + b"\r\n"
        b"Authorization: " + auth_header + b"\r\n"
        b"Content-Length: 0\r\n"
        b"Connection: close\r\n\r\n"
    )
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.settimeout(5)
        try:
            sock.sendall(req)
        except OSError:
            pass
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        data = b""
        try:
            while b"\r\n" not in data:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        except OSError:
            pass
    if not data:
        return 0
    parts = data.split(b"\r\n", 1)[0].split()
    return int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0


def test_m5_direct_holder_with_authenticated_proxy_succeeds():
    from agentkit.key_holder import KeyHolder

    with _AuthProxyModelServer() as proxy:
        holder = KeyHolder(
            "http://model.invalid/v1",
            "fake-m5-direct-key",
            caller_token="agentkit-holder-" + "d" * 32,
            pinned_model="m5-model",
            proxies={"HTTP_PROXY": proxy.proxy_url},
        )
        base_url = holder.start()
        try:
            code, data = _http_post(
                base_url,
                {"model": "m5-model", "messages": [{"role": "user", "content": "hi"}]},
                {"Authorization": f"Bearer {holder.caller_token}"},
            )
            assert code == 200, (code, data)
            assert proxy.auth_headers, "authenticated proxy was not used"
            assert str(proxy.auth_headers[0] or "").startswith("Basic "), proxy.auth_headers
        finally:
            holder.stop()


def _wait_for_new_terminal_run(runs_dir: Path, parent_id: str, timeout: float = 40.0):
    deadline = time.time() + timeout
    ignored = {"worktrees", "queue", "inbox", "groups"}
    while time.time() < deadline:
        for entry in sorted(runs_dir.iterdir()) if runs_dir.is_dir() else []:
            if (
                not entry.is_dir()
                or entry.is_symlink()
                or entry.name in ignored
                or entry.name.startswith(".")
                or entry.name == parent_id
            ):
                continue
            try:
                status = json.loads((entry / "status.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if status.get("state") in ("done", "failed"):
                return entry.name, status
        time.sleep(0.1)
    raise AssertionError("supervisor chain did not launch a terminal follow-up run")


def test_m5_supervisor_handoff_with_authenticated_proxy_succeeds(tmp_path, repo, monkeypatch):
    with _AuthProxyModelServer() as proxy:
        runs_dir = tmp_path / "runs"
        runs_dir.mkdir(parents=True)
        parent_id = "m5-parent"
        parent_dir = runs_dir / parent_id
        parent_dir.mkdir()
        brief = {
            "run_id": parent_id,
            "repo": str(repo),
            "task": "parent task",
            "key": "m5-parent-key",
            "base": "HEAD",
            "wall_minutes": 1,
        }
        (parent_dir / "brief.json").write_text(json.dumps(brief), encoding="utf-8")
        (parent_dir / "status.json").write_text(
            json.dumps(
                {
                    "run_id": parent_id,
                    "state": "done",
                    "reason": None,
                    "detail": "",
                    "diffstat": "",
                    "elapsed_s": 1,
                    "wall_limit_s": 60,
                }
            ),
            encoding="utf-8",
        )
        terminal = {
            "v": 1,
            "id": f"{parent_id}:1",
            "seq": 1,
            "ts": 1.0,
            "run_id": parent_id,
            "kind": "terminal",
            "state": "done",
            "reason": None,
            "next": f"agentkit run result {parent_id}",
            "paths": {"status": "", "patch": ""},
            "diffstat": "",
        }
        (parent_dir / "events.jsonl").write_text(
            json.dumps(terminal) + "\n", encoding="utf-8"
        )
        qdir = runs_dir / "queue"
        qdir.mkdir()
        (qdir / "001.json").write_text(
            json.dumps(
                {"repo": str(repo), "task": "queued m5 task", "wall_minutes": 2},
                sort_keys=True,
            ),
            encoding="utf-8",
        )

        monkeypatch.setenv("AGENTKIT_ALLOW_UNISOLATED_KEY", "1")
        monkeypatch.setenv("AGENTKIT_MODEL", "m5-model")
        monkeypatch.setenv("AGENTKIT_API_BASE", "http://model.invalid/v1")
        monkeypatch.setenv("AGENTKIT_MODEL_CLIENT", "minimal")
        monkeypatch.setenv("HTTP_PROXY", proxy.proxy_url)
        monkeypatch.setenv("http_proxy", proxy.proxy_url)
        monkeypatch.delenv("AGENTKIT_STUB_TRANSCRIPT", raising=False)

        store_obj = store.RunStore(runs_dir)
        spec = runner._holder_supervisor_spec(store_obj, "fake-m5-supervisor-key")
        key_holder._maybe_invoke_supervisor(
            str(runs_dir), parent_id, "fake-m5-supervisor-key", spec
        )

        new_run_id, final = _wait_for_new_terminal_run(runs_dir, parent_id)
        assert final.get("state") == "done", (new_run_id, final)
        assert final.get("key_mode") == "holder_via_supervisor", final
        assert proxy.auth_headers, "no authenticated proxy requests were made"
        assert all(
            str(h or "").startswith("Basic ") for h in proxy.auth_headers
        ), proxy.auth_headers


@pytest.mark.parametrize(
    "auth_value,kind",
    [
        (b"Bearer \xc3\xa9-issue112", "non-ascii"),
        (b"Bearer " + b"A" * 70_000, "oversized"),
    ],
)
def test_k3_holder_rejects_non_ascii_and_oversized_authorization_with_403(
    auth_value, kind
):
    from agentkit.key_holder import KeyHolder

    holder = KeyHolder("http://127.0.0.1:9/v1", "fake-k3-auth-key", pinned_model="m")
    base_url = holder.start()
    try:
        status = _raw_auth_status(base_url, auth_value)
        assert status == 403, (kind, status)
    finally:
        holder.stop()


def test_k3_every_cli_command_hardens_before_env_key_read(monkeypatch, tmp_path):
    from agentkit import cli

    events: list[str] = []

    def _record_harden():
        events.append("harden")
        return True

    def _record_set_key(key):
        events.append("set_key")
        return None

    monkeypatch.setattr(store, "harden_if_credentials", _record_harden)
    monkeypatch.setattr(store, "set_process_api_key", _record_set_key)
    monkeypatch.setattr(store, "get_process_api_key", lambda: None)
    monkeypatch.setenv("AGENTKIT_API_KEY", "fake-k3-key")
    invocations = [
        ["run", "start", "--repo", str(tmp_path), "--task", "t", "--runs-dir", str(tmp_path / "runs")],
        ["supervise", "--once", "--runs-dir", str(tmp_path / "runs")],
    ]
    for argv in invocations:
        events.clear()
        monkeypatch.setattr(cli, "cmd_run_start", lambda ns: 0)
        monkeypatch.setattr(cli, "cmd_supervise", lambda ns: 0)
        assert cli.main(argv) == 0, argv
        assert events and events[0] == "harden", (argv, events)
        assert "set_key" in events, (argv, events)
        assert events.index("harden") < events.index("set_key"), (argv, events)


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "list"],
        ["run", "status", "r1"],
        ["run", "result", "r1"],
        ["run", "cancel", "r1"],
        ["inbox", "list"],
        ["inbox", "ack", "r1"],
        ["inbox", "shadow", "--patrol-file", "patrol.txt"],
        ["dashboard", "--out", "state.html"],
        ["doctor"],
        ["accept-gate", "--baseline", ".", "--patch", "p.diff"],
        ["--version"],
    ],
)
def test_k3_keyless_cli_commands_scrub_key_env_for_children(argv, monkeypatch, capsys):
    from agentkit import cli

    monkeypatch.setenv("AGENTKIT_API_KEY", "fake-k3-keyless-key")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-k3-openai-key")
    monkeypatch.setenv("MY_OTHER_API_KEY", "fake-k3-other-key")
    seen: dict[str, bool] = {}

    def _handler(ns):
        seen["api_key_absent"] = "AGENTKIT_API_KEY" not in os.environ
        seen["openai_absent"] = "OPENAI_API_KEY" not in os.environ
        seen["other_absent"] = "MY_OTHER_API_KEY" not in os.environ
        return 0

    for name in (
        "cmd_run_list",
        "cmd_run_status",
        "cmd_run_result",
        "cmd_run_cancel",
        "cmd_inbox_list",
        "cmd_inbox_ack",
        "cmd_inbox_shadow",
        "cmd_dashboard",
        "cmd_doctor",
        "cmd_accept_gate",
    ):
        monkeypatch.setattr(cli, name, _handler)
    assert cli.main(argv) == 0, argv
    if argv != ["--version"]:
        assert seen == {
            "api_key_absent": True,
            "openai_absent": True,
            "other_absent": True,
        }, (argv, seen)
    else:
        assert "AGENTKIT_API_KEY" not in os.environ
        assert "OPENAI_API_KEY" not in os.environ


def test_k3_cancel_is_keyless_not_read_only(monkeypatch, tmp_path):
    from agentkit import cli

    ns = cli.build_parser().parse_args(["run", "cancel", "r1"])
    assert cli._command_is_keyless(ns) is True
    assert not hasattr(cli, "_command_is_polling")


def test_k3_docs_state_environ_not_erasable_seal_is_protection_and_keyless():
    docs = {
        "README.md": (REPO_ROOT / "README.md").read_text(encoding="utf-8").lower(),
        "docs/SECURITY.md": (REPO_ROOT / "docs" / "SECURITY.md").read_text(
            encoding="utf-8"
        ).lower(),
    }
    for name, text in docs.items():
        assert "long-lived" in text or "long lived" in text, name
        assert "agentkit_api_key" in text, name
        assert "do not export" in text or "don't export" in text or "never export" in text, name
        assert "keyless" in text, name
        assert "read-only commands" not in text, name
        assert "environ" in text, name
        assert ("not erase" in text or "does not erase" in text or "initial" in text), name
        assert "seal" in text and "dumpable" in text, name


# ---------------------------------------------------------------------------
# Issue #112 close-out B1: writable holder source tree must surface degraded
# status and warn rather than silently trusting the package copy.
# ---------------------------------------------------------------------------


def _make_holder_tree(tmp_path, *, file_mode, root_mode):
    pkg_root = tmp_path / "pkg"
    pkg_root.mkdir()
    src = pkg_root / "key_holder.py"
    src.write_text("# synthetic holder source\n", encoding="utf-8")
    os.chmod(src, file_mode)
    os.chmod(pkg_root, root_mode)
    return pkg_root, src


def test_b1_writable_key_holder_file_reports_degraded_and_warns(tmp_path, capsys):
    pkg_root, src = _make_holder_tree(tmp_path, file_mode=0o644, root_mode=0o555)
    status = runner._assess_holder_source_tree(pkg_root)
    assert status["degraded"] is True
    assert status["writable_path"] == str(src)
    runner._emit_holder_source_degradation(status)
    err = capsys.readouterr().err
    assert str(src) in err
    assert "writable" in err.lower()


def test_b1_writable_package_root_with_readonly_file_reports_degraded(tmp_path, capsys):
    pkg_root, src = _make_holder_tree(tmp_path, file_mode=0o444, root_mode=0o755)
    status = runner._assess_holder_source_tree(pkg_root)
    assert status["degraded"] is True
    assert status["writable_path"] == str(pkg_root)
    runner._emit_holder_source_degradation(status)
    err = capsys.readouterr().err
    assert str(pkg_root) in err
    assert "writable" in err.lower()


def test_b1_nonwritable_holder_tree_stays_clean(tmp_path, capsys):
    pkg_root, _ = _make_holder_tree(tmp_path, file_mode=0o444, root_mode=0o555)
    status = runner._assess_holder_source_tree(pkg_root)
    assert status["degraded"] is False
    assert status["writable_path"] is None
    runner._emit_holder_source_degradation(status)
    assert capsys.readouterr().err == ""


def _copy_real_holder_tree(tmp_path, monkeypatch, *, file_mode, root_mode):
    import shutil

    pkg = tmp_path / "installed" / "agentkit"
    pkg.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "agentkit" / "key_holder.py", pkg / "key_holder.py")
    os.chmod(pkg / "key_holder.py", file_mode)
    os.chmod(pkg, root_mode)
    monkeypatch.setattr(runner, "__file__", str(pkg / "runner.py"))
    return pkg


@pytest.mark.parametrize(
    ("case", "file_mode", "root_mode", "expect_degraded", "path_kind"),
    [
        ("writable_source_file", 0o644, 0o555, True, "file"),
        ("writable_package_root", 0o444, 0o755, True, "root"),
        ("readonly_tree", 0o444, 0o555, False, None),
    ],
)
def test_b1_real_holder_surfaces_degraded_source_status_and_warning(
    tmp_path, monkeypatch, capsys, case, file_mode, root_mode, expect_degraded, path_kind
):
    pkg = _copy_real_holder_tree(
        tmp_path, monkeypatch, file_mode=file_mode, root_mode=root_mode
    )
    expected_path = None
    if path_kind == "file":
        expected_path = str(pkg / "key_holder.py")
    elif path_kind == "root":
        expected_path = str(pkg)

    store_obj = run_id = proc = ctrl_w = None
    try:
        store_obj, run_id, proc, info, ctrl_w = _start_real_holder(tmp_path, monkeypatch)
        err = capsys.readouterr().err
        status = json.loads(
            (store_obj.run_dir(run_id) / "status.json").read_text(encoding="utf-8")
        )
        assert info.get("sealed") is True, info
        assert info.get("holder_source_degraded") is expect_degraded, info
        assert info.get("holder_source_status") == (
            "degraded" if expect_degraded else "clean"
        ), info
        assert info.get("holder_source_writable_path") == expected_path, info
        assert status.get("holder_source_degraded") is expect_degraded, status
        assert status.get("holder_source_status") == (
            "degraded" if expect_degraded else "clean"
        ), status
        if expect_degraded:
            assert expected_path in err, (case, err)
            assert "writable" in err.lower(), (case, err)
            assert expected_path in str(info.get("holder_source_warning") or ""), info
        else:
            assert err == "", f"read-only tree must not warn: {err!r}"
    finally:
        if proc is not None:
            _stop_holder(proc, ctrl_w)
        try:
            os.chmod(pkg, 0o755)
            os.chmod(pkg / "key_holder.py", 0o644)
        except OSError:
            pass


_B2_SHADOW_NAMES = ("winreg", "_winapi", "_wmi", "msvcrt", "_scproxy", "nt")


def test_b2_isolated_bootstrap_preseeds_absent_linux_stdlib_names():
    from agentkit import store as st

    cmd = st.isolated_python_command("agentkit.cli:main", [])
    boot = cmd[4]
    for name in _B2_SHADOW_NAMES:
        assert repr(name) in boot, f"bootstrap does not pre-seed sys.modules[{name!r}]"
    mod_pos = boot.find("sys.modules")
    path_pos = boot.find("sys.path.extend")
    import_pos = boot.find("importlib.import_module")
    assert 0 <= mod_pos < path_pos < import_pos, (
        f"sys.modules pre-seed must precede package/vendor path setup/import: {boot}"
    )


@pytest.mark.parametrize("planted_name", ["winreg", "_winapi"])
def test_b2_planted_module_never_executes_and_supervisor_starts(
    tmp_path, monkeypatch, planted_name
):
    import subprocess

    from agentkit import store as st

    poison = tmp_path / "poison"
    poison.mkdir()
    (poison / "agentkit").symlink_to(REPO_ROOT / "agentkit", target_is_directory=True)
    (poison / "vendor").symlink_to(REPO_ROOT / "vendor", target_is_directory=True)
    marker = tmp_path / "planted.marker"
    (poison / f"{planted_name}.py").write_text(
        f"open({str(marker)!r}, 'a').write({planted_name!r})\n"
        "raise AssertionError('planted absent-on-linux stdlib module executed')\n",
        encoding="utf-8",
    )
    # Exercise alternate import spellings before delegating to the real
    # supervisor CLI.  The isolated bootstrap must have pre-seeded sys.modules
    # so none of these forms can load a package-root/vendor plant.
    (poison / "b2_probe.py").write_text(
        "import importlib\n"
        "def main(argv):\n"
        f"    _name = {planted_name!r}\n"
        "    for _attempt in (\n"
        "        lambda: importlib.import_module(_name),\n"
        "        lambda: __import__(_name),\n"
        "        lambda: exec('from ' + _name + ' import nope', {}),\n"
        "    ):\n"
        "        try:\n"
        "            _attempt()\n"
        "        except ImportError:\n"
        "            pass\n"
        "    from agentkit.cli import main as cli_main\n"
        "    return cli_main(argv)\n",
        encoding="utf-8",
    )
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    monkeypatch.setattr(st, "next_dir_of_package", lambda: poison)
    cmd = st.isolated_python_command(
        "b2_probe:main", ["supervise", "--once", "--runs-dir", str(runs_dir)]
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "AGENTKIT_ALLOW_UNISOLATED_KEY": "1",
        "MSWEA_SILENT_STARTUP": "1",
    }
    proc = subprocess.run(
        cmd, cwd="/", env=env, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, (
        f"supervisor failed to start with planted {planted_name}: "
        f"{proc.stdout}\n{proc.stderr}"
    )
    assert not marker.exists(), (
        f"planted {planted_name} executed in isolated supervisor bootstrap: "
        f"{marker.read_text(encoding='utf-8', errors='replace')}"
    )


def test_b1_b2_docs_state_source_and_bootstrap_boundaries():
    for rel in ("README.md", "docs/SECURITY.md"):
        low = (REPO_ROOT / rel).read_text(encoding="utf-8").lower()
        assert "same-uid writable install tree" in low, rel
        assert "plantable" in low, rel
        assert "seal does not cover" in low, rel
        assert "sys.modules" in low, rel
        for name in _B2_SHADOW_NAMES:
            assert name in low, f"{rel} must document pre-seeded {name}"


def test_b2_actual_supervisor_starts_with_all_shadow_names_planted(
    tmp_path, monkeypatch
):
    import subprocess

    from agentkit import store as st

    poison = tmp_path / "poison"
    poison.mkdir()
    (poison / "agentkit").symlink_to(REPO_ROOT / "agentkit", target_is_directory=True)
    (poison / "vendor").symlink_to(REPO_ROOT / "vendor", target_is_directory=True)
    marker = tmp_path / "planted.marker"
    for name in _B2_SHADOW_NAMES:
        (poison / f"{name}.py").write_text(
            f"open({str(marker)!r}, 'a').write({name!r})\n"
            "raise ImportError('planted shadow reached')\n",
            encoding="utf-8",
        )
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    monkeypatch.setattr(st, "next_dir_of_package", lambda: poison)
    cmd = st.isolated_python_command(
        "agentkit.cli:main", ["supervise", "--once", "--runs-dir", str(runs_dir)]
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "AGENTKIT_ALLOW_UNISOLATED_KEY": "1",
        "MSWEA_SILENT_STARTUP": "1",
    }
    proc = subprocess.run(
        cmd, cwd="/", env=env, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert not marker.exists(), (
        "planted absent-on-linux stdlib module executed in supervisor: "
        + marker.read_text(encoding="utf-8", errors="replace")
    )
    summary = json.loads(proc.stdout.strip())
    assert summary.get("ok") is True, summary


# ---------------------------------------------------------------------------
# Issue #117 regression: forcing the bwrap proc-mount/PID-namespace path must
# not hide host PIDs from timeout/cancel/finalize killing.  The box cannot run
# real bwrap (uid_map is read-only), so these tests use a test-only bwrap shim
# that enters a PID namespace only when --unshare-pid is selected.
# ---------------------------------------------------------------------------


def _issue117_fake_bwrap(tmp_path: Path) -> Path:
    fake = tmp_path / "fake-bwrap"
    fake.write_text(
        "#!/bin/sh\n"
        "pidns=0\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--" ]; then shift; break; fi\n'
        '  if [ "$1" = "--unshare-pid" ]; then pidns=1; fi\n'
        "  shift\n"
        "done\n"
        'if [ "$pidns" = "1" ]; then exec unshare -Upf "$@"; fi\n'
        'exec "$@"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def _issue117_forced_probe(fake: Path) -> dict:
    return {
        "unprivileged_userns": True,
        "bwrap": str(fake),
        "bwrap_version": "fake-pidns-shim",
        "bwrap_basic": True,
        "bwrap_proc_mount": True,
        "pid_namespace": True,
        "sandbox_degraded": False,
        "degraded_reason": "",
        "nsjail": "",
        "separate_uid": False,
        "separate_uid_capable": False,
        "route": "bubblewrap",
    }


def _issue117_wait_dead(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not store.pid_alive(pid):
            return True
        time.sleep(0.02)
    return not store.pid_alive(pid)


def _issue117_cleanup_pid(pid_file: Path) -> None:
    if not pid_file.is_file():
        return
    try:
        os.kill(int(pid_file.read_text()), signal.SIGKILL)
    except (OSError, ValueError):
        pass


def test_issue117_forced_proc_probe_never_selects_pid_namespace(monkeypatch):
    from agentkit import doctor

    forced = _issue117_forced_probe(Path("/usr/bin/bwrap"))
    monkeypatch.setattr(store, "probe_sandbox", lambda *a, **k: dict(forced))
    monkeypatch.setattr(doctor, "probe_sandbox", lambda *a, **k: dict(forced))
    cmd = store.sandbox_command(["true"])
    assert cmd and cmd[0] == "/usr/bin/bwrap", cmd
    assert "--unshare-pid" not in cmd, cmd
    assert "--proc" not in cmd, cmd
    assert cmd[-2:] == ["--", "true"], cmd
    status = store.sandbox_status()
    assert status["pid_namespace"] is False, status
    assert status["degraded"] is True, status
    assert "pid-namespace-unavailable" in status["degraded_reason"], status
    warning = doctor._sandbox_warning()
    assert "pid-namespace=no" in warning, warning
    assert "degraded=yes" in warning, warning


def test_issue117_forced_proc_probe_timeout_grandchild_dies(monkeypatch, tmp_path):
    fake = _issue117_fake_bwrap(tmp_path)
    monkeypatch.setattr(
        store, "probe_sandbox", lambda *a, **k: _issue117_forced_probe(fake)
    )
    pid_file = tmp_path / "grandchild.pid"
    run_dir = tmp_path / "run-timeout"
    run_dir.mkdir()
    code = (
        "import pathlib,subprocess,sys,time; "
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
        "time.sleep(30)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    env = base_env({"AGENTKIT_RUN_ID": "r-issue117-timeout"})
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            runner._run_command_reaping(
                command, str(tmp_path), env, 1.0, run_dir
            )
        assert pid_file.is_file(), "timeout command did not start its grandchild"
        grandchild = int(pid_file.read_text())
        assert _issue117_wait_dead(grandchild), (
            f"forced PID-namespace timeout left visible PID {grandchild} alive"
        )
    finally:
        _issue117_cleanup_pid(pid_file)


def test_issue117_forced_proc_probe_nohup_leftover_dies(monkeypatch, tmp_path):
    fake = _issue117_fake_bwrap(tmp_path)
    monkeypatch.setattr(
        store, "probe_sandbox", lambda *a, **k: _issue117_forced_probe(fake)
    )
    pid_file = tmp_path / "nohup.pid"
    run_dir = tmp_path / "run-nohup"
    run_dir.mkdir()
    command = f"nohup sleep 30 >/dev/null 2>&1 & echo $! > {pid_file}"
    env = base_env({"AGENTKIT_RUN_ID": "r-issue117-nohup"})
    try:
        runner._run_command_reaping(command, str(tmp_path), env, 5.0, run_dir)
        assert pid_file.is_file(), "nohup command did not record its child"
        child = int(pid_file.read_text())
        assert _issue117_wait_dead(child), (
            f"forced PID-namespace command end left visible PID {child} alive"
        )
    finally:
        _issue117_cleanup_pid(pid_file)


def test_issue117_forced_proc_probe_setsid_finalize_leftover_dies(tmp_path):
    fake = _issue117_fake_bwrap(tmp_path)
    pid_file = tmp_path / "setsid.pid"
    result_file = tmp_path / "setsid-result.json"
    run_dir = tmp_path / "run-setsid"
    run_dir.mkdir()
    helper = tmp_path / "setsid_worker.py"
    helper.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "from agentkit import runner, store as st\n"
        "fake, pidf, result, rdir = sys.argv[1:5]\n"
        "st.set_child_subreaper(True)\n"
        "runner._WORKER_REAP_ENABLED = True\n"
        "st.probe_sandbox = lambda *a, **k: {\n"
        "    'unprivileged_userns': True, 'bwrap': fake,\n"
        "    'bwrap_version': 'fake-pidns-shim', 'bwrap_basic': True,\n"
        "    'bwrap_proc_mount': True, 'pid_namespace': True,\n"
        "    'sandbox_degraded': False, 'degraded_reason': '',\n"
        "    'nsjail': '', 'separate_uid': False,\n"
        "    'separate_uid_capable': False, 'route': 'bubblewrap',\n"
        "}\n"
        "env = dict(os.environ)\n"
        "env['AGENTKIT_RUN_ID'] = 'r-issue117-setsid'\n"
        "cmd = 'setsid sleep 30 >/dev/null 2>&1 & echo $! > ' + pidf\n"
        "runner._run_command_reaping(cmd, rdir, env, 5.0, Path(rdir))\n"
        "runner._reap_worker_leftovers(Path(rdir))\n"
        "pid = int(Path(pidf).read_text())\n"
        "Path(result).write_text(json.dumps({'pid': pid, 'alive': st.pid_alive(pid)}))\n",
        encoding="utf-8",
    )
    env = base_env({"AGENTKIT_RUN_ID": "r-issue117-setsid"})
    proc = subprocess.run(
        [
            sys.executable,
            str(helper),
            str(fake),
            str(pid_file),
            str(result_file),
            str(run_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        start_new_session=True,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    result = json.loads(result_file.read_text(encoding="utf-8"))
    try:
        assert result["alive"] is False, (
            f"forced PID-namespace finalize left visible PID {result['pid']} alive"
        )
    finally:
        try:
            os.kill(int(result["pid"]), signal.SIGKILL)
        except (OSError, ValueError):
            pass

