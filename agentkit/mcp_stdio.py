# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP1: a tiny stdio MCP client (newline-delimited JSON-RPC), stdlib only.

Two consumers, one implementation:
- :mod:`agentkit.toolcat` does one handshake + ``tools/list`` per registered server and caches
  the result; ``agentkit mcp-filter`` spawns the real server and forwards ``tools/call``.

The protocol subset is what a client needs to list and call tools: ``initialize`` ->
``notifications/initialized`` -> ``tools/list`` (following ``nextCursor``) -> ``tools/call``.
Framing is newline-delimited JSON as the MCP stdio transport specifies; a server that prints
non-JSON noise on stdout is tolerated (the line is skipped) but its absence is an error.

Nothing here logs argument values: a tool argument may be anything, and events must stay
redacted (C-03). Callers record only names, outcomes and stable codes.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from .core import AKError
from .executor import EXECUTOR, SpawnPolicy

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = {"2025-06-18", "2025-11-25"}
SERVER_INFO = {"name": "agentkit-mcp-stdio", "version": "0.3.0"}
DEFAULT_TIMEOUT = 20.0
CALL_TIMEOUT = 120.0


class StdioClient:
    """One child MCP server, one request at a time. Not thread-safe; one client per server."""

    def __init__(self, argv: list, env: Optional[dict] = None, cwd: Optional[Path] = None,
                 timeout: float = DEFAULT_TIMEOUT):
        self.argv = [str(x) for x in argv]
        self.env = dict(os.environ if env is None else env)
        self.cwd = Path(cwd) if cwd else None
        self.timeout = float(timeout)
        self.proc: Optional[subprocess.Popen] = None
        self._lines: "queue.Queue" = queue.Queue()
        self._next_id = 0
        self.server_info: dict = {}
        self.protocol_version = ""

    # ------------------------------------------------------------ lifecycle
    def start(self, timeout: Optional[float] = None) -> dict:
        """Spawn + initialize. Returns the initialize result; raises AK-TOOLCAT-HANDSHAKE."""
        if self.proc is not None:
            return {"serverInfo": self.server_info, "protocolVersion": self.protocol_version}
        try:
            self.proc = EXECUTOR.spawn(SpawnPolicy(
                kind="mcp", argv=tuple(self.argv), cwd=self.cwd, env_mode="explicit",
                env=tuple(self.env.items()), stdin="pipe", stdout="pipe", stderr="devnull"))
        except (OSError, ValueError) as e:
            raise AKError(f"cannot start MCP server {self.argv[0]!r}", str(e)[:200],
                          "check [mcp_servers] command/args; agentkit tools refresh",
                          code="AK-TOOLCAT-HANDSHAKE") from None
        threading.Thread(target=self._reader, daemon=True).start()
        try:
            result = self.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "agentkit", "version": "0.3.0"},
            }, timeout=timeout)
            version = str(result.get("protocolVersion") or PROTOCOL_VERSION)
            if version not in SUPPORTED_VERSIONS:
                raise AKError(f"MCP server speaks unsupported protocol version {version!r}",
                              "agentkit supports 2025-06-18 and 2025-11-25",
                              "agentkit tools refresh --server NAME", code="AK-TOOLCAT-HANDSHAKE")
            self.protocol_version = version
            self.server_info = result.get("serverInfo") or {}
            self.notify("notifications/initialized", {})
            return result
        except AKError:
            self.close()
            raise
        except Exception as e:  # never leak a traceback; stable code wins
            self.close()
            raise AKError("MCP server handshake failed", f"{type(e).__name__}: {e}"[:200],
                          "agentkit tools refresh --server NAME", code="AK-TOOLCAT-HANDSHAKE") from None

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, 15)
                else:
                    proc.terminate()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # ------------------------------------------------------------ transport
    def _reader(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw in proc.stdout:
                self._lines.put(raw)
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)

    def _send(self, message: dict) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise AKError("MCP server is not running", "the child process is gone",
                          "agentkit tools refresh", code="AK-TOOLCAT-HANDSHAKE")
        try:
            proc.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as e:
            raise AKError("MCP server closed its input", str(e)[:160],
                          "agentkit tools refresh --server NAME", code="AK-TOOLCAT-HANDSHAKE") from None

    def _receive(self, req_id: int, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AKError(f"MCP server did not answer id={req_id} within {timeout:.0f}s",
                              "the server hung or failed to start",
                              "agentkit tools refresh --server NAME", code="AK-TOOLCAT-HANDSHAKE")
            try:
                raw = self._lines.get(timeout=min(left, 1.0))
            except queue.Empty:
                continue
            if raw is None:
                proc = self.proc
                code = proc.poll() if proc is not None else None
                raise AKError("MCP server exited during the handshake",
                              f"exit code {code}",
                              "run the server by hand to see its error; agentkit tools refresh",
                              code="AK-TOOLCAT-HANDSHAKE")
            try:
                message = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue  # a server that logs to stdout: skip the noise, keep waiting
            if not isinstance(message, dict):
                continue
            if message.get("id") == req_id and ("result" in message or "error" in message):
                return message
            # notifications and server->client requests are not part of this subset

    def request(self, method: str, params: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
        """Send a request and return its ``result``. An MCP ``error`` becomes AKError."""
        self._next_id += 1
        req_id = self._next_id
        message = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        response = self._receive(req_id, self.timeout if timeout is None else float(timeout))
        if "error" in response:
            err = response.get("error") or {}
            raise AKError(f"MCP {method} failed: {err.get('message') or 'error'}",
                          json.dumps(err, ensure_ascii=False)[:200], None, data=err,
                          code="AK-TOOLCAT-HANDSHAKE" if method != "tools/call" else "AK-MCP-FILTER-CALL")
        result = response.get("result")
        return result if isinstance(result, dict) else {"result": result}

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    # ------------------------------------------------------------ convenience
    def list_tools(self, timeout: Optional[float] = None) -> list:
        tools: list = []
        cursor = None
        for _ in range(50):  # a runaway paginating server must not loop forever
            params = {"cursor": cursor} if cursor else {}
            result = self.request("tools/list", params, timeout=timeout)
            batch = result.get("tools")
            if isinstance(batch, list):
                tools.extend(item for item in batch if isinstance(item, dict) and item.get("name"))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict, timeout: Optional[float] = None) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}},
                            timeout=CALL_TIMEOUT if timeout is None else timeout)
