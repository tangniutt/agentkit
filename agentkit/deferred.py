# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP1 item 5: deferred tool loading for the BUILTIN worker.

The tools zone already decides which MCP tools a task may use (``pack.select_tools``) and the
external backends consume that selection through ``mcp-filter``. The builtin worker had no such
path: its model surface was the fixed core set, and the selection only appeared as prose in the
brief. This module closes that gap the way the contract asks (MiniMax Tool Search style):

- the worker's own CORE tools are loaded up front (they are in ``worker.TOOLS_SPEC``);
- every tool the scheduler selected is advertised in the system prompt as ``server:tool`` plus
  its one-line description only -- no JSON schema;
- ``tool_search(query)`` ranks the tools the task is GRANTED by BM25 and loads the full schema
  of its hits into the model tool list for the next round;
- a tool the task was not granted cannot be loaded: the check is the packer's own
  ``pack.in_scope`` (the same rule ``mcp-filter`` enforces), so the task record stays the only
  source of truth. Every load and every refusal is one ``tool_load`` task event;
- the advertisement and the initial surface are deterministic for the same pack (sorted, no
  wall-clock, no randomness), so a stable prefix stays byte-identical.

Loading is prefix-stable: the tool list only grows within a run (never reorders or shrinks), so
the cached prefix keeps its hit until the worker itself compacts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from . import pack
from .core import dumps
from .tokens import estimate

EVENT = "tool_load"
DENIED = "AK-TOOL-DEFERRED"
SECTION_TITLE = "DEFERRED MCP TOOLS (load one with tool_search, then call it):"
_SCRIPT_SERVER = "agentkit_scripts"


def openai_schema(entry: dict, name: Optional[str] = None) -> dict:
    """One catalog entry as an OpenAI ``function`` tool (the complete input schema)."""
    schema = entry.get("input_schema") if isinstance(entry.get("input_schema"), dict) else {"type": "object"}
    tool = str(name or entry.get("name") or "")
    description = str(entry.get("description") or entry.get("signature") or tool)
    return {"type": "function", "function": {"name": tool, "description": description, "parameters": schema}}


def schema_tokens(entry: dict, name: Optional[str] = None) -> int:
    """What loading this tool actually costs on the surface (the rendered OpenAI schema)."""
    return estimate(dumps(openai_schema(entry, name)))


def _corpus(entry: dict) -> str:
    """Search text: the identifier split on '_', the signature and the one-line description."""
    name = str(entry.get("name") or "")
    return " ".join((name.replace("_", " "), str(entry.get("signature") or ""),
                     str(entry.get("description") or "")))


class Tools:
    """The task's deferred tool surface. One per builtin worker; no I/O until a tool is called."""

    def __init__(self, worker, cfg: dict):
        self.worker = worker
        self.cfg = cfg or {}
        self.root = Path(getattr(worker, "main_root", None) or Path.cwd())
        self.task = getattr(worker, "task", {}) or {}
        self.settings = pack.settings(self.cfg)
        self.budget = int(self.settings["budget"].get("tools", 0) or 0)
        self.events = None
        self.on_event = None
        # the worker's own (core) names AS OF construction: the surface name of a deferred tool
        # must not flip after the worker registers the advertised names as callable.
        self.core = frozenset(getattr(worker, "tool_names", set()) or set())
        self.loaded: dict = {}          # surface name -> (server, tool)
        self.loaded_tokens = 0
        self._clients: dict = {}
        self.catalog: dict = {}         # (server, tool) -> catalog entry, every granted server's tools
        self._scopes: dict = {}         # server -> sorted in-scope tool names
        self.advertised: list = []      # [(server, tool)] the scheduler selected, sorted
        self._by_surface: dict = {}     # surface name -> (server, tool)
        self.enabled = False
        self.why = "deferred loading is off ([pack] tools_deferred)"
        if self.settings.get("tools_deferred") and pack.tools_zone_active(self.task):
            try:
                self._prepare()
            except Exception as e:  # noqa: BLE001 -- a broken catalog must not block the worker
                self.enabled = False
                self.why = f"tool catalog unavailable: {str(e)[:160]}"
                self.catalog, self.advertised, self._by_surface, self._scopes = {}, [], {}, {}

    # ------------------------------------------------------------ setup
    def _prepare(self) -> None:
        from . import toolcat

        selection = pack.select_tools(self.cfg, self.task, str(self.task.get("backend") or "builtin"), self.root)
        scope = pack.tool_scope(self.task)
        # The catalog holds every tool each granted server lists; the GRANT (pack.in_scope, read at
        # load and search time) is the one structural gate -- the same rule mcp-filter enforces.
        for server in sorted(scope):
            if server == _SCRIPT_SERVER:
                # C-26 WP2 already loads granted scripts as first-class worker tools (they cost no
                # schema round trip); deferring them too would advertise one tool twice.
                continue
            entries = (toolcat.read_cache(self.root, server) or {}).get("tools") or []
            names = []
            for entry in entries:
                name = str(entry.get("name") or "")
                if not name:
                    continue
                self.catalog[(server, name)] = entry
                if pack.in_scope(self.task, server, name):
                    names.append(name)
            self._scopes[server] = sorted(names)
        picked = selection.get("by_server") or {}
        self.advertised = sorted((str(server), str(tool)) for server, tools in picked.items()
                                 for tool in tools if (str(server), str(tool)) in self.catalog
                                 and pack.in_scope(self.task, str(server), str(tool)))
        if not self.advertised and not any(self._scopes.values()):
            self.enabled = False
            self.why = "the task has no in-scope tools"
            return
        for server, names in self._scopes.items():
            for tool in names:
                self._by_surface[self.surface_name(server, tool)] = (server, tool)
        self.enabled = True
        self.why = ""

    def surface_name(self, server: str, tool: str) -> str:
        """The model-facing name: the tool's own name unless a CORE tool already owns it."""
        if tool in self.core and server:
            return f"{server}__{tool}"
        return tool

    def attach(self, events) -> "Tools":
        """Bind the task event sink (idempotent; ``None`` keeps whatever is bound)."""
        if events is not None:
            self.events = events
            self.on_event = lambda event, **kw: events.emit(
                event, step=int(getattr(self.worker, "rounds", 0) or 0), component="tool", **kw)
        return self

    def _emit(self, event: str, **kw) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event, **kw)
        except Exception:  # noqa: BLE001 -- recording must never break the loop
            pass

    def record(self, status: str, server: str, tool: str, **kw) -> None:
        self._emit(EVENT, server=server, tool=tool, status=status,
                   error_code=None if status == "loaded" else DENIED, **kw)

    # ------------------------------------------------------------ advertisement
    def section(self) -> str:
        """The one-line directory for the system prompt, capped by the tools zone budget."""
        if not self.enabled or not self.advertised:
            return ""
        lines, used, cut = [], estimate(SECTION_TITLE), 0
        for server, tool in self.advertised:
            entry = self.catalog.get((server, tool)) or {}
            desc = str(entry.get("description") or entry.get("signature") or "")
            line = f"- {server}:{tool}" + (f" — {desc}" if desc else "")
            cost = estimate(line) + 1
            if used + cost > self.budget:
                cut += 1
                continue
            lines.append(line)
            used += cost
        if not lines:
            return ""
        text = SECTION_TITLE + "\n" + "\n".join(lines)
        if cut:
            text += f"\n(+{cut} more: search by keyword with tool_search)"
        return text

    def tool_search_schema(self) -> dict:
        return {"type": "function", "function": {
            "name": "tool_search",
            "description": "Search the MCP tools this task was granted (BM25 over name and description) "
                           "and load the full schema of the best matches so you can call them.",
            "parameters": {"type": "object",
                           "properties": {"query": {"type": "string"}, "k": {"type": "integer"}},
                           "required": ["query"]}}}

    # ------------------------------------------------------------ search + load
    def search(self, query: str, k: int = 5) -> dict:
        query = str(query or "").strip()
        k = max(1, min(int(k or 5), 20))
        if not self.enabled or not query:
            return {"query": query, "matches": [], "total": 0}
        keys = [key for key in sorted(self._by_surface.values())]
        scores = pack.bm25_scores(query, [_corpus(self.catalog[key]) for key in keys])
        ranked = sorted(((score, key) for score, key in zip(scores, keys) if score > 0),
                        key=lambda row: (-row[0], row[1]))
        matches = []
        for score, (server, tool) in ranked[:k]:
            name = self.surface_name(server, tool)
            rec = self.load(server, tool)
            entry = self.catalog[(server, tool)]
            matches.append({"server": server, "tool": tool, "name": name,
                            "description": str(entry.get("description") or ""),
                            "signature": str(entry.get("signature") or tool),
                            "score": round(float(score), 3), "loaded": bool(rec.get("ok"))})
        return {"query": query, "matches": matches, "total": len(ranked),
                "loaded": sum(1 for m in matches if m["loaded"])}

    def load(self, server: str, tool: str) -> dict:
        """Load one granted tool's full schema. Never widens the task's grants."""
        if not self.enabled:
            rec = {"ok": False, "code": DENIED, "why": self.why or "deferred loading is off",
                   "server": server, "tool": tool}
            self.record("refused", server, tool, why=rec["why"])
            return rec
        if not pack.in_scope(self.task, server, tool):
            rec = {"ok": False, "code": DENIED, "server": server, "tool": tool,
                   "why": "the task was not granted this tool (grant it with --mcp server:tool)"}
            self.record("refused", server, tool, why=rec["why"])
            return rec
        entry = self.catalog.get((server, tool))
        if entry is None:
            rec = {"ok": False, "code": DENIED, "server": server, "tool": tool,
                   "why": "the tool is not in the server's catalog (agentkit tools refresh)"}
            self.record("refused", server, tool, why=rec["why"])
            return rec
        name = self.surface_name(server, tool)
        if name in self.loaded:
            return {"ok": True, "already": True, "server": server, "tool": tool, "name": name}
        cost = schema_tokens(entry, name)
        if self.loaded_tokens + cost > self.budget:
            rec = {"ok": False, "code": DENIED, "server": server, "tool": tool,
                   "why": f"the tools budget is spent ({self.loaded_tokens} + {cost} > {self.budget} tokens); "
                          "nothing was loaded",
                   "tokens": cost, "budget": self.budget}
            self.record("refused", server, tool, why=rec["why"], tokens=cost, budget=self.budget)
            return rec
        self.worker.tools.append(openai_schema(entry, name))
        self.worker.tool_names.add(name)
        self.loaded[name] = (server, tool)
        self.loaded_tokens += cost
        self.record("loaded", server, tool, tokens=cost, budget=self.budget)
        return {"ok": True, "server": server, "tool": tool, "name": name, "tokens": cost}

    # ------------------------------------------------------------ calls
    def handles(self, name: str) -> bool:
        """A model call this surface owns: tool_search, a granted tool, or one of its advertised
        names. Everything else (the builtin core tools) stays with the worker."""
        if name == "tool_search":
            return True
        if not self.enabled:
            return False
        return name in self._by_surface or any(self.surface_name(s, t) == name for s, t in self.advertised)

    def run(self, name: str, args: dict) -> dict:
        """Dispatch one model call: tool_search, or a loaded/callable deferred MCP tool."""
        if name == "tool_search":
            return {"ok": True, "data": self.search(args.get("query", ""), args.get("k", 5)),
                    "error": None, "truncated": False, "next": None}
        key = self._by_surface.get(name)
        if key is None:
            # a name the directory printed but the catalog no longer has: resolve by advertised name
            key = next((k for k in self.advertised if self.surface_name(*k) == name), None)
        if key is None:
            return self._error(f"unknown deferred tool {name}")
        server, tool = key
        rec = self.load(server, tool)
        if not rec.get("ok"):
            return self._error(rec.get("why") or "the tool could not be loaded",
                               code=rec.get("code") or DENIED)
        return self.call(server, tool, args)

    def _client(self, server: str):
        client = self._clients.get(server)
        if client is None:
            from . import mcp_stdio
            from .config import mcp_server_spec

            spec = mcp_server_spec(self.cfg, server)
            if spec is None:
                raise ValueError(f"MCP server {server!r} is not in the project registry")
            import os

            env = {key: os.environ[key] for key in spec.get("env") or [] if os.environ.get(key)}
            client = mcp_stdio.StdioClient([*spec["command"], *spec["args"]], env={**os.environ, **env},
                                           cwd=self.root)
            client.start()   # lazy: the server is spawned on the first CALL, never on a load
            self._clients[server] = client
        return client

    def call(self, server: str, tool: str, arguments: dict) -> dict:
        try:
            result = self._client(server).call_tool(tool, arguments or {})
        except Exception as e:  # noqa: BLE001 -- an MCP failure is a tool result, not a crash
            return self._error(f"MCP call failed: {type(e).__name__}: {str(e)[:200]}", code="AK-MCP-FILTER-CALL")
        data = result.get("structuredContent") if isinstance(result, dict) else None
        if data is None and isinstance(result, dict):
            data = result.get("content")
        failed = bool(isinstance(result, dict) and result.get("isError"))
        if failed:
            return {"ok": False, "data": data, "error": {"what": f"{tool} returned an error", "why": "",
                                                          "next": None, "code": "AK-MCP-FILTER-CALL"},
                    "truncated": False, "next": None}
        return {"ok": True, "data": data, "error": None, "truncated": False, "next": None}

    def close(self) -> None:
        for client in list(self._clients.values()):
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        self._clients = {}

    @staticmethod
    def _error(what: str, code: Optional[str] = None) -> dict:
        error = {"what": what, "why": "", "next": None}
        if code:
            error["code"] = code
        return {"ok": False, "data": None, "error": error, "truncated": False, "next": None}
