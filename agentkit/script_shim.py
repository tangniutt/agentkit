# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP2: a minimal, task-scoped MCP stdio shim for granted sedimented scripts.

`agentkit script-mcp --root ROOT --task ID` serves exactly one tool per script granted to
that task, named ``script__<name>``; tools/list never shows anything else and tools/call
refuses everything else. This is the seed of the WP1 mcp-filter: keep it minimal and let
the real check live in scripts.run_granted, so the builtin tool and this shim cannot drift.

It deliberately does NOT re-derive task policy from the caller's environment: the task
record plus the script registry are the only source of truth. A script that is ungranted,
no longer verified, or whose content changed since the grant is refused before execution.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .core import AKError, dumps

SCRIPT_SERVER = "agentkit_scripts"
PROTOCOL_VERSIONS = {"2025-06-18", "2025-11-25"}
SERVER_INFO = {"name": "agentkit-script-mcp", "version": __version__}


def _meta(version: str) -> dict:
    return {"io.modelcontextprotocol/protocolVersion": version}


def _result(req_id: Any, result: dict, version: str) -> dict:
    result = dict(result)
    result["_meta"] = _meta(version)
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str, data: Any = None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def tool_name(script: str) -> str:
    return "script__" + script


def script_of(tool: str) -> str:
    return tool[len("script__"):] if str(tool).startswith("script__") else ""


def tool_list(root: Path, task: dict) -> list:
    """tools/list: one entry per granted script with the script's own purpose as description."""
    from .scripts import granted_scripts, read_meta

    out = []
    for grant in granted_scripts(task):
        name = str(grant.get("script"))
        try:
            purpose = str(read_meta(root, name).get("purpose") or "")
        except AKError:
            purpose = ""
        desc = f"Run the verified stored script '{name}'"
        if purpose:
            desc += f": {purpose[:110]}"
        desc += ". Pass its JSON input as 'input'."
        out.append({"name": tool_name(name), "description": desc,
                    "inputSchema": {"type": "object", "properties": {"input": {"type": "object"}},
                                    "additionalProperties": False}})
    return out


def call(root: Path, task: dict, name: str, arguments: dict) -> dict:
    """tools/call: run only a granted script; any other name is refused, never executed."""
    from .scripts import run_granted

    script = script_of(name)
    if not script:
        raise AKError(f"tool {name!r} is not served by this task's script shim",
                      "only script__<name> tools for the task's granted scripts exist here",
                      "use the tools/list result", code="AK-SCRIPT-NOT-GRANTED")
    payload = (arguments or {}).get("input", {})
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise AKError("script input must be a JSON object", "pass {'input': {...}}",
                      "re-call with an object", code="AK-USAGE")
    data = run_granted(root, task, script, payload, cwd=root)
    return {"resultType": "complete", "isError": bool(data.get("exit")),
            "content": [{"type": "text", "text": dumps(_public(data))}],
            "structuredContent": _public(data)}


def _public(data: dict) -> dict:
    """The MCP result: the script's answer, never its inner working directory or env."""
    return {k: data[k] for k in ("name", "exit", "elapsed_s", "tokens", "output", "stderr") if k in data}


def handle(root: Path, task: dict, message: dict, state: dict) -> dict | None:
    if not isinstance(message, dict):
        return _error(None, -32600, "Invalid Request")
    req_id = message.get("id")
    method = message.get("method")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    if method == "initialize":
        version = str(params.get("protocolVersion") or "2025-11-25")
        if version not in PROTOCOL_VERSIONS:
            return _error(req_id, -32022, "Unsupported protocol version", {"supported": sorted(PROTOCOL_VERSIONS)})
        state["version"] = version
        return _result(req_id, {"protocolVersion": version, "capabilities": {"tools": {}},
                                "serverInfo": SERVER_INFO}, version)
    if method in ("notifications/initialized", "notifications/cancelled", "notifications/progress"):
        return None
    if method == "ping":
        return _result(req_id, {}, state["version"])
    if method == "tools/list":
        return _result(req_id, {"tools": tool_list(root, task)}, state["version"])
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            return _error(req_id, -32602, "Invalid params: tool name is required")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _error(req_id, -32602, f"Invalid arguments for {name}: expected an object")
        try:
            return _result(req_id, call(root, task, name, arguments), state["version"])
        except AKError as e:
            return _error(req_id, -32602, e.what, {"code": e.code, "why": e.why, "next": e.next})
    if method == "shutdown":
        state["stop"] = True
        return _result(req_id, {}, state["version"])
    if method == "exit":
        state["stop"] = True
        return None
    return _error(req_id, -32601, f"Method not found: {method}")


def serve(root: Path, task: dict) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    state = {"version": "2025-11-25", "stop": False}
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response = _error(None, -32700, "Parse error")
        else:
            response = handle(root, task, message, state)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        if state["stop"]:
            break
    return 0


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="agentkit-script-mcp")
    p.add_argument("--root", default=None)
    p.add_argument("--task", required=True)
    a = p.parse_args(argv)
    from . import tasks
    from .core import find_git_root

    cwd = Path.cwd().resolve()
    root = Path(a.root).resolve() if a.root else (find_git_root(cwd) or cwd)
    try:
        task = tasks.load(root, a.task)
        if not task.get("script_grants"):
            raise AKError(f"task {a.task} has no script grants", "nothing to serve for this task",
                          "agentkit task report " + a.task, code="AK-SCRIPT-NOT-GRANTED")
    except AKError as e:
        sys.stderr.write(e.what + "\n")
        return 2
    return serve(root, task)


if __name__ == "__main__":
    raise SystemExit(main())
