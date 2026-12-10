"""A scriptable stdio MCP server for offline tests (no network, no dependencies).

Usage: python fake_mcp_server.py [--tools N] [--prefix P] [--record PATH] [--fail-handshake]

Serves one JSON-RPC request per stdin line and answers `initialize`, `tools/list` and
`tools/call` with newline-delimited JSON on stdout, as the MCP stdio transport specifies.
``--record PATH`` appends one JSON line per *request* (method + tool name only) so a test can
prove whether the catalog actually spawned the server.

The tool set is deterministic: ``<prefix>_tool_00`` .. ``<prefix>_tool_{N-1}`` with a
one-sentence description and a small JSON schema. ``<prefix>_tool_00`` is named
``read_file``-like only when the test asks for it; by default the names carry no native-CLI
keyword so a test can opt into that behaviour.
"""

import argparse
import json
import sys


def build_tools(count: int, prefix: str) -> list:
    tools = []
    for i in range(count):
        name = f"{prefix}_tool_{i:02d}"
        if i == 0:
            name = f"{prefix}_health"
            desc = "Probe an endpoint and report whether it is healthy. Takes a URL."
        elif i == 1:
            name = f"{prefix}_read_file"
            desc = "Read a file from disk and return its contents."
        elif i == 2:
            name = f"{prefix}_deploy"
            desc = "Deploy the current build to the named environment. Returns a release id."
        else:
            desc = f"Utility number {i} for the {prefix} service. It does one small thing."
        tools.append({"name": name,
                      "description": desc,
                      "inputSchema": {"type": "object",
                                      "properties": {"arg": {"type": "string"},
                                                     "count": {"type": "integer"}},
                                      "required": ["arg"]}})
    return tools


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tools", type=int, default=30)
    ap.add_argument("--prefix", default="fake")
    ap.add_argument("--record", default="")
    ap.add_argument("--fail-handshake", action="store_true")
    ap.add_argument("--no-tools", action="store_true")
    a = ap.parse_args(argv)
    tools = [] if a.no_tools else build_tools(a.tools, a.prefix)
    record = open(a.record, "a", encoding="utf-8") if a.record else None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if record is not None:
            record.write(json.dumps({"method": msg.get("method"), "name": (msg.get("params") or {}).get("name")}) + "\n")
            record.flush()
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            if a.fail_handshake:
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid,
                                             "error": {"code": -32000, "message": "cannot start"}}) + "\n")
                sys.stdout.flush()
                continue
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            result = {"tools": tools}
        elif method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if name not in {t["name"] for t in tools}:
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid,
                                             "error": {"code": -32602, "message": f"unknown tool {name}"}}) + "\n")
                sys.stdout.flush()
                continue
            result = {"content": [{"type": "text", "text": json.dumps({"tool": name, "echo": args})}],
                      "structuredContent": {"tool": name, "echo": args}, "isError": False}
        elif method == "ping":
            result = {}
        else:
            continue
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\n")
        sys.stdout.flush()
    if record is not None:
        record.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
