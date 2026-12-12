# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP1: the tool catalog (one handshake + tools/list per MCP server, cached on disk).

Every registered ``[mcp_servers.<name>]`` and every verified sedimented script becomes a
catalog entry with a *compact signature* — ``name(required:type, optional?)`` plus a
one-sentence description — while the full JSON schema stays in the cache entry for the
layer that must serve it (``agentkit mcp-filter``).

Cache: ``.agentkit/cache/tools/<server>.json``; the cache key is a hash of the server spec
(command, args and the env variable NAMES, never values). A missing cache, an unreadable
one, or a spec whose hash moved re-runs the handshake. A server that cannot handshake is
reported with ``AK-TOOLCAT-HANDSHAKE`` — never silently skipped: a task that asked for that
server must fail at create time, not at call time.

Scripts: only ``status == "verified"`` scripts appear, named ``script__<name>``, described
from their metadata ``purpose``. They cost no handshake; the registry is the source.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from .config import mcp_server_spec, mcp_servers
from .core import AKError, atomic_write
from .tokens import estimate

CACHE_DIR = ("cache", "tools")
SIGNATURE_DESC_LIMIT = 120
_JSON_TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])")


# ---------------------------------------------------------------- cache


def cache_dir(root) -> Path:
    base = Path(root) / ".agentkit"
    for part in CACHE_DIR:
        base = base / part
    return base


def cache_path(root, server: str) -> Path:
    return cache_dir(root) / f"{server}.json"


def spec_sha256(spec: dict) -> str:
    """Stable hash of a server spec: command + args + env NAMES. Values never enter it."""
    blob = json.dumps({"command": list(spec.get("command") or []), "args": list(spec.get("args") or []),
                       "env": sorted(str(x) for x in spec.get("env") or [])}, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def read_cache(root, server: str, spec: Optional[dict] = None) -> Optional[dict]:
    """The cached entry when it is readable and (given a spec) still matches its hash."""
    try:
        entry = json.loads(cache_path(root, server).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("tools"), list):
        return None
    if spec is not None and entry.get("spec_sha256") != spec_sha256(spec):
        return None
    return entry


def write_cache(root, server: str, entry: dict) -> Path:
    path = cache_path(root, server)
    atomic_write(path, json.dumps(entry, ensure_ascii=False, indent=1).encode("utf-8"))
    return path


# ---------------------------------------------------------------- signatures


def first_sentence(text, limit: int = SIGNATURE_DESC_LIMIT) -> str:
    """One sentence, whitespace collapsed, cut at <= limit chars on a word boundary."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return ""
    pieces = [p for p in _SENTENCE_END.split(clean) if p]
    sentence = pieces[0] if pieces else clean
    if len(sentence) > limit:
        sentence = sentence[:limit].rsplit(" ", 1)[0] + "…"
    return sentence


def _type_of(schema: dict) -> str:
    if not isinstance(schema, dict):
        return "any"
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k in _JSON_TYPES), "any")
    if isinstance(kind, str) and kind in _JSON_TYPES:
        return kind
    if isinstance(schema.get("properties"), dict):
        return "object"
    if isinstance(schema.get("items"), dict):
        return "array"
    return "any"


def signature(name: str, schema: Optional[dict]) -> str:
    """``name(required:type, optional?)`` — the compact form; the full schema is stored apart."""
    schema = schema if isinstance(schema, dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = [str(x) for x in (schema.get("required") or []) if str(x) in props]
    optional = sorted(k for k in props if k not in required)
    parts = [f"{k}:{_type_of(props[k])}" for k in required]
    parts += [f"{k}?" for k in optional]
    return f"{name}({', '.join(parts)})"


def tool_entry(server: str, raw: dict) -> dict:
    """Normalize one ``tools/list`` item into a catalog entry; keeps the complete schema."""
    name = str(raw.get("name") or "").strip()
    schema = raw.get("inputSchema") if isinstance(raw.get("inputSchema"), dict) else {"type": "object"}
    description = first_sentence(raw.get("description"))
    record = {"name": name, "description": description, "input_schema": schema,
              "signature": signature(name, schema)}
    if raw.get("annotations"):
        record["annotations"] = raw["annotations"]
    record["schema_tokens"] = estimate(json.dumps(schema, ensure_ascii=False, separators=(",", ":")))
    record["signature_tokens"] = estimate(record["signature"] + " " + description)
    return record


def _sorted_tools(entries: list) -> list:
    return sorted((e for e in entries if e.get("name")), key=lambda e: str(e["name"]))


# ---------------------------------------------------------------- the catalog


def fetch_server(root, cfg: dict, server: str) -> dict:
    """One handshake + tools/list for a registry server; writes the cache entry."""
    from . import mcp_stdio

    spec = mcp_server_spec(cfg, server)
    if spec is None:
        raise AKError(f"MCP server {server!r} is not in the project registry",
                      "register it under [mcp_servers.<name>] in .agentkit/config.toml first",
                      "agentkit tools refresh", code="AK-MCP-UNKNOWN")
    argv = [*spec["command"], *spec["args"]]
    env = {key: os.environ[key] for key in spec.get("env") or [] if os.environ.get(key)}
    child_env = {**os.environ, **env}
    with mcp_stdio.StdioClient(argv, env=child_env, cwd=Path(root)) as client:
        tools = client.list_tools()
        protocol = client.protocol_version
    entry = {"server": server, "spec_sha256": spec_sha256(spec), "fetched_at": round(time.time(), 3),
             "protocol": protocol, "tools": _sorted_tools([tool_entry(server, t) for t in tools])}
    write_cache(root, server, entry)
    return entry


def server_entry(root, cfg: dict, server: str, refresh_stale: bool = True) -> dict:
    """Cached entry when fresh; otherwise one handshake. Raises AK-TOOLCAT-HANDSHAKE on failure."""
    spec = mcp_server_spec(cfg, server)
    if spec is None:
        raise AKError(f"MCP server {server!r} is not in the project registry",
                      "register it under [mcp_servers.<name>] in .agentkit/config.toml first",
                      "agentkit tools refresh", code="AK-MCP-UNKNOWN")
    entry = read_cache(root, server, spec)
    if entry is not None:
        return entry
    if not refresh_stale:
        raise AKError(f"no cached tool catalog for MCP server {server!r}",
                      "the cache is missing or stale (server spec changed)",
                      f"agentkit tools refresh --server {server}", code="AK-TOOLCAT-HANDSHAKE")
    return fetch_server(root, cfg, server)


def tool_names(root, cfg: dict, server: str) -> list:
    return [str(t["name"]) for t in server_entry(root, cfg, server).get("tools") or []]


def script_entries(root) -> list:
    """Every verified stored script as a catalog entry named ``script__<name>``."""
    from .scripts import list_scripts

    out = []
    for meta in list_scripts(root):
        if meta.get("status") != "verified" or not meta.get("name"):
            continue
        name = "script__" + str(meta["name"])
        purpose = first_sentence(meta.get("purpose"))
        record = {"name": name, "description": purpose, "script": str(meta["name"]),
                  "signature": f"{name}(input?)",
                  "schema_tokens": estimate('{"type":"object","properties":{"input":{"type":"object"}}}'),
                  "signature_tokens": estimate(f"{name}(input?) {purpose}")}
        out.append(record)
    return sorted(out, key=lambda e: e["name"])


def refresh(root, cfg: dict, server: Optional[str] = None) -> dict:
    """``agentkit tools refresh [--server NAME]``: rebuild the cache for one / every server."""
    registry = mcp_servers(cfg)
    if server is not None:
        if server not in registry:
            raise AKError(f"MCP server {server!r} is not in the project registry",
                          "register it under [mcp_servers.<name>] in .agentkit/config.toml first",
                          "agentkit tools refresh", code="AK-MCP-UNKNOWN")
        names = [server]
    else:
        names = sorted(registry)
    rows, failures, total = [], [], 0
    for name in names:
        try:
            entry = fetch_server(root, cfg, name)
        except AKError as e:
            failures.append(name)
            rows.append({"server": name, "ok": False, "code": e.code or "AK-TOOLCAT-HANDSHAKE",
                         "why": e.what[:200]})
            continue
        tokens = sum(int(t.get("schema_tokens") or 0) for t in entry["tools"])
        total += tokens
        rows.append({"server": name, "ok": True, "tools": len(entry["tools"]), "schema_tokens": tokens,
                     "cache": str(cache_path(root, name).relative_to(Path(root)))})
    data = {"servers": rows, "refreshed": len(rows) - len(failures), "failed": failures,
            "schema_tokens": total, "scripts": len(script_entries(root))}
    if failures:
        raise AKError(f"MCP server {failures[0]!r} did not hand shake",
                      "; ".join(f"{r['server']}: {r['why']}" for r in rows if not r["ok"])[:400],
                      "run the server by hand to see its error; then agentkit tools refresh --server NAME",
                      data=data, code="AK-TOOLCAT-HANDSHAKE")
    return data


# ---------------------------------------------------------------- command surface


def cmd_tools(ctx, a) -> "Result":
    """``agentkit tools``: refresh | list | export."""
    from .core import Result
    from .tasks import load as task_load

    action = getattr(a, "tools_cmd", None) or "list"
    cfg = ctx.config
    if action == "refresh":
        data = refresh(ctx.root, cfg, getattr(a, "server", None))
        data["next"] = "agentkit task create ... --mcp-auto"
        return Result(data)
    if action == "list":
        server = getattr(a, "server", None)
        if server:
            entry = server_entry(ctx.root, cfg, server)
            tools = [{"name": t["name"], "signature": t["signature"], "tokens": t.get("schema_tokens"),
                      **({"description": t["description"]} if t.get("description") else {})}
                     for t in entry.get("tools") or []]
            return Result({"server": server, "tools": tools, "schema_tokens":
                           sum(int(t.get("schema_tokens") or 0) for t in entry.get("tools") or [])})
        rows = []
        for name in sorted(mcp_servers(cfg)):
            entry = read_cache(ctx.root, name, mcp_server_spec(cfg, name))
            rows.append({"server": name, **({"tools": len(entry.get("tools") or [])} if entry else
                                            {"tools": None, "stale": True})})
        return Result({"servers": rows, "scripts": len(script_entries(ctx.root)),
                       "next": "agentkit tools refresh (build the cache) | agentkit tools list --server NAME"})
    if action == "export":
        tid = getattr(a, "task", None)
        if not tid:
            raise AKError("tools export needs --task ID", "export a task's tool selection as an MCP config",
                          "agentkit tools export --task ID --out tools.json", code="AK-USAGE")
        try:
            task = task_load(ctx.root, tid)
        except AKError as e:
            raise AKError(e.what, e.why, "agentkit task status", code="AK-TASK-UNKNOWN") from None
        return export_task(ctx, task, getattr(a, "out", None))
    raise AKError(f"unknown tools action {action!r}", "", "agentkit tools --help", code="AK-USAGE")


def export_task(ctx, task: dict, out: Optional[str] = None) -> "Result":
    """Write a standalone MCP config the manager can mount on a direct claude-gw session.

    The selection is recomputed from the same inputs ``agentkit mcp-filter`` uses (task,
    config, catalog, the task's backend), so mounting the export serves exactly what a
    dispatch of the same task would: same inputs, same deterministic selection."""
    from . import pack
    from .backends import mcp_filter_config

    selection = pack.select_tools(ctx.config, task, task.get("backend") or "", root=ctx.root)
    servers = mcp_filter_config(ctx.config, task, ctx.root, only=selection.get("by_server") or {})
    if not servers:
        raise AKError(f"task {task.get('id')} has no tool-scoped MCP grant to export",
                      "export needs a task created with --mcp-auto or --mcp server:tool",
                      f"agentkit task status {task.get('id')}", code="AK-MCP-FILTER-DENIED")
    target = ctx.resolve(out) if out else ctx.state_path("tasks", str(task["id"]), "tools-mcp.json")
    payload = {"mcpServers": servers}
    atomic_write(Path(target), json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))
    from .core import Result

    return Result({"task": task.get("id"), "config": ctx.rel(Path(target)),
                   "servers": sorted(servers), "selected": selection.get("selected") or [],
                   "selected_tokens": selection.get("selected_tokens", 0),
                   "saved_tokens": selection.get("saved_tokens", 0),
                   "mount": f"claude --strict-mcp-config --mcp-config {ctx.rel(Path(target))}"})
