"""Local key-holder proxy for model calls (issue #96 slice S4).

The worker never receives the real model credential.  Instead, the manager
starts a sibling holder process that:

* binds an ephemeral port on 127.0.0.1;
* accepts only the OpenAI-compatible chat-completions request the client
  actually makes (POST, one pinned path);
* forwards to ONE upstream pinned by the manager's configured scheme/host/port;
* strips worker-supplied Authorization/proxy headers and injects the real key
  only on the upstream leg;
* streams response chunks incrementally with no whole-body buffering; and
* enforces request, byte, and wall-clock budgets before forwarding.

This module is an internal helper, not a public CLI.  It uses only the Python
standard library.
"""

from __future__ import annotations

import argparse
import base64
import http.server
import json
import os
import select
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HOLDER_DUMMY_KEY = "agentkit-holder-dummy"
DUMMY_KEY = HOLDER_DUMMY_KEY
PR_SET_DUMPABLE = 4


def _seal_process() -> bool:
    """Set Linux PR_SET_DUMPABLE=0 (best effort; stdlib ctypes only).

    The holder process calls this before reading the secret pipe so the real
    credential is never resident in a dumpable process.  Unsupported platforms
    or restricted seccomp environments return False and never raise.
    """
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return int(libc.prctl(int(PR_SET_DUMPABLE), 0, 0, 0, 0)) == 0
    except Exception:  # noqa: BLE001 - hardening must never crash the holder
        return False
DEFAULT_MAX_REQUESTS = 4096
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_WALL_SECONDS = 4 * 60 * 60.0
_REDACTED = b"***REDACTED***"


class _BudgetExceeded(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so Authorization cannot cross to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def _secret_variants(secret: str) -> list[bytes]:
    raw = str(secret or "").encode("utf-8")
    if not raw:
        return []
    variants = {raw}
    try:
        variants.add(base64.b64encode(raw))
    except Exception:  # noqa: BLE001
        pass
    try:
        hx = raw.hex().encode("ascii")
        variants.add(hx)
        variants.add(hx.upper())
    except Exception:  # noqa: BLE001
        pass
    return sorted((v for v in variants if v), key=len, reverse=True)


def _redact_bytes(data: bytes, variants: list[bytes]) -> bytes:
    if not data or not variants:
        return data
    out = bytes(data)
    for variant in variants:
        if variant in out:
            out = out.replace(variant, _REDACTED)
    return out


class _StreamRedactor:
    """Redact the real key from a streaming body without buffering it whole.

    Only the longest suffix that could still be a prefix of a secret variant
    is retained across chunk boundaries; ordinary SSE chunks are forwarded
    immediately.
    """

    def __init__(self, secret: str):
        self._variants = _secret_variants(secret)
        self._pending = bytearray()

    def feed(self, chunk: bytes) -> bytes:
        if chunk:
            self._pending.extend(chunk)
        if not self._variants:
            out = bytes(self._pending)
            self._pending.clear()
            return out
        data = _redact_bytes(bytes(self._pending), self._variants)
        keep = 0
        for variant in self._variants:
            limit = min(len(variant) - 1, len(data))
            for n in range(limit, 0, -1):
                if data.endswith(variant[:n]):
                    if n > keep:
                        keep = n
                    break
        if keep:
            out = data[:-keep]
            self._pending = bytearray(data[-keep:])
        else:
            out = data
            self._pending.clear()
        return out

    def finish(self) -> bytes:
        if not self._pending:
            return b""
        out = _redact_bytes(bytes(self._pending), self._variants)
        self._pending.clear()
        return out


def parse_upstream(upstream_base: str) -> dict[str, Any]:
    """Validate and pin one upstream from a manager-configured API base."""
    if not isinstance(upstream_base, str) or not upstream_base.strip():
        raise ValueError("upstream base is required")
    parts = urllib.parse.urlsplit(upstream_base.strip())
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("upstream scheme must be http or https")
    host = parts.hostname
    if not host:
        raise ValueError("upstream host is required")
    if parts.username or parts.password:
        raise ValueError("upstream base must not embed credentials")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as e:
        raise ValueError("invalid upstream port") from e
    base_path = parts.path.rstrip("/")
    if base_path and not base_path.startswith("/"):
        raise ValueError("invalid upstream path")
    for segment in base_path.split("/"):
        if segment in (".", ".."):
            raise ValueError("invalid upstream path")
    return {
        "scheme": scheme,
        "host": host,
        "port": int(port),
        "base_path": base_path,
        "allowed_path": base_path + "/chat/completions",
    }


def _proxy_map(proxies: dict[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(proxies, dict):
        return out
    for name, value in proxies.items():
        if not isinstance(name, str) or not isinstance(value, str) or not value:
            continue
        low = name.lower()
        if low.endswith("_proxy"):
            low = low[:-6]
        if low in ("http", "https", "all"):
            out[low] = value
    return out


class _HolderHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, holder: "KeyHolder"):
        self.holder = holder
        super().__init__(server_address, RequestHandlerClass)


class _HolderHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "agentkit-key-holder/0.1"
    sys_version = ""

    # Any method other than POST is refused with 403 rather than 501.
    def __getattr__(self, name: str):
        if name.startswith("do_"):
            return self._forbidden
        raise AttributeError(name)

    def log_message(self, *_args):
        # Never log request headers or upstream details: no key material.
        return

    @property
    def holder(self) -> "KeyHolder":
        return self.server.holder  # type: ignore[attr-defined]

    def _forbidden(self) -> None:
        self._send_json(403, "forbidden method")

    def _send_json(self, code: int, message: str) -> None:
        payload = json.dumps(
            {"error": {"message": message, "type": "key_holder_error"}}
        ).encode("utf-8")
        self.send_response(int(code))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(payload)
            self.wfile.flush()
        except OSError:
            pass
        self.close_connection = True

    def _host_allowed(self) -> bool:
        values = self.headers.get_all("Host") or []
        if len(values) > 1:
            return False
        if not values:
            return True
        expected = {f"127.0.0.1:{self.holder.port}", f"localhost:{self.holder.port}"}
        return values[0].strip().lower() in expected

    def _target_allowed(self) -> bool:
        raw = self.path
        if not isinstance(raw, str) or not raw:
            return False
        # Reject absolute-URI request lines, traversal, encoded paths, query
        # strings and fragments.  The only accepted value is the exact pinned
        # chat-completions path.
        if (
            "://" in raw
            or raw.startswith("//")
            or "\\" in raw
            or "?" in raw
            or "#" in raw
            or "%" in raw
            or ".." in raw
            or any(ord(ch) < 0x20 for ch in raw)
        ):
            return False
        return raw == self.holder.allowed_path

    def do_POST(self) -> None:  # noqa: N802
        if not self._target_allowed() or not self._host_allowed():
            self._send_json(403, "forbidden path or host")
            return
        if (self.headers.get("Transfer-Encoding") or "").strip():
            self._send_json(403, "chunked request bodies are not allowed")
            return
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            length = 0
        else:
            try:
                length = int(str(raw_len).strip())
            except (TypeError, ValueError):
                self._send_json(400, "invalid content-length")
                return
        if length < 0:
            self._send_json(400, "invalid content-length")
            return
        if length > self.holder.max_bytes:
            self._send_json(413, "byte budget exceeded")
            return
        try:
            self.holder.precheck_request(length)
        except _BudgetExceeded as e:
            self._send_json(e.status, e.message)
            return
        body = b""
        if length:
            try:
                body = self.rfile.read(length)
            except OSError:
                self._send_json(400, "incomplete request body")
                return
            if len(body) != length:
                self._send_json(400, "incomplete request body")
                return
        try:
            self.holder.charge_request(len(body))
        except _BudgetExceeded as e:
            self._send_json(e.status, e.message)
            return

        # Build the upstream request from scratch: no worker headers are
        # copied except a bounded Accept header.  In particular worker
        # Authorization/Proxy-Authorization/Host can never reach upstream.
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": "agentkit-key-holder/0.1",
        }
        accept = (self.headers.get("Accept") or "").strip()
        if accept and "\r" not in accept and "\n" not in accept and len(accept) <= 256:
            headers["Accept"] = accept
        if self.holder.api_key:
            headers["Authorization"] = f"Bearer {self.holder.api_key}"

        upstream_url = self.holder.upstream_url
        req = urllib.request.Request(upstream_url, data=body, headers=headers, method="POST")
        try:
            resp = self.holder.opener.open(req, timeout=self.holder.request_timeout())
        except urllib.error.HTTPError as e:
            # HTTPError is also a response object.  Redirects (3xx) are never
            # followed; return an error and never forward Location.
            if 300 <= int(e.code) < 400:
                try:
                    e.close()
                except Exception:  # noqa: BLE001
                    pass
                self._send_json(502, "upstream redirect refused")
                return
            self._relay_response(e.code, e.headers, e)
            return
        except (urllib.error.URLError, OSError, TimeoutError):
            self._send_json(502, "upstream request failed")
            return
        except Exception:  # noqa: BLE001 - fail closed, never fallback
            self._send_json(502, "upstream request failed")
            return
        self._relay_response(resp.status, resp.headers, resp)

    @staticmethod
    def _read_chunk(resp: Any, size: int = 65536) -> bytes:
        reader = getattr(resp, "read1", None)
        if reader is not None:
            try:
                chunk = reader(size)
                return bytes(chunk) if chunk else b""
            except (AttributeError, TypeError):
                pass
        chunk = resp.read(size)
        return bytes(chunk) if chunk else b""

    def _relay_response(self, status: int, headers: Any, resp: Any) -> None:
        # Redirects are explicit errors; never copy Location anywhere.
        try:
            if 300 <= int(status) < 400:
                self._send_json(502, "upstream redirect refused")
                return
            content_type = "application/json"
            if headers is not None:
                raw_ct = headers.get("Content-Type")
                if isinstance(raw_ct, str) and raw_ct.strip():
                    content_type = raw_ct.strip().replace("\r", "").replace("\n", "")
            first = self._read_chunk(resp)
            if first:
                try:
                    self.holder.charge_response(len(first))
                except _BudgetExceeded as e:
                    self._send_json(e.status, e.message)
                    return
            self.send_response(int(status))
            self.send_header("Content-Type", content_type)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            redactor = _StreamRedactor(self.holder.api_key)
            try:
                if first:
                    out = redactor.feed(first)
                    if out:
                        self._write_chunk(out)
                while True:
                    if self.holder.deadline_expired():
                        raise _BudgetExceeded(503, "wall deadline exceeded")
                    chunk = self._read_chunk(resp)
                    if not chunk:
                        break
                    self.holder.charge_response(len(chunk))
                    out = redactor.feed(chunk)
                    if out:
                        self._write_chunk(out)
                tail = redactor.finish()
                if tail:
                    self._write_chunk(tail)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except _BudgetExceeded:
                # Headers are already committed: abort the stream so the client
                # observes an error, never a silent bypass.
                self.close_connection = True
            except (OSError, ValueError):
                self.close_connection = True
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def _write_chunk(self, data: bytes) -> None:
        if not data:
            return
        self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
        self.wfile.flush()


class KeyHolder:
    """In-process/standalone local proxy that holds one real credential."""

    def __init__(
        self,
        upstream_base: str,
        api_key: str,
        *,
        max_requests: int = DEFAULT_MAX_REQUESTS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        wall_seconds: float | None = DEFAULT_WALL_SECONDS,
        proxies: dict[str, str] | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
    ):
        info = parse_upstream(upstream_base)
        if host not in ("127.0.0.1",):
            raise ValueError("key holder must bind 127.0.0.1")
        self.upstream_base = upstream_base
        self.scheme = info["scheme"]
        self.upstream_host = info["host"]
        self.upstream_port = info["port"]
        self.base_path = info["base_path"]
        self.allowed_path = info["allowed_path"]
        self.api_key = str(api_key or "")
        self.max_requests = max(0, int(max_requests))
        self.max_bytes = max(0, int(max_bytes))
        self._deadline = (
            None
            if wall_seconds is None
            else time.monotonic() + max(0.0, float(wall_seconds))
        )
        self._proxies = _proxy_map(proxies)
        host_for_url = (
            f"[{self.upstream_host}]"
            if ":" in self.upstream_host and not self.upstream_host.startswith("[")
            else self.upstream_host
        )
        upstream_netloc = f"{host_for_url}:{self.upstream_port}"
        self._upstream_url = urllib.parse.urlunsplit(
            (self.scheme, upstream_netloc, self.allowed_path, "", "")
        )
        # Freeze the parent-provided TLS trust configuration at holder start.
        # create_default_context() keeps certificate and hostname verification
        # enabled; later changes to a worker's proxy/CA environment cannot
        # influence this holder's upstream leg.
        self._ssl_context = ssl.create_default_context()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(self._proxies),
            urllib.request.HTTPSHandler(context=self._ssl_context),
            _NoRedirectHandler(),
        )
        self._lock = threading.Lock()
        self._requests_used = 0
        self._bytes_used = 0
        self._server: _HolderHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = int(port)
        self.base_url: str | None = None

    @property
    def upstream_url(self) -> str:
        return self._upstream_url

    def deadline_expired(self) -> bool:
        return self._deadline is not None and time.monotonic() >= self._deadline

    def request_timeout(self) -> float:
        if self._deadline is None:
            return 300.0
        remaining = self._deadline - time.monotonic()
        return max(0.05, min(300.0, remaining))

    def _check_locked(self, request_bytes: int = 0) -> None:
        if self.deadline_expired():
            raise _BudgetExceeded(503, "wall deadline exceeded")
        if self._requests_used >= self.max_requests:
            raise _BudgetExceeded(429, "request budget exceeded")
        if request_bytes < 0 or self._bytes_used + request_bytes > self.max_bytes:
            raise _BudgetExceeded(413, "byte budget exceeded")

    def precheck_request(self, request_bytes: int) -> None:
        with self._lock:
            self._check_locked(request_bytes)

    def charge_request(self, request_bytes: int) -> None:
        with self._lock:
            self._check_locked(request_bytes)
            self._requests_used += 1
            self._bytes_used += int(request_bytes)

    def charge_response(self, byte_count: int) -> None:
        with self._lock:
            if self.deadline_expired():
                raise _BudgetExceeded(503, "wall deadline exceeded")
            if self._bytes_used + int(byte_count) > self.max_bytes:
                raise _BudgetExceeded(413, "byte budget exceeded")
            self._bytes_used += int(byte_count)

    def start(self) -> str:
        if self._server is not None:
            return self.base_url or ""
        srv = _HolderHTTPServer(("127.0.0.1", int(self.port)), _HolderHandler, self)
        self._server = srv
        self.port = int(srv.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}{self.base_path}"
        self._thread = threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="agentkit-key-holder",
            daemon=True,
        )
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def __enter__(self) -> "KeyHolder":
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()


# Convenient aliases for internal callers/tests.
KeyHolderServer = KeyHolder
HolderServer = KeyHolder


def start_key_holder(upstream_base: str, api_key: str, **kwargs) -> KeyHolder:
    holder = KeyHolder(upstream_base, api_key, **kwargs)
    holder.start()
    return holder


def _read_all_fd(fd: int | None, limit: int = 1024 * 1024) -> bytes:
    if fd is None:
        return b""
    out = bytearray()
    try:
        while len(out) < limit:
            chunk = os.read(int(fd), 4096)
            if not chunk:
                break
            out.extend(chunk)
    finally:
        try:
            os.close(int(fd))
        except OSError:
            pass
    return bytes(out)


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _worker_gone(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return True
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        after = raw.rsplit(")", 1)[1].strip()
        state = after.split(" ", 1)[0] if after else ""
        return state in ("Z", "X", "x")
    except OSError:
        return True


def _read_control_pid(fd: int | None) -> int | None:
    if fd is None:
        return None
    buf = bytearray()
    try:
        while len(buf) < 128:
            chunk = os.read(int(fd), 128)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
    except OSError:
        pass
    finally:
        try:
            os.close(int(fd))
        except OSError:
            pass
    try:
        line = bytes(buf).splitlines()[0].decode("ascii", errors="replace").strip()
        pid = int(line)
        return pid if pid > 1 else None
    except (IndexError, ValueError):
        return None


def _maybe_invoke_supervisor(runs_dir: str | None, run_id: str | None, api_key: str) -> None:
    if not runs_dir or not run_id or not api_key:
        return
    try:
        from . import store as st
        from . import supervisor as duty

        store = st.RunStore(Path(runs_dir))
        run_dir = store.run_dir(run_id)
        status = st.read_json(run_dir / "status.json")
        if not isinstance(status, dict) or status.get("state") not in ("done", "failed"):
            return
        state = st.read_json(run_dir / "supervisor-state.json")
        if isinstance(state, dict) and state.get("acked_id"):
            return
        allowed = st.key_handoff_allowed()
        if allowed:
            duty.invoke_supervisor(store, api_key=api_key, wait_s=0.0)
        else:
            duty.invoke_supervisor(store, key_handoff_refused=True, wait_s=0.0)
    except Exception:  # noqa: BLE001 - cleanup hook must never crash holder
        return


def main(argv: list[str] | None = None) -> int:
    """Internal process entry point used by the manager spawner."""
    # Seal before parsing argv or reading the secret fd.  The secret pipe is
    # the only copy of the real credential outside the manager; reading it
    # while dumpable would expose /proc/<pid>/mem and /proc/<pid>/fd to
    # same-UID processes.
    _seal_process()
    parser = argparse.ArgumentParser(prog="agentkit.key_holder")
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--secret-fd", type=int, required=True)
    parser.add_argument("--ready-fd", type=int, required=True)
    parser.add_argument("--control-fd", type=int, required=True)
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--wall-seconds", type=float, default=DEFAULT_WALL_SECONDS)
    parser.add_argument("--runs-dir", default=None)
    parser.add_argument("--run-id", default=None)
    args = parser.parse_args(argv)

    secret_raw = _read_all_fd(args.secret_fd)
    try:
        secret_obj = json.loads(secret_raw.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeError):
        secret_obj = {"api_key": secret_raw.decode("utf-8", errors="replace")}
    if isinstance(secret_obj, dict):
        api_key = str(secret_obj.get("api_key") or "")
        proxies = secret_obj.get("proxies") if isinstance(secret_obj.get("proxies"), dict) else {}
    else:
        api_key = str(secret_obj or "")
        proxies = {}

    holder = KeyHolder(
        args.upstream,
        api_key,
        max_requests=args.max_requests,
        max_bytes=args.max_bytes,
        wall_seconds=args.wall_seconds,
        proxies=proxies,
    )
    worker_pid: int | None = None
    done = threading.Event()
    try:
        base_url = holder.start()
        ready = json.dumps(
            {"port": holder.port, "base_url": base_url, "pid": os.getpid()}
        ).encode("utf-8")
        try:
            _write_all_fd(args.ready_fd, ready)
        finally:
            try:
                os.close(args.ready_fd)
            except OSError:
                pass

        def _watch() -> None:
            nonlocal worker_pid
            worker_pid = _read_control_pid(args.control_fd)
            if worker_pid is not None:
                while not done.is_set() and not _worker_gone(worker_pid):
                    time.sleep(0.05)
            done.set()

        threading.Thread(target=_watch, name="agentkit-holder-watch", daemon=True).start()
        while not done.wait(0.2):
            pass
        # Release the listening port immediately when the worker is gone.
        holder.stop()
        if worker_pid is not None:
            _maybe_invoke_supervisor(args.runs_dir, args.run_id, api_key)
        return 0
    finally:
        holder.stop()


if __name__ == "__main__":
    raise SystemExit(main())
