# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP1: ``agentkit mcp-filter`` — the boundary that enforces a task's tool selection.

Each CLI's allow-list is not a reliable way to keep an unselected tool's schema out of the
prompt (it differs per CLI and is unverified), so the selection is enforced here instead:
``agentkit mcp-filter --task ID --server NAME`` runs as one stdio MCP server, spawns the real
server, and

- ``tools/list`` returns ONLY the tools the task's selection picked for this server, with the
  compact one-line description. The ``inputSchema`` stays complete and legal — a truncated
  schema would make a legal call fail.
- ``tools/call`` forwards to the real server; anything not served is refused with
  ``AK-MCP-FILTER-DENIED`` and recorded as one event in the task's event log.
- ``script__<name>`` tools for this task's granted scripts are served here too, through the
  same ``scripts.run_granted`` check the WP2 shim uses (one implementation, no drift).

The task record is the only source of truth; the caller's environment never widens it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .core import AKError, dumps

SERVER_INFO = {"name": "agentkit-mcp-filter", "version": __version__}
SCRIPT_SERVER = "agentkit_scripts"


def _result(req_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str, data: Any = None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _log(root, task: dict, event: str, **extra) -> None:
    """One redacted event per tool call (selected / refused) in the task's event log.

    Shape: event=tool_call, fields server, tool, status ("selected"|"refused"|"forwarded"|
    "error"), error_code when refused/failed. Argument values are never recorded."""
    try:
        from .events import EventLog

        EventLog(Path(root), str(task.get("id") or "filter"), "mcp-filter").emit(
            event, step=int(task.get("rounds") or 0), component="mcp-filter",
            error_code=extra.get("error_code"), **{k: v for k, v in extra.items() if k != "error_code"})
    except Exception:
        pass


# ---------------------------------------------------------------- selection


def selection_for(root, cfg: dict, task: dict, server: str) -> dict:
    """The task's selection for one server: ``{"tools": [names], "mode": ...}``.

    A task without a tools zone (no tool-scoped grant) serves nothing: the filter never
    widens access beyond what the packer selected."""
    from . import pack

    if server == SCRIPT_SERVER:
        from .scripts import granted_scripts

        return {"tools": sorted("script__" + str(g.get("script")) for g in granted_scripts(task))}
    selection = pack.select_tools(cfg, task, task.get("backend") or "", root)
    names = [str(t) for t in (selection.get("by_server") or {}).get(server) or []]
    return {"tools": names, "mode": selection.get("mode")}


def _tool_entries(root, cfg: dict, task: dict, server: str) -> list:
    """The exact ``tools/list`` payload: selected only, compact description, full schema."""
    from . import toolcat

    names = selection_for(root, cfg, task, server)["tools"]
    if server == SCRIPT_SERVER:
        from .script_shim import tool_list as script_tool_list

        wanted = set(names)
        return [t for t in script_tool_list(Path(root), task) if t["name"] in wanted]
    entries = (toolcat.read_cache(root, server) or {}).get("tools") or []
    by_name = {str(t.get("name")): t for t in entries}
    out = []
    for name in names:
        entry = by_name.get(name)
        if entry is None:
            continue
        item = {"name": name, "inputSchema": entry.get("input_schema") or {"type": "object"}}
        desc = str(entry.get("description") or "")
        if desc:
            item["description"] = desc
        else:
            item["description"] = str(entry.get("signature") or name)
        out.append(item)
    return out


# ---------------------------------------------------------------- real server bridge


class Bridge:
    """Lazily spawned real server for one filter instance; one client, cached across calls."""

    def __init__(self, root, cfg: dict, server: str):
        self.root, self.cfg, self.server = Path(root), cfg, server
        self.client = None

    def alive(self):
        from . import mcp_stdio

        if self.client is None:
            spec = mcp_server_spec(self.cfg, self.server)
            if spec is None:
                raise AKError(f"MCP server {self.server!r} is not in the project registry", "",
                              "agentkit tools refresh", code="AK-MCP-UNKNOWN")
            import os

            env = {key: os.environ[key] for key in spec.get("env") or [] if os.environ.get(key)}
            self.client = mcp_stdio.StdioClient([*spec["command"], *spec["args"]], env={**os.environ, **env},
                                               cwd=self.root)
            self.client.start()
        return self.client

    def call(self, name: str, arguments: dict) -> dict:
        return self.alive().call_tool(name, arguments)

    def close(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None


def mcp_server_spec(cfg: dict, server: str):
    from .config import mcp_server_spec as spec

    return spec(cfg, server)


def toolcat_read(root, server: str) -> bool:
    from . import toolcat

    entry = toolcat.read_cache(root, server)
    return bool(entry and entry.get("tools"))


# ---------------------------------------------------------------- request handling


def handle(root, cfg: dict, task: dict, server: str, message: dict, state: dict) -> dict | None:
    if not isinstance(message, dict):
        return _error(None, -32600, "Invalid Request")
    req_id = message.get("id")
    method = message.get("method")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    version = state.get("version") or "2025-06-18"
    if method == "initialize":
        requested = str(params.get("protocolVersion") or version)
        version = requested if requested in ("2025-06-18", "2025-11-25") else "2025-06-18"
        state["version"] = version
        return _result(req_id, {"protocolVersion": version, "capabilities": {"tools": {}},
                                "serverInfo": SERVER_INFO})
    if method in ("notifications/initialized", "notifications/cancelled", "notifications/progress"):
        return None
    if method == "ping":
        return _result(req_id, {})
    if method == "tools/list":
        try:
            tools = _tool_entries(root, cfg, task, server)
        except AKError as e:
            return _error(req_id, -32603, e.what, {"code": e.code, "why": e.why, "next": e.next})
        return _result(req_id, {"tools": tools})
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            return _error(req_id, -32602, "Invalid params: tool name is required")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _error(req_id, -32602, f"Invalid arguments for {name}: expected an object")
        served = set(selection_for(root, cfg, task, server)["tools"])
        if name not in served:
            _log(root, task, "tool_call", server=server, tool=name, status="refused",
                 error_code="AK-MCP-FILTER-DENIED")
            return _error(req_id, -32602,
                          f"tool {name!r} is not selected for this task on server {server!r}",
                          {"code": "AK-MCP-FILTER-DENIED",
                           "why": "mcp-filter serves only the task's selected tools",
                           "next": "agentkit tools export --task " + str(task.get("id") or "")})
        if server == SCRIPT_SERVER:
            from .script_shim import call as script_call

            try:
                payload = script_call(Path(root), task, name, arguments)
            except AKError as e:
                _log(root, task, "tool_call", server=server, tool=name, status="error",
                     error_code=e.code or "AK-SCRIPT-NOT-GRANTED")
                return _error(req_id, -32602, e.what, {"code": e.code, "why": e.why, "next": e.next})
            _log(root, task, "tool_call", server=server, tool=name, status="forwarded")
            return _result(req_id, payload)
        bridge = state.get("bridge")
        try:
            result = bridge.call(name, arguments)
        except AKError as e:
            _log(root, task, "tool_call", server=server, tool=name, status="error",
                 error_code=e.code or "AK-MCP-FILTER-CALL")
            return _error(req_id, -32603, e.what, {"code": e.code, "why": e.why, "next": e.next})
        _log(root, task, "tool_call", server=server, tool=name, status="forwarded")
        return _result(req_id, result)
    if method == "shutdown":
        state["stop"] = True
        return _result(req_id, {})
    if method == "exit":
        state["stop"] = True
        return None
    return _error(req_id, -32601, f"Method not found: {method}")


def serve(root, cfg: dict, task: dict, server: str) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    state = {"version": "2025-06-18", "stop": False, "bridge": Bridge(root, cfg, server)}
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                response = _error(None, -32700, "Parse error")
            else:
                response = handle(root, cfg, task, server, message, state)
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
                sys.stdout.flush()
            if state["stop"]:
                break
    finally:
        state["bridge"].close()
    return 0


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="agentkit-mcp-filter")
    p.add_argument("--root", default=None)
    p.add_argument("--task", required=True)
    p.add_argument("--server", required=True)
    a = p.parse_args(argv)
    from . import tasks
    from .config import load_config
    from .core import find_git_root

    cwd = Path.cwd().resolve()
    root = Path(a.root).resolve() if a.root else (find_git_root(cwd) or cwd)
    try:
        task = tasks.load(root, a.task)
        cfg = load_config(root)
        # Always resolve the selection once at start (stale catalog -> one handshake): a
        # selection that cannot be computed must fail loudly here, not on the first call.
        selected = selection_for(root, cfg, task, a.server)
        if a.server != SCRIPT_SERVER and not selected["tools"]:
            raise AKError(f"task {a.task} has no selected tools on server {a.server!r}",
                          "the packer selected none for this task",
                          "agentkit tools export --task " + a.task, code="AK-MCP-FILTER-DENIED")
        if a.server != SCRIPT_SERVER and not (toolcat_read(root, a.server)):
            raise AKError(f"no tool catalog for server {a.server!r}",
                          "the filter needs the complete schemas the catalog cached",
                          f"agentkit tools refresh --server {a.server}", code="AK-TOOLCAT-HANDSHAKE")
    except AKError as e:
        sys.stderr.write(dumps({"what": e.what, "code": e.code}) + "\n")
        return 2
    return serve(root, cfg, task, a.server)


if __name__ == "__main__":
    raise SystemExit(main())
