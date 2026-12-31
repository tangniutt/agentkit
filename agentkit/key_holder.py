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
import hmac
import json
import os
import secrets
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

HOLDER_DUMMY_KEY = "agentkit-holder-dummy"
DUMMY_KEY = HOLDER_DUMMY_KEY
PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3
DEFAULT_MAX_REQUESTS = 4096
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_WALL_SECONDS = 4 * 60 * 60.0
DEFAULT_MAX_TOKENS_CAP = 32768
_REDACTED = b"***REDACTED***"
_SUPERVISOR_READY_MARKER = b"SUPERVISOR_SEALED_READY\n"
_SUPERVISOR_READY_TIMEOUT_S = 2.0


class _DuplicateJSONKey(ValueError):
    """Raised when a JSON request object contains duplicate keys."""


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateJSONKey(key)
        obj[key] = value
    return obj


def _get_dumpable() -> int | None:
    """Return Linux PR_GET_DUMPABLE, or None when unavailable."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return int(libc.prctl(int(PR_GET_DUMPABLE), 0, 0, 0, 0))
    except Exception:  # noqa: BLE001
        return None


def _seal_process() -> bool:
    """Set Linux PR_SET_DUMPABLE=0 and verify PR_GET_DUMPABLE==0."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        if int(libc.prctl(int(PR_SET_DUMPABLE), 0, 0, 0, 0)) != 0:
            return False
        return int(libc.prctl(int(PR_GET_DUMPABLE), 0, 0, 0, 0)) == 0
    except Exception:  # noqa: BLE001
        return False


def _is_traced() -> bool:
    """Return True when /proc/self/status reports a non-zero TracerPid."""
    try:
        with open("/proc/self/status", "r", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("TracerPid:"):
                    try:
                        return int(line.split(":", 1)[1].strip()) > 0
                    except ValueError:
                        return True
    except OSError:
        return False
    return False


def _close_quiet(*fds: int | None) -> None:
    for fd in fds:
        if fd is None:
            continue
        try:
            os.close(int(fd))
        except (OSError, TypeError, ValueError):
            pass


def _write_error_ready(fd: int | None, code: str) -> None:
    if fd is None:
        return
    try:
        _write_all_fd(int(fd), json.dumps({"error": code}).encode("utf-8"))
    except (OSError, TypeError, ValueError):
        pass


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


class _HolderHTTPServerMixin:
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, holder: "KeyHolder"):
        self.holder = holder
        super().__init__(server_address, RequestHandlerClass)


class _HolderHandlerMixin:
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

    def send_error(self, code, message=None, explain=None):
        # An oversized Authorization header is an authentication failure for
        # this holder, not an infrastructure error: keep the public contract
        # (403) instead of letting the stdlib HTTP parser emit 431.
        if int(code) == 431:
            self._send_json(403, "authorization header too large")
            return
        super().send_error(code, message, explain)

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
        supplied = (self.headers.get("Authorization") or "").strip()
        expected = f"Bearer {self.holder.caller_token}" if self.holder.caller_token else ""
        # Compare UTF-8 bytes: hmac.compare_digest() rejects non-ASCII str
        # operands with TypeError (an unhandled crash/connection drop), while
        # any malformed, non-ASCII, or oversized Authorization must be a clean
        # 403.  Keep a bounded length before doing the constant-time compare.
        if not expected or not supplied or len(supplied) > 4096:
            self._send_json(403, "holder caller authentication required")
            return
        try:
            supplied_bytes = supplied.encode("utf-8")
            expected_bytes = expected.encode("utf-8")
        except (AttributeError, UnicodeError):
            self._send_json(403, "holder caller authentication required")
            return
        if not hmac.compare_digest(supplied_bytes, expected_bytes):
            self._send_json(403, "holder caller authentication required")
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
            parsed = (
                json.loads(
                    body.decode("utf-8"),
                    object_pairs_hook=_reject_duplicate_json_keys,
                )
                if body
                else {}
            )
        except _DuplicateJSONKey as e:
            self._send_json(400, f"duplicate JSON key: {e}")
            return
        except (ValueError, UnicodeError):
            self._send_json(400, "invalid JSON request body")
            return
        if not isinstance(parsed, dict):
            self._send_json(400, "request body must be a JSON object")
            return
        pinned = self.holder.pinned_model
        if not pinned:
            self._send_json(403, "model pinning is not configured")
            return
        if str(parsed.get("model") or "") != pinned:
            self._send_json(403, "model is pinned by the manager")
            return
        if "n" in parsed:
            n_val = parsed.get("n")
            if isinstance(n_val, bool) or not isinstance(n_val, int) or n_val != 1:
                self._send_json(400, "n must be 1")
                return
        cap = self.holder.max_tokens_cap
        if cap is not None:
            for field in ("max_tokens", "max_completion_tokens"):
                if field not in parsed:
                    continue
                val = parsed.get(field)
                if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                    self._send_json(400, f"{field} must be a positive integer")
                    return
                if val > cap:
                    self._send_json(400, f"{field} exceeds holder cap {cap}")
                    return
        allowed_fields = {
            "model", "messages", "tools", "tool_choice", "temperature",
            "top_p", "max_tokens", "max_completion_tokens", "n", "stream",
            "stop", "response_format", "user", "presence_penalty",
            "frequency_penalty", "seed", "parallel_tool_calls", "logprobs",
            "top_logprobs", "reasoning_effort",
        }
        if any(k not in allowed_fields for k in parsed):
            self._send_json(400, "request field not allowed")
            return
        if "max_tokens" not in parsed and "max_completion_tokens" not in parsed:
            effective_cap = cap if cap is not None else DEFAULT_MAX_TOKENS_CAP
            parsed["max_tokens"] = effective_cap
        forward_body = json.dumps(
            parsed, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        try:
            self.holder.charge_request(len(forward_body))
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
        req = urllib.request.Request(upstream_url, data=forward_body, headers=headers, method="POST")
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


_SERVER_CLASSES: tuple[type, type] | None = None


def _server_classes() -> tuple[type, type]:
    """Import http.server only after the holder has sealed itself."""
    global _SERVER_CLASSES
    if _SERVER_CLASSES is None:
        import http.server

        class _HolderHTTPServer(_HolderHTTPServerMixin, http.server.ThreadingHTTPServer):
            pass

        class _HolderHandler(_HolderHandlerMixin, http.server.BaseHTTPRequestHandler):
            pass

        _SERVER_CLASSES = (_HolderHTTPServer, _HolderHandler)
    return _SERVER_CLASSES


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
        caller_token: str | None = None,
        pinned_model: str | None = None,
        max_tokens_cap: int | None = DEFAULT_MAX_TOKENS_CAP,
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
        self.caller_token = str(caller_token) if caller_token else (
            "agentkit-holder-" + secrets.token_urlsafe(32)
        )
        self.pinned_model = str(pinned_model).strip() if pinned_model is not None else ""
        self.pinned_model = self.pinned_model or None
        self.max_tokens_cap = (
            None if max_tokens_cap is None else max(1, int(max_tokens_cap))
        )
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
        self._rebuild_opener()
        self._lock = threading.Lock()
        self._requests_used = 0
        self._bytes_used = 0
        self._server: _HolderHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = int(port)
        self.base_url: str | None = None

    def _rebuild_opener(self) -> None:
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(self._proxies),
            urllib.request.HTTPSHandler(context=self._ssl_context),
            _NoRedirectHandler(),
        )

    def configure_secret(
        self,
        api_key: str,
        *,
        caller_token: str | None = None,
        proxies: dict[str, str] | None = None,
        pinned_model: str | None = None,
        max_tokens_cap: int | None = None,
    ) -> None:
        """Install the credential only after the holder is sealed and ready."""
        self.api_key = str(api_key or "")
        if caller_token:
            self.caller_token = str(caller_token)
        if proxies is not None:
            self._proxies = _proxy_map(proxies)
        if pinned_model is not None:
            self.pinned_model = str(pinned_model).strip() or None
        if max_tokens_cap is not None:
            self.max_tokens_cap = max(1, int(max_tokens_cap))
        self._rebuild_opener()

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
        srv_cls, handler_cls = _server_classes()
        srv = srv_cls(("127.0.0.1", int(self.port)), handler_cls, self)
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


def _wait_supervisor_sealed_ready(fd: int, timeout: float) -> bool:
    """Wait for the supervisor child's sealed-ready marker (stdlib only)."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    data = bytearray()
    while True:
        if _SUPERVISOR_READY_MARKER in data:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            readable, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            return False
        if not readable:
            return False
        try:
            chunk = os.read(fd, 256)
        except OSError:
            return False
        if not chunk:
            return _SUPERVISOR_READY_MARKER in data
        data.extend(chunk)
        if len(data) > 4096:
            return False


def _worker_gone(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return True
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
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


def _maybe_invoke_supervisor(
    runs_dir: str | None,
    run_id: str | None,
    api_key: str,
    supervisor_spec: Any,
) -> None:
    """Spawn the terminal supervisor from stdlib-only holder code.

    The manager supplies the already-built supervisor argv/env in the private
    secret payload.  The holder process itself never imports package code from
    a worker-writable sys.path; it only hands the credential over a one-time
    pipe fd to the separately spawned supervisor.
    """
    if not runs_dir or not run_id or not api_key:
        return
    if not isinstance(supervisor_spec, dict):
        return
    try:
        run_dir = os.path.join(str(runs_dir), str(run_id))
        with open(os.path.join(run_dir, "status.json"), "r", encoding="utf-8") as fh:
            status = json.load(fh)
        if not isinstance(status, dict) or status.get("state") not in ("done", "failed"):
            return
        state_path = os.path.join(run_dir, "supervisor-state.json")
        if os.path.exists(state_path):
            try:
                with open(state_path, "r", encoding="utf-8") as fh:
                    state = json.load(fh)
                if isinstance(state, dict) and state.get("acked_id"):
                    return
            except (OSError, ValueError):
                pass
        cmd = [str(x) for x in (supervisor_spec.get("cmd") or [])]
        if not cmd:
            return
        env = {
            str(k): str(v)
            for k, v in (supervisor_spec.get("env") or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        }
        allowed = bool(supervisor_spec.get("key_handoff_allowed"))
        refused = bool(supervisor_spec.get("key_handoff_refused"))
        raw_proxy_creds = supervisor_spec.get("proxy_credentials")
        proxy_creds: dict[str, str] = {}
        if isinstance(raw_proxy_creds, dict):
            for name, value in raw_proxy_creds.items():
                if (
                    isinstance(name, str)
                    and name in (
                        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                        "http_proxy", "https_proxy", "all_proxy",
                    )
                    and isinstance(value, str)
                    and value
                ):
                    proxy_creds[name] = value
        read_fd: int | None = None
        key_w: int | None = None
        ready_r: int | None = None
        ready_w: int | None = None
        proxy_r: int | None = None
        proxy_w: int | None = None
        try:
            if allowed:
                # Issue #112 M4: empty pipes only.  The child seals and signals
                # sealed-ready before the holder writes the credential.
                read_fd, key_w = os.pipe()
                ready_r, ready_w = os.pipe()
                os.set_inheritable(read_fd, True)
                os.set_inheritable(ready_w, True)
                cmd = [
                    *cmd,
                    "--api-key-fd",
                    str(read_fd),
                    "--sealed-ready-fd",
                    str(ready_w),
                ]
                if proxy_creds:
                    proxy_r, proxy_w = os.pipe()
                    os.set_inheritable(proxy_r, True)
                    cmd += ["--proxy-fd", str(proxy_r)]
            elif refused:
                cmd = [*cmd, "--key-handoff-refused"]
            subprocess.Popen(
                cmd,
                cwd="/",
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
                pass_fds=tuple(
                    fd for fd in (read_fd, ready_w, proxy_r) if fd is not None
                ),
            )
            for child_fd in (read_fd, ready_w, proxy_r):
                if child_fd is not None:
                    try:
                        os.close(child_fd)
                    except OSError:
                        pass
            read_fd = ready_w = proxy_r = None
            if key_w is not None and ready_r is not None:
                if _wait_supervisor_sealed_ready(
                    ready_r, _SUPERVISOR_READY_TIMEOUT_S
                ):
                    _write_all_fd(key_w, api_key.encode("utf-8"))
                    if proxy_w is not None:
                        _write_all_fd(
                            proxy_w,
                            json.dumps(proxy_creds, separators=(",", ":")).encode(
                                "utf-8"
                            ),
                        )
        finally:
            for fd in (read_fd, key_w, ready_r, ready_w, proxy_r, proxy_w):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
    except Exception:  # noqa: BLE001 - cleanup hook must never crash holder
        return


def main(argv: list[str] | None = None) -> int:
    """Internal process entry point used by the manager spawner."""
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

    # K1: seal and verify the tracer state before any secret can exist in this
    # process.  Failure is fail-closed: never continue to read --secret-fd.
    if not _seal_process():
        _write_error_ready(args.ready_fd, "seal_failed")
        _close_quiet(args.ready_fd, args.secret_fd, args.control_fd)
        return 2
    if _get_dumpable() != 0:
        _write_error_ready(args.ready_fd, "dumpable")
        _close_quiet(args.ready_fd, args.secret_fd, args.control_fd)
        return 2
    if _is_traced():
        _write_error_ready(args.ready_fd, "traced")
        _close_quiet(args.ready_fd, args.secret_fd, args.control_fd)
        return 2

    # Start the listener before HOLDER_READY so the manager learns the port,
    # but with no credential and no caller token: every request is 403 until
    # the manager has received HOLDER_READY and sent the secret payload.
    holder = KeyHolder(
        args.upstream,
        "",
        max_requests=args.max_requests,
        max_bytes=args.max_bytes,
        wall_seconds=args.wall_seconds,
        caller_token="",
    )
    worker_pid: int | None = None
    done = threading.Event()
    try:
        base_url = holder.start()
        code_origin = str(globals().get("__file__") or "")
        if not code_origin or code_origin.startswith("<"):
            code_origin = "memfd:agentkit-key-holder"
        ready = json.dumps(
            {
                "ready": "HOLDER_READY",
                "sealed": True,
                "port": holder.port,
                "base_url": base_url,
                "pid": os.getpid(),
                "sys_path": list(sys.path),
                "holder_code_origin": code_origin,
            }
        ).encode("utf-8")
        try:
            _write_all_fd(args.ready_fd, ready)
        except OSError:
            holder.stop()
            _close_quiet(args.secret_fd, args.control_fd)
            return 2
        finally:
            _close_quiet(args.ready_fd)

        secret_raw = _read_all_fd(args.secret_fd)
        if not secret_raw:
            return 2
        try:
            secret_obj = json.loads(secret_raw.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeError):
            return 2
        if not isinstance(secret_obj, dict):
            return 2
        api_key = str(secret_obj.get("api_key") or "")
        caller_token = str(secret_obj.get("holder_token") or "")
        proxies = secret_obj.get("proxies") if isinstance(secret_obj.get("proxies"), dict) else {}
        if not api_key or not caller_token:
            return 2
        pinned_model = secret_obj.get("pinned_model")
        max_tokens_cap = secret_obj.get("max_tokens_cap")
        holder.configure_secret(
            api_key,
            caller_token=caller_token,
            proxies=proxies,
            pinned_model=str(pinned_model) if pinned_model else None,
            max_tokens_cap=max_tokens_cap if isinstance(max_tokens_cap, int) else None,
        )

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
        holder.stop()
        if worker_pid is not None:
            _maybe_invoke_supervisor(
                args.runs_dir, args.run_id, api_key, secret_obj.get("supervisor")
            )
        return 0
    finally:
        holder.stop()


if __name__ == "__main__":
    raise SystemExit(main())
