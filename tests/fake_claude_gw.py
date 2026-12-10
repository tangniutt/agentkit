"""A fake ``claude`` CLI for the offline tools-zone check.

It does what the real CLI does with ``--mcp-config``: launch each configured MCP server over
stdio, ask for ``tools/list``, and build an Anthropic-style request body whose ``tools`` array
names every tool the model would see. The body is written to ``$FAKE_CLAUDE_BODY`` and POSTed
to ``$FAKE_CLAUDE_GATEWAY`` (the stub gateway), so a test can read exactly what went out.

Prints claude stream-json events on stdout and edits calc.py like the existing fake.
"""

import json
import os
import subprocess
import sys
from pathlib import Path


def _ask(entry: dict, method: str, params: dict, req_id: int) -> dict:
    env = dict(os.environ)
    for key, value in (entry.get("env") or {}).items():
        env[key] = str(value).replace("${", "").replace("}", "") if str(value).startswith("${") else str(value)
    proc = subprocess.Popen([entry["command"], *(entry.get("args") or [])], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True)
    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": "fake-claude"}}}) + "\n")
        proc.stdin.flush()
        proc.stdout.readline()
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method,
                                     "params": params}) + "\n")
        proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if not line:
                return {}
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == req_id:
                return msg.get("result") or {}
    finally:
        try:
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> int:
    args = sys.argv[1:]
    prompt = args[args.index("-p") + 1] if "-p" in args else ""
    config = {}
    if "--mcp-config" in args:
        config = json.loads(args[args.index("--mcp-config") + 1])
    tools = []
    for server, entry in (config.get("mcpServers") or {}).items():
        result = _ask(entry, "tools/list", {}, 2)
        for tool in result.get("tools") or []:
            tools.append({"name": f"mcp__{server}__{tool['name']}", "description": tool.get("description", ""),
                          "input_schema": tool.get("inputSchema")})
    body = {"model": "fake-model", "max_tokens": 1024,
            "messages": [{"role": "user", "content": prompt}], "tools": tools}
    out = os.environ.get("FAKE_CLAUDE_BODY")
    if out:
        Path(out).write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    gateway = os.environ.get("FAKE_CLAUDE_GATEWAY")
    if gateway:
        try:
            import urllib.request

            req = urllib.request.Request(gateway.rstrip("/") + "/v1/messages",
                                         data=json.dumps(body).encode("utf-8"),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass  # the gateway stub only answers /api/status; the recorded body is what matters
    Path("calc.py").write_text(Path("calc.py").read_text().replace("a - b", "a + b"))
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "ses_gw", "cwd": os.getcwd(),
                      "model": "fake-model", "permissionMode": "default",
                      "tools": [t["name"] for t in tools], "mcp_servers": list(config.get("mcpServers") or {})}))
    print(json.dumps({"type": "assistant", "session_id": "ses_gw",
                      "message": {"id": "msg_1", "role": "assistant", "content": [
                          {"type": "text", "text": "fixed"},
                          {"type": "tool_use", "id": "toolu_1", "name": "Edit",
                           "input": {"file_path": "calc.py", "old_string": "a - b", "new_string": "a + b"}}]}}))
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "ses_gw",
                      "result": "fixed", "usage": {"input_tokens": 10, "output_tokens": 5}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
