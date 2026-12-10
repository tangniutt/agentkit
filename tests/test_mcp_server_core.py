# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP3: manager-side MCP profiles (config `[mcp_server] profile = "full" | "core"`).

Full mode is the pre-0.3.0 server, byte for byte. Core mode keeps a resident set, lists the rest as
a one-line directory, and reaches every tool through agentkit_tool_search + agentkit_call with the
same validation/permission path and the same errors as a direct call.
"""
import hashlib
import json
import subprocess
import sys

import pytest

from agentkit.mcp_server import (
    CORE_ONLY,
    CORE_RESIDENT,
    TOOLS,
    _signature,
    _state,
    handle,
    tool_search,
)
from agentkit.tokens import estimate

# sha256 of json.dumps(TOOLS, ensure_ascii=False, separators=(",", ":")) on the pre-change tree
# (0.2.15, branch feat/c26-tools-zone @ f379f60). Any drift in the 39 tools fails the test.
# Verified by the manager via stdio tools/list on the pristine tree (git stash), 2026-12-10:
# the worker's first pinned value matched the merged tree's key order, not the pristine
# tree's, so the pin is the pristine hash. Key order matters: _tool emits outputSchema
# before annotations, exactly as pre-0.3.0 did.
FULL_TOOLS_SHA256 = "9e0a467b8fabaf6ff136b9e5d9a866101fe5936f26cb912e1dcf90359a78463a"
CORE_BUDGET = 2500


def _config(repo, text: str) -> None:
    path = repo / ".agentkit" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _meta(version="2025-11-25"):
    return {"_meta": {"io.modelcontextprotocol/protocolVersion": version,
                      "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                      "io.modelcontextprotocol/clientCapabilities": {}}}


def _list(repo, state=None):
    out = handle(repo, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, state or _state())
    assert out is not None and "result" in out, out
    return out["result"]["tools"]


def _call(repo, name, arguments=None, state=None):
    return handle(repo, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {**_meta(), "name": name, "arguments": arguments or {}}},
                  state or _state())


def _indirect(repo, name, arguments=None, state=None):
    return _call(repo, "agentkit_call", {"name": name, "arguments": arguments or {}}, state)


def _tools_tokens(repo):
    """Exactly what tools/list would send: the JSON array of tool entries."""
    tools = _list(repo)
    return estimate(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))


def _same_envelope(left: dict, right: dict) -> bool:
    """Same result envelope; `error.run` is a fresh per-call run id, so it is not comparable."""
    left, right = json.loads(json.dumps(left)), json.loads(json.dumps(right))
    for env in (left, right):
        if isinstance(env.get("error"), dict):
            env["error"].pop("run", None)
    return left == right


# ---------------------------------------------------------------- profile config


def test_profile_defaults_to_full_and_serves_the_pre_change_tools(repo):
    tools = _list(repo)  # no .agentkit/config.toml at all
    blob = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    assert hashlib.sha256(blob.encode("utf-8")).hexdigest() == FULL_TOOLS_SHA256
    assert len(tools) == 39
    assert not set(CORE_ONLY) & {tool["name"] for tool in tools}


def test_explicit_full_profile_matches_the_default(repo):
    _config(repo, '[mcp_server]\nprofile = "full"\n')
    tools = _list(repo)
    assert [tool["name"] for tool in tools] == [tool["name"] for tool in TOOLS]
    assert tools == TOOLS


def test_core_profile_selects_the_resident_set_and_directory(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    tools = _list(repo)
    names = [tool["name"] for tool in tools]
    assert sorted(names) == sorted({t["name"] for t in TOOLS} | set(CORE_ONLY))
    resident = [n for n in names if n in CORE_RESIDENT]
    assert set(CORE_RESIDENT) <= set(names)
    # resident entries keep the full input schema and annotations
    full = {tool["name"]: tool for tool in TOOLS}
    for name in CORE_RESIDENT:
        entry = next(tool for tool in tools if tool["name"] == name)
        assert entry["inputSchema"] == full[name]["inputSchema"]
        assert entry["description"] == full[name]["description"]
        assert "outputSchema" not in entry
    # directory entries are one line: name + short description + a legal empty schema
    for name in names:
        if name in CORE_RESIDENT or name in CORE_ONLY:
            continue
        entry = next(tool for tool in tools if tool["name"] == name)
        assert entry["inputSchema"] == {"type": "object"}
        assert len(entry["description"]) <= 64
    # the two entry points are present and schema'd
    for name in CORE_ONLY:
        assert any(tool["name"] == name and tool["inputSchema"]["type"] == "object" for tool in tools)


@pytest.mark.parametrize("value", ["bogus", "", "FULL", 1, ["core"]])
def test_invalid_profile_is_refused_with_ak_config(repo, value):
    _config(repo, f"[mcp_server]\nprofile = {json.dumps(value)}\n")
    out = handle(repo, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, _state())
    assert out["error"]["code"] == -32602
    assert out["error"]["data"]["code"] == "AK-CONFIG"
    assert "[mcp_server] profile" in out["error"]["message"]
    called = _call(repo, "agentkit_doctor")
    assert called["error"]["data"]["code"] == "AK-CONFIG"


def test_unreadable_config_keeps_full_mode_fail_closed(repo):
    # 0.2.15 behavior: an unreadable config does not change tools/list; mutating calls still fail
    # closed through the CLI (see tests/test_config_failclosed.py).
    _config(repo, "[mcp_server\nprofile = core\n")  # malformed TOML
    tools = _list(repo)
    assert len(tools) == 39
    called = _call(repo, "agentkit_run", {"command": "touch mcp-ran"})
    assert called["result"]["structuredContent"]["error"]["code"] == "AK-CONFIG"
    assert not (repo / "mcp-ran").exists()


def test_invalid_profile_fails_the_cli_before_serving(ak, repo):
    from conftest import git

    git(repo, "init", "-q")
    _config(repo, '[mcp_server]\nprofile = "bogus"\n')
    res = ak("task", "create", "x", "--check", "true")  # non-read-only: config gates dispatch
    assert res["ok"] is False and res["error"]["code"] == "AK-CONFIG"
    assert "[mcp_server] profile" in res["error"]["why"]


# ---------------------------------------------------------------- core token budget


def test_core_tools_list_fits_the_schema_budget(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    measured = _tools_tokens(repo)
    assert measured <= CORE_BUDGET, f"core tools/list is {measured} tokens"


def test_full_tools_list_is_far_above_the_core_budget(repo):
    # Sanity check for the budget test: the measured 0.2.15 schema was ~8.0k tokens.
    assert _tools_tokens(repo) > 7000


# ---------------------------------------------------------------- search + call


def test_search_finds_non_resident_tools_without_schemas(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    out = _call(repo, "agentkit_tool_search", {"query": "task diff"})
    env = out["result"]["structuredContent"]
    assert env["ok"] is True
    names = [hit["name"] for hit in env["data"]["matches"]]
    assert names and names[0] == "agentkit_task_diff"
    assert "agentkit_task_diff" not in CORE_RESIDENT
    for hit in env["data"]["matches"]:
        assert set(hit) == {"name", "description", "signature", "resident", "score"}
        assert "inputSchema" not in hit and "properties" not in hit
    # k bounds up front, no raw schemas in the envelope
    limited = _call(repo, "agentkit_tool_search", {"query": "goal", "k": 2})
    assert len(limited["result"]["structuredContent"]["data"]["matches"]) <= 2
    too_big = _call(repo, "agentkit_tool_search", {"query": "goal", "k": 99})
    assert too_big["error"]["code"] == -32602
    empty = _call(repo, "agentkit_tool_search", {})
    assert empty["error"]["code"] == -32602  # missing required query


def test_search_is_deterministic_and_covers_every_tool(repo):
    for tool in TOOLS:
        hits = tool_search(tool["name"].replace("agentkit_", "").replace("_", " "), k=50)
        assert tool["name"] in {hit["name"] for hit in hits["matches"]}, tool["name"]
    first = tool_search("credential", k=5)
    assert first == tool_search("credential", k=5)


def test_signature_lists_required_and_optional_arguments(repo):
    by_name = {tool["name"]: tool for tool in TOOLS}
    assert _signature(by_name["agentkit_logs"]) == "agentkit_logs(id:str, errors?, tail?, raw?)"
    assert "pattern:str" in _signature(by_name["agentkit_search"])
    assert _signature(by_name["agentkit_doctor"]) == "agentkit_doctor()"
    # no schema anywhere in the compact signature
    assert "type" not in _signature(by_name["agentkit_task_create"])


def test_call_reaches_a_resident_tool(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    direct = _call(repo, "agentkit_read", {"spec": "a.txt"})
    indirect = _indirect(repo, "agentkit_read", {"spec": "a.txt"})
    assert indirect["result"]["structuredContent"] == direct["result"]["structuredContent"]


def test_call_reaches_non_resident_tools_with_optional_and_required_args(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    cases = [
        ("agentkit_search", {"pattern": "def add", "path": ".", "fixed": True}),   # optional args
        ("agentkit_logs", {"id": "r000000000000"}),                              # required arg + failure
        ("agentkit_task_diff", {"id": "t123abc"}),
        ("agentkit_goal_status", {"id": "g123abc"}),
        ("agentkit_code_index", {}),
    ]
    for name, arguments in cases:
        direct = _call(repo, name, dict(arguments))
        indirect = _indirect(repo, name, dict(arguments))
        assert "result" in indirect, (name, indirect)
        assert _same_envelope(indirect["result"]["structuredContent"],
                              direct["result"]["structuredContent"]), name
        assert indirect["result"]["isError"] == direct["result"]["isError"]


def test_call_uses_the_direct_validation_path(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    # missing required field: same JSON-RPC error as a direct call
    direct = _call(repo, "agentkit_logs", {})
    indirect = _indirect(repo, "agentkit_logs", {})
    assert indirect["error"] == direct["error"] == {
        "code": -32602, "message": "Invalid arguments for agentkit_logs",
        "data": {"tool": "agentkit_logs", "issues": ["arguments: missing required field 'id'"]}}
    # wrong type / unknown field: same issue text
    assert _indirect(repo, "agentkit_search", {"pattern": "x", "offset": "3"})["error"] == \
        _call(repo, "agentkit_search", {"pattern": "x", "offset": "3"})["error"]
    assert _indirect(repo, "agentkit_glob", {"pattern": "*", "bogus": 1})["error"] == \
        _call(repo, "agentkit_glob", {"pattern": "*", "bogus": 1})["error"]
    # alias normalization (path -> spec) also goes through the shared path
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    assert _indirect(repo, "agentkit_read", {"path": "b.txt"})["result"]["structuredContent"] == \
        _call(repo, "agentkit_read", {"path": "b.txt"})["result"]["structuredContent"]


def test_call_unknown_tool_is_the_direct_error(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    direct = _call(repo, "no_such_tool")
    indirect = _indirect(repo, "no_such_tool")
    assert indirect["error"] == direct["error"] == {"code": -32602, "message": "Unknown tool: no_such_tool"}


def test_call_refusal_is_identical_to_a_direct_call(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    arguments = {"command": "git push origin main"}
    direct = _call(repo, "agentkit_run", dict(arguments))
    indirect = _indirect(repo, "agentkit_run", dict(arguments))
    env = direct["result"]["structuredContent"]
    assert env["ok"] is False and env["error"]["code"] == "AK-RUN-DENIED"
    assert _same_envelope(indirect["result"]["structuredContent"], env)


def test_call_requires_known_arguments_object(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    missing = _call(repo, "agentkit_call", {})
    assert missing["error"]["code"] == -32602 and "name" in str(missing["error"])
    bad = _call(repo, "agentkit_call", {"name": "agentkit_doctor", "arguments": "nope"})
    assert bad["error"]["code"] == -32602


def test_call_does_not_allow_nesting_the_entry_points(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    for inner in ("agentkit_call", "agentkit_tool_search"):
        out = _call(repo, "agentkit_call", {"name": inner, "arguments": {"query": "x"}})
        assert out["error"] == {"code": -32602, "message": f"Unknown tool: {inner}"}


def test_search_and_call_are_not_available_in_full_mode(repo):
    _config(repo, '[mcp_server]\nprofile = "full"\n')
    assert _call(repo, "agentkit_tool_search", {"query": "read"})["error"] == {
        "code": -32602, "message": "Unknown tool: agentkit_tool_search"}
    assert _call(repo, "agentkit_call", {"name": "agentkit_doctor"})["error"] == {
        "code": -32602, "message": "Unknown tool: agentkit_call"}


# ---------------------------------------------------------------- full-mode invariance


def test_full_mode_tools_list_is_byte_identical_to_the_pre_change_tree(repo):
    tools = _list(repo)
    assert len(tools) == 39
    for tool in tools:
        assert tool["outputSchema"]["required"] == ["ok", "data", "error", "truncated", "next"]
    blob = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    assert hashlib.sha256(blob.encode("utf-8")).hexdigest() == FULL_TOOLS_SHA256


def test_full_mode_dispatch_is_unchanged(repo):
    (repo / "c.txt").write_text("c\n", encoding="utf-8")
    assert _call(repo, "agentkit_read", {"spec": "c.txt"})["result"]["structuredContent"]["data"]["content"]
    assert _call(repo, "agentkit_doctor", {})["result"]["structuredContent"]["ok"] is True
    assert _call(repo, "missing", {})["error"]["code"] == -32602
    assert _call(repo, "agentkit_logs", {})["error"]["code"] == -32602


# ---------------------------------------------------------------- stdio transport


def test_core_profile_over_stdio(repo):
    _config(repo, '[mcp_server]\nprofile = "core"\n')
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": _meta()},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {**_meta(), "name": "agentkit_tool_search", "arguments": {"query": "credential"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": _meta()},
    ]
    payload = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages)
    p = subprocess.run([sys.executable, "-m", "agentkit", "--root", str(repo), "mcp"],
                       input=payload, capture_output=True, text=True, encoding="utf-8", timeout=30,
                       env={**__import__("os").environ,
                            "PYTHONPATH": str(__import__("pathlib").Path(__file__).resolve().parent.parent)})
    assert p.returncode == 0, p.stderr
    out = {item["id"]: item for item in map(json.loads, filter(str.strip, p.stdout.splitlines()))}
    tools = out[2]["result"]["tools"]
    assert len(tools) == 41
    assert estimate(json.dumps(tools, ensure_ascii=False, separators=(",", ":"))) <= CORE_BUDGET
    hits = out[3]["result"]["structuredContent"]["data"]["matches"]
    assert {hit["name"] for hit in hits} >= {"agentkit_credential_show", "agentkit_credential_revoke"}
