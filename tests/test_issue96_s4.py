"""Issue #96 slice S4: key-holder proxy, red-on-baseline tests.

Every test uses fake credentials only and local 127.0.0.1 stub servers.
"""

from __future__ import annotations

import base64
import http.client
import http.server
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from conftest import base_env, run_cli, wait_terminal


REAL_KEY = "sk-issue96-s4-real-fake-credential"
DUMMY_KEY = "agentkit-holder-dummy"


def _wait_for(fn, timeout=10.0, interval=0.05):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = fn()
            if last:
                return last
        except Exception as exc:  # noqa: BLE001 - test polling helper
            last = exc
        time.sleep(interval)
    raise AssertionError(f"condition not met in {timeout}s; last={last!r}")


class _StubUpstream:
    """Configurable local OpenAI-compatible upstream."""

    def __init__(self, *, command: str | None = None, mode: str = "json"):
        self.command = command
        self.mode = mode
        self.calls: list[dict] = []
        self.send_times: list[float] = []
        self.redirect_to: str | None = None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def _record(self) -> bytes:
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length) if length else b""
                outer.calls.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                return body

            def do_POST(self):  # noqa: N802
                self._record()
                if outer.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", outer.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if outer.mode == "sse":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    for i in range(3):
                        if i:
                            time.sleep(0.35)
                        outer.send_times.append(time.monotonic())
                        self.wfile.write(f'data: {{"chunk": {i}}}\n\n'.encode())
                        self.wfile.flush()
                    return
                if outer.mode == "error":
                    payload = json.dumps({"error": {"message": "upstream failed"}}).encode()
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                cmd = outer.command or "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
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
                                                "arguments": json.dumps({"command": cmd}),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):  # noqa: N802
                self._record()
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = "POST",
    body: bytes = b'{"model":"m","messages":[{"role":"user","content":"hi"}]}',
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", int(base_url.rsplit(":", 1)[1].split("/", 1)[0]), timeout=timeout)
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    try:
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def _holder(upstream_base: str, **kwargs):
    from agentkit.key_holder import KeyHolder

    kwargs.setdefault("pinned_model", "m")
    return KeyHolder(upstream_base, REAL_KEY, **kwargs)


def _auth(holder) -> dict[str, str]:
    """Per-run holder caller auth (issue #112 M1); the dummy key is not enough."""
    return {"Authorization": f"Bearer {holder.caller_token}"}


# a) Worker env and argv contain only the holder dummy, never the real key.
def test_issue96_s4_a_worker_env_and_cmdline_contain_dummy_not_real_key(tmp_path, repo):
    with _StubUpstream(command="sleep 2; echo changed > s4_a.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT") as up:
        runs_dir = tmp_path / "runs"
        env = base_env(
            {
                "AGENTKIT_STUB_TRANSCRIPT": "",
                "AGENTKIT_MODEL": "s4-model",
                "AGENTKIT_API_BASE": up.base,
                "AGENTKIT_API_KEY": REAL_KEY,
                "AGENTKIT_MODEL_CLIENT": "minimal",
            }
        )
        rc, out, raw, err = run_cli(
            ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
            env=env,
            timeout=30,
        )
        assert rc == 0, (out, raw, err)
        run_id = out["run_id"]
        status_path = runs_dir / run_id / "status.json"
        status = _wait_for(
            lambda: (
                s
                if (s := json.loads(status_path.read_text(encoding="utf-8"))).get("holder_pid")
                and s.get("pid")
                else None
            ),
            timeout=15,
        )
        worker_pid = int(status["pid"])
        assert status.get("key_mode") == "holder", status
        assert _wait_for(lambda: bool(up.calls), timeout=15)

        # The worker process is alive and can be inspected while the model call
        # has already succeeded through the holder.
        env_blob = Path(f"/proc/{worker_pid}/environ").read_bytes()
        cmd_blob = Path(f"/proc/{worker_pid}/cmdline").read_bytes()
        assert REAL_KEY.encode() not in env_blob
        assert REAL_KEY.encode() not in cmd_blob
        # Issue #112 M1: the worker carries a per-run holder token, never the
        # fixed public dummy and never the real key.  The token must be a real
        # random credential, not merely a fixed prefix.
        env_entries = {}
        for item in env_blob.split(b"\0"):
            if b"=" in item:
                key, value = item.split(b"=", 1)
                env_entries[key] = value
        worker_token = env_entries.get(b"AGENTKIT_API_KEY", b"").decode(
            "utf-8", errors="replace"
        )
        assert worker_token.startswith("agentkit-holder-"), worker_token
        assert len(worker_token) >= 32, worker_token
        assert re.fullmatch(r"[A-Za-z0-9_-]+", worker_token), worker_token
        assert worker_token != DUMMY_KEY
        assert b"AGENTKIT_API_KEY=" + DUMMY_KEY.encode() not in env_blob
        assert b"AGENTKIT_API_KEY=" not in cmd_blob  # argv carries no key at all

        final = wait_terminal(runs_dir, run_id, env, timeout=25)
        assert final["state"] == "done", final


# b) The holder injects the real key upstream and never forwards a worker
#    credential.  A bogus bearer (different from dummy and caller token) has no
#    caller authority and must be refused before any upstream forward.
def test_issue96_s4_b_bogus_worker_authorization_is_refused_not_forwarded():
    with _StubUpstream() as up:
        holder = _holder(up.base)
        holder.start()
        try:
            bogus = "worker-supplied-different-token"
            assert bogus != DUMMY_KEY
            assert bogus != holder.caller_token
            for supplied in (bogus, DUMMY_KEY):
                status, _headers, _body = _http_request(
                    holder.base_url,
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {supplied}"},
                )
                assert status == 403, (supplied, status)
                assert up.calls == [], (supplied, up.calls)
            assert all(
                bogus not in json.dumps(call["headers"]) for call in up.calls
            ), up.calls
        finally:
            holder.stop()


# b) The holder injects the real key upstream and replaces whatever bearer the
#    worker supplied.
def test_issue96_s4_b_holder_replaces_worker_authorization_with_real_key():
    with _StubUpstream() as up:
        holder = _holder(up.base)
        holder.start()
        try:
            upstream_path = "/v1/chat/completions"
            caller_token = holder.caller_token
            assert caller_token != DUMMY_KEY
            # A caller-supplied proxy credential must not leak upstream either.
            status, _headers, _body = _http_request(
                holder.base_url,
                upstream_path,
                headers={
                    "Authorization": f"Bearer {caller_token}",
                    "Proxy-Authorization": "Bearer worker-supplied-different-token",
                },
            )
            assert status == 200, status
            assert len(up.calls) == 1, up.calls
            call = up.calls[0]
            assert call["method"] == "POST"
            assert call["path"] == "/v1/chat/completions"
            assert call["headers"].get("authorization") == f"Bearer {REAL_KEY}"
            assert caller_token not in json.dumps(call["headers"])
            assert DUMMY_KEY not in json.dumps(call["headers"])
            assert "worker-supplied-different-token" not in json.dumps(call["headers"])
            assert "proxy-authorization" not in call["headers"]
        finally:
            holder.stop()


# c) Non-allowlist path and method are refused before any upstream forward.
def test_issue96_s4_c_non_allowlist_path_and_method_return_403_no_forward():
    with _StubUpstream() as up:
        holder = _holder(up.base)
        holder.start()
        try:
            path_url = holder.base_url.rstrip("/")
            path_status, _, _ = _http_request(path_url, "/v1/models", method="POST")
            assert path_status == 403, path_status
            method_status, _, _ = _http_request(path_url, "/v1/chat/completions", method="GET")
            assert method_status == 403, method_status
            assert up.calls == [], up.calls
        finally:
            holder.stop()


# c variant: a forged Host header or absolute-URI request line cannot steer
# traffic to another upstream.
def test_issue96_s4_c_host_and_absolute_uri_are_403_no_forward():
    with _StubUpstream() as up:
        holder = _holder(up.base)
        holder.start()
        try:
            host_status, _, _ = _http_request(
                holder.base_url,
                "/v1/chat/completions",
                headers={"Host": "attacker.example:443"},
            )
            assert host_status == 403, host_status

            # Raw absolute-URI request line, as a forward proxy would receive.
            port = holder.port
            raw = (
                "POST http://attacker.example/v1/chat/completions HTTP/1.1\r\n"
                f"Host: attacker.example\r\n"
                "Content-Length: 2\r\n"
                "Connection: close\r\n\r\n{}"
            ).encode()
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(raw)
                reply = sock.recv(4096)
            assert b" 403 " in reply, reply[:200]
            assert up.calls == [], up.calls
        finally:
            holder.stop()


# d) SSE chunks are passed through incrementally rather than buffered whole.
def test_issue96_s4_d_streaming_sse_is_forwarded_incrementally():
    with _StubUpstream(mode="sse") as up:
        holder = _holder(up.base)
        holder.start()
        try:
            port = holder.port
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            body = b'{"model":"m","messages":[],"stream":true}'
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                    **_auth(holder),
                },
            )
            resp = conn.getresponse()
            assert resp.status == 200, resp.status
            seen: list[tuple[float, bytes]] = []
            while True:
                chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(64)
                if not chunk:
                    break
                seen.append((time.monotonic(), chunk))
            conn.close()
            assert len(seen) >= 2, seen
            text = b"".join(c for _t, c in seen)
            assert text == b'data: {"chunk": 0}\n\ndata: {"chunk": 1}\n\ndata: {"chunk": 2}\n\n'
            assert len(up.send_times) == 3, up.send_times
            # First bytes must arrive before the final upstream chunk is even
            # sent.  A full-buffer implementation cannot satisfy this.
            assert seen[0][0] < up.send_times[-1] - 0.15, (seen[0][0], up.send_times)
        finally:
            holder.stop()


# e) Request budget exhausted -> error and no further forward.
def test_issue96_s4_e_request_budget_exceeded_returns_error_no_forward():
    with _StubUpstream() as up:
        holder = _holder(up.base, max_requests=1)
        holder.start()
        try:
            auth = _auth(holder)
            first, _, _ = _http_request(holder.base_url, "/v1/chat/completions", headers=auth)
            assert first == 200, first
            second, _, _ = _http_request(holder.base_url, "/v1/chat/completions", headers=auth)
            assert second >= 400, second
            assert len(up.calls) == 1, up.calls
        finally:
            holder.stop()


# e variant: byte budget and wall deadline each refuse before forwarding.
def test_issue96_s4_e_byte_budget_exceeded_returns_error_no_forward():
    with _StubUpstream() as up:
        holder = _holder(up.base, max_bytes=32)
        holder.start()
        try:
            body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x" * 200}]}).encode()
            status, _, _ = _http_request(
                holder.base_url, "/v1/chat/completions", body=body, headers=_auth(holder)
            )
            assert status == 413, status
            assert up.calls == [], up.calls
        finally:
            holder.stop()


def test_issue96_s4_e_wall_deadline_exceeded_returns_error_no_forward():
    with _StubUpstream() as up:
        holder = _holder(up.base, wall_seconds=0.2)
        holder.start()
        try:
            time.sleep(0.35)
            status, _, _ = _http_request(
                holder.base_url, "/v1/chat/completions", headers=_auth(holder)
            )
            assert status == 503, status
            assert up.calls == [], up.calls
        finally:
            holder.stop()


# f) Holder is 1:1 with the run and its port is gone after worker exit.
def test_issue96_s4_f_holder_terminated_after_worker_exit(tmp_path, repo):
    with _StubUpstream(command="echo changed > s4_f.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT") as up:
        runs_dir = tmp_path / "runs"
        env = base_env(
            {
                "AGENTKIT_STUB_TRANSCRIPT": "",
                "AGENTKIT_MODEL": "s4-model",
                "AGENTKIT_API_BASE": up.base,
                "AGENTKIT_API_KEY": REAL_KEY,
                "AGENTKIT_MODEL_CLIENT": "minimal",
            }
        )
        rc, out, raw, err = run_cli(
            ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
            env=env,
        )
        assert rc == 0, (out, raw, err)
        run_id = out["run_id"]
        final = wait_terminal(runs_dir, run_id, env, timeout=25)
        assert final["state"] == "done", final
        status = json.loads((runs_dir / run_id / "status.json").read_text(encoding="utf-8"))
        assert status.get("key_mode") == "holder", status
        holder_pid = int(status["holder_pid"])
        holder_port = int(status["holder_port"])

        def _gone():
            # A reaped or zombie process is not alive; the contract check is
            # that the listening socket is gone.
            from agentkit import store as st

            if st.pid_alive(holder_pid):
                return False
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.2)
                return s.connect_ex(("127.0.0.1", holder_port)) != 0

        _wait_for(_gone, timeout=8.0)


# f variant: holder death mid-run makes the model call fail; no direct fallback.
def test_issue96_s4_f_holder_death_mid_run_is_model_error_without_fallback(tmp_path, repo):
    with _StubUpstream(command="sleep 2") as up:
        runs_dir = tmp_path / "runs"
        env = base_env(
            {
                "AGENTKIT_STUB_TRANSCRIPT": "",
                "AGENTKIT_MODEL": "s4-model",
                "AGENTKIT_API_BASE": up.base,
                "AGENTKIT_API_KEY": REAL_KEY,
                "AGENTKIT_MODEL_CLIENT": "minimal",
            }
        )
        rc, out, raw, err = run_cli(
            ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
            env=env,
        )
        assert rc == 0, (out, raw, err)
        run_id = out["run_id"]
        status_path = runs_dir / run_id / "status.json"
        _wait_for(
            lambda: (
                bool((s := json.loads(status_path.read_text(encoding="utf-8"))).get("holder_pid"))
                and bool(up.calls)
            )
            or bool(up.calls),
            timeout=15,
        )
        status = json.loads(status_path.read_text(encoding="utf-8"))
        holder_pid = int(status["holder_pid"])
        os.kill(holder_pid, signal.SIGKILL)
        final = wait_terminal(runs_dir, run_id, env, timeout=25)
        assert final["state"] == "failed", final
        assert final["reason"] == "model_error", final
        # Exactly the one request that went through the holder reached upstream:
        # the worker did not fall back to a direct call with the real key.
        assert len(up.calls) == 1, up.calls


# Re-attack: redirects from upstream must never be followed, and injected
# headers must not reach the upstream.
def test_issue96_s4_reattack_redirect_not_followed_and_headers_stripped():
    with _StubUpstream(mode="error") as evil:
        with _StubUpstream(mode="error") as up:
            up.redirect_to = f"http://127.0.0.1:{evil.port}/steal"
            holder = _holder(up.base)
            holder.start()
            try:
                caller_token = holder.caller_token
                status, headers, _body = _http_request(
                    holder.base_url,
                    "/v1/chat/completions",
                    headers={
                        **_auth(holder),
                        "Proxy-Authorization": "Basic cHJveHk6cHJveHk=",
                        "X-Forwarded-Host": "attacker.example",
                    },
                )
                assert status >= 400, status
                assert "location" not in headers, headers
                assert up.calls, "upstream was not reached"
                hdrs = up.calls[0]["headers"]
                assert hdrs.get("authorization") == f"Bearer {REAL_KEY}"
                assert caller_token not in json.dumps(hdrs)
                assert "proxy-authorization" not in hdrs
                assert "x-forwarded-host" not in hdrs
                assert evil.calls == [], evil.calls
            finally:
                holder.stop()
