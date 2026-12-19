# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Minimal MCP stdio server exposing AgentKit's core tools and resources."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import queue
import re
import secrets
import shlex
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from . import __version__
from . import run as process_run
from .core import AKError, dumps, find_git_root

PROTOCOL_VERSIONS = {"2025-06-18", "2025-11-25"}
SERVER_INFO = {"name": "agentkit", "version": __version__}
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "data": {},
        "error": {"type": ["object", "null"]},
        "truncated": {"type": "boolean"},
        "next": {"type": ["string", "null"]},
        "next_tool": {
            "type": ["object", "null"],
            "properties": {
                "name": {"type": "string"},
                "arguments": {"type": "object"},
            },
            "required": ["name", "arguments"],
            "additionalProperties": False,
        },
    },
    "required": ["ok", "data", "error", "truncated", "next"],
    "additionalProperties": True,
}


def _tool(name: str, description: str, properties: dict, required: list[str] | None = None,
          annotations: dict | None = None, output_schema: dict | None = OUTPUT_SCHEMA) -> dict:
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    # Key order matches the pre-0.3.0 _tool exactly (outputSchema before annotations):
    # full mode must serialize byte-identically to the pre-change tree.
    tool = {"name": name, "description": description, "inputSchema": schema}
    if output_schema is not None:
        tool["outputSchema"] = output_schema
    tool["annotations"] = annotations or {}
    return tool


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


def _schema_issues(schema: dict, value: Any, path: str = "arguments") -> list[str]:
    issues = []
    expected = schema.get("type")
    types = expected if isinstance(expected, list) else [expected] if expected else []
    if types and not any(_type_matches(value, item) for item in types):
        return [f"{path}: expected {' or '.join(types)}"]
    if "enum" in schema and value not in schema["enum"]:
        issues.append(f"{path}: expected one of {schema['enum']}")
    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        for key in schema.get("required") or []:
            if key not in value:
                issues.append(f"{path}: missing required field '{key}'")
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in properties:
                    issues.append(f"{path}: unknown field '{key}'")
        for key, item in value.items():
            child = properties.get(key)
            if child is None and isinstance(schema.get("additionalProperties"), dict):
                child = schema["additionalProperties"]
            if isinstance(child, dict):
                issues += _schema_issues(child, item, f"{path}.{key}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            issues.append(f"{path}: expected at least {schema['minItems']} item(s)")
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                issues += _schema_issues(items, item, f"{path}[{index}]")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            issues.append(f"{path}: must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            issues.append(f"{path}: must be <= {schema['maximum']}")
    return issues


def _normalize_tool_arguments(name: str, arguments: dict) -> tuple[dict, list[str]]:
    args = dict(arguments)
    issues = []
    if name == "agentkit_read":
        if "spec" in args and "path" in args:
            issues.append("arguments: use only one of 'spec' or 'path'")
        elif "path" in args:
            args["spec"] = args.pop("path")
        if "spec" not in args:
            issues.append("arguments: missing required field 'spec' (or alias 'path')")
    single = {"agentkit_task_report", "agentkit_task_diff", "agentkit_task_steer", "agentkit_task_answer",
              "agentkit_task_accept", "agentkit_task_reject", "agentkit_task_handoff",
              "agentkit_task_resume", "agentkit_task_cancel"}
    if name in single:
        if "id" in args and "ids" in args:
            issues.append("arguments: use only one of 'id' or 'ids'")
        elif "ids" in args:
            ids = args.pop("ids")
            if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str):
                issues.append("arguments.ids: single-task tools require exactly one string id")
            else:
                args["id"] = ids[0]
        if "id" not in args:
            issues.append("arguments: missing required field 'id' (or alias 'ids')")
    if name in ("agentkit_task_status", "agentkit_task_wait"):
        if "id" in args and "ids" in args:
            issues.append("arguments: use only one of 'id' or 'ids'")
        elif "id" in args:
            if not isinstance(args["id"], str):
                issues.append("arguments.id: expected string")
            else:
                args["ids"] = [args.pop("id")]
        if name == "agentkit_task_wait" and not args.get("ids"):
            issues.append("arguments: missing required field 'ids' (or alias 'id')")
    return args, issues


TOOLS = [
    _tool("agentkit_doctor", "Check version, git, write access, disk, tree-sitter and model configuration.", {},
          annotations={"readOnlyHint": True}),
    _tool("agentkit_manual", "Return the generated operating manual or one command's details.",
          {"words": {"type": "array", "items": {"type": "string"}}, "all": {"type": "boolean"}},
          annotations={"readOnlyHint": True}),
    _tool("agentkit_logs", "Read structured run/task events or redacted raw run output.",
          {"id": {"type": "string"}, "errors": {"type": "boolean"}, "tail": {"type": "integer"},
           "raw": {"type": "boolean"}}, ["id"], {"readOnlyHint": True}),
    _tool("agentkit_repo_map", "Return a budgeted repository map with directories and top symbols.",
          {"path": {"type": "string"}}, annotations={"readOnlyHint": True}),
    _tool("agentkit_search", "Search repository text with regex or literal matching.",
          {"pattern": {"type": "string"}, "path": {"type": "string"}, "glob": {"type": "string"},
           "fixed": {"type": "boolean"}, "ignore_case": {"type": "boolean"}, "offset": {"type": "integer"}},
          ["pattern"], {"readOnlyHint": True}),
    _tool("agentkit_glob", "Find repository files by glob pattern while respecting .gitignore by default.",
          {"pattern": {"type": "string"}, "path": {"type": "string"}, "no_ignore": {"type": "boolean"},
           "offset": {"type": "integer"}}, ["pattern"], {"readOnlyHint": True}),
    _tool("agentkit_read", "Read a file, line range, or symbol with budgeted output; 'path' is an alias for 'spec'.",
          {"spec": {"type": "string"}, "path": {"type": "string"}, "allow_secret_file": {"type": "boolean"}},
          annotations={"readOnlyHint": True}),
    _tool("agentkit_edit", "Replace one exact unique snippet; syntax errors are rejected.",
          {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"},
           "all": {"type": "boolean"}, "dry_run": {"type": "boolean"}},
          ["path", "old", "new"], {"readOnlyHint": False, "destructiveHint": False}),
    _tool("agentkit_run", "Run a shell command with timeout, permission checks and filtered output.",
          {"command": {"type": "string"}, "timeout": {"type": "number"}, "cwd": {"type": "string"},
           "raw": {"type": "boolean"}}, ["command"],
          {"readOnlyHint": False, "destructiveHint": True}),
    _tool("agentkit_verify", "Run acceptance checks in a clean worktree or temporary copy.",
          {"checks": {"type": "array", "items": {"type": "string"}, "minItems": 1},
           "timeout": {"type": "number"}, "base": {"type": "string"}, "receipt": {"type": "boolean"}}, ["checks"],
          {"readOnlyHint": False, "destructiveHint": False}),
    _tool("agentkit_memory_search", "Search project memory by keyword.",
          {"query": {"type": "string"}}, ["query"], {"readOnlyHint": True}),
    _tool("agentkit_credential_show", "Show non-secret credential grant/binding metadata for a task or id.",
          {"target": {"type": "string"}}, ["target"], {"readOnlyHint": True}),
    _tool("agentkit_credential_revoke", "Revoke a credential grant or task binding without exposing secret values.",
          {"target": {"type": "string"}}, ["target"], {"readOnlyHint": False, "destructiveHint": True}),
    _tool("agentkit_route", "Route a task using measured model profiles, risk and expected verified cost.",
          {"task_id": {"type": "string"}, "complexity": {"type": "integer", "minimum": 0, "maximum": 3},
           "blast_radius": {"type": "integer", "minimum": 0, "maximum": 3},
           "context_pressure": {"type": "integer", "minimum": 0, "maximum": 3},
           "required_capabilities": {"type": "array", "items": {"type": "string"}},
           "verification_strength": {"type": "string", "enum": ["basic", "standard", "strong"]},
           "profiles": {"type": "array", "items": {"type": "object", "required": ["model_id", "model_version", "evaluated_at", "eval_config_sha256"],
                         "properties": {"model_id": {"type": "string"}, "model_version": {"type": "string"},
                                        "status": {"type": "string", "enum": ["provisional", "active", "deprecated", "revoked"]},
                                        "capabilities": {"type": "object", "additionalProperties": {"type": "number"}},
                                        "pricing": {"type": "object"}, "limits": {"type": "object"}, "evidence": {"type": "object"},
                                        "evaluated_at": {"type": "string"}, "eval_config_sha256": {"type": "string"}}}},
           "min_samples": {"type": "integer", "minimum": 1}, "capability_threshold": {"type": "number", "minimum": 0, "maximum": 1}},
          ["task_id", "complexity", "blast_radius", "profiles"], {"readOnlyHint": True}),
    _tool("agentkit_task_create", "Create an isolated worker task with frozen fail-to-pass acceptance.",
          {"goal": {"type": "string"}, "goal_summary_en": {"type": "string"},
           "checks": {"type": "array", "items": {"type": "string"}, "minItems": 1},
           "allow": {"type": "array", "items": {"type": "string"}}, "attachments": {"type": "array", "items": {"type": "string"}},
           "model": {"type": "string"},
           "backend": {"type": "string", "enum": ["builtin", "codex", "opencode", "qoder", "cursor", "claude_code"]},
           "tier": {"type": "string"}, "budget_tokens": {"type": "integer"}, "budget_usd": {"type": "number"},
           "budget_minutes": {"type": "number"}, "effort": {"type": "string", "enum": ["low", "medium", "high"]},
           "allow_baseline_pass": {"type": "boolean"},
           "fresh": {"type": "boolean"}},
          ["goal", "checks"], {"readOnlyHint": False, "destructiveHint": False}),
    _tool("agentkit_task_status", "Return compact status for one or more tasks; 'id' is a single-task alias for 'ids'.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}}},
          annotations={"readOnlyHint": True}),
    _tool("agentkit_task_wait", "Wait for tasks to finish and return a compact report; 'id' is a single-task alias for 'ids'.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
           "timeout": {"type": "number"}, "no_report": {"type": "boolean"}},
          annotations={"readOnlyHint": True}),
    _tool("agentkit_task_report", "Return the independent verification report for a task; 'ids' accepts one id.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}},
           "details": {"type": "boolean"}, "include_images": {"type": "boolean"}}, annotations={"readOnlyHint": True}),
    _tool("agentkit_task_diff", "Return a budgeted tracked and untracked task diff; 'ids' accepts one id.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}},
           "offset": {"type": "integer"}}, annotations={"readOnlyHint": True}),
    _tool("agentkit_task_steer", "Append a constraint to a queued or paused task; 'ids' accepts one id.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}},
           "text": {"type": "string"}}, ["text"], {"readOnlyHint": False}),
    _tool("agentkit_task_answer", "Answer a worker question and resume the task; 'ids' accepts one id.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}},
           "text": {"type": "string"}}, ["text"], {"readOnlyHint": False}),
    _tool("agentkit_task_accept", "Record acceptance of a verified pass without merging; 'ids' accepts one id.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}}},
          {"readOnlyHint": False}),
    _tool("agentkit_task_reject", "Record task rejection and reason; 'ids' accepts one id.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}},
           "reason": {"type": "string"}}, {"readOnlyHint": False}),
    _tool("agentkit_task_handoff", "Resume a paused task with another model or backend while preserving worktree and budgets; 'ids' accepts one id.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}}, "model": {"type": "string"},
           "backend": {"type": "string", "enum": ["builtin", "codex", "opencode", "qoder", "cursor", "claude_code"]}, "budget_tokens": {"type": "integer"},
           "budget_usd": {"type": "number"}, "budget_minutes": {"type": "number"},
           "effort": {"type": "string", "enum": ["low", "medium", "high"]}},
          annotations={"readOnlyHint": False, "destructiveHint": False}),
    _tool("agentkit_task_resume", "Resume a paused, interrupted or stopped task in its original worktree; 'ids' accepts one id.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}}, "model": {"type": "string"},
           "backend": {"type": "string", "enum": ["builtin", "codex", "opencode", "qoder", "cursor", "claude_code"]},
           "budget_tokens": {"type": "integer"}, "budget_usd": {"type": "number"}, "budget_minutes": {"type": "number"},
           "effort": {"type": "string", "enum": ["low", "medium", "high"]}},
          annotations={"readOnlyHint": False, "destructiveHint": False}),
    _tool("agentkit_task_cancel", "Cancel a task while preserving its worktree; 'ids' accepts one id.",
          {"id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}}},
          annotations={"readOnlyHint": False, "destructiveHint": False}),
    _tool("agentkit_goal_create", "Create a bounded Goal that loops through execution and independent verification.",
          {"outcome": {"type": "string"}, "checks": {"type": "array", "items": {"type": "string"}, "minItems": 1},
           "allow": {"type": "array", "items": {"type": "string"}}, "attachments": {"type": "array", "items": {"type": "string"}},
           "model": {"type": "string"},
           "budget_tokens": {"type": "integer"}, "budget_usd": {"type": "number"}, "budget_minutes": {"type": "number"},
           "max_iterations": {"type": "integer"}, "failover": {"type": "array", "items": {"type": "string"}}},
          ["outcome", "checks"], {"readOnlyHint": False, "destructiveHint": False}),
    _tool("agentkit_goal_run", "Run a Goal until verified completion, a stop condition, or the timeout.",
          {"id": {"type": "string"}, "timeout": {"type": "number"}}, ["id"],
          {"readOnlyHint": False, "destructiveHint": False}),
    _tool("agentkit_goal_status", "Return compact Goal status.",
          {"id": {"type": "string"}}, ["id"], {"readOnlyHint": True}),
    _tool("agentkit_goal_wait", "Wait for a Goal terminal state.",
          {"id": {"type": "string"}, "timeout": {"type": "number"}}, ["id"], {"readOnlyHint": True}),
    _tool("agentkit_goal_report", "Return Goal status and task evidence.",
          {"id": {"type": "string"}}, ["id"], {"readOnlyHint": True}),
    _tool("agentkit_goal_steer", "Append a constraint without changing the Goal outcome.",
          {"id": {"type": "string"}, "text": {"type": "string"}}, ["id", "text"], {"readOnlyHint": False}),
    _tool("agentkit_goal_cancel", "Cancel a Goal and its underlying task.",
          {"id": {"type": "string"}}, ["id"], {"readOnlyHint": False, "destructiveHint": True}),
    _tool("agentkit_goal_resume", "Resume an unfinished Goal and its resumable task.",
          {"id": {"type": "string"}, "model": {"type": "string"}, "budget_tokens": {"type": "integer"},
           "budget_usd": {"type": "number"}, "budget_minutes": {"type": "number"}}, ["id"],
          {"readOnlyHint": False, "destructiveHint": False}),
    _tool("agentkit_goal_answer", "Answer the worker question and continue the Goal.",
          {"id": {"type": "string"}, "text": {"type": "string"}}, ["id", "text"], {"readOnlyHint": False}),
    _tool("agentkit_code_search", "Search code passages using builtin or XERJ backend.",
          {"query": {"type": "string"}, "prefix": {"type": "string"}, "k": {"type": "integer"},
           "full": {"type": "integer"}, "backend": {"type": "string", "enum": ["auto", "builtin", "xerj"]}},
          ["query"], {"readOnlyHint": True}),
    _tool("agentkit_code_defs", "Find symbol definitions using builtin or XERJ backend.",
          {"symbol": {"type": "string"}, "prefix": {"type": "string"}, "k": {"type": "integer"},
           "kind": {"type": "string"}, "lang": {"type": "string"},
           "backend": {"type": "string", "enum": ["auto", "builtin", "xerj"]}},
          ["symbol"], {"readOnlyHint": True}),
    _tool("agentkit_code_refs", "Find symbol references using LSP or a labeled lexical fallback.",
          {"symbol": {"type": "string"}, "path": {"type": "string"}, "line": {"type": "integer"},
           "column": {"type": "integer"}, "k": {"type": "integer"},
           "include_declaration": {"type": "boolean"},
           "backend": {"type": "string", "enum": ["auto", "builtin", "lsp"]}},
          ["symbol"], {"readOnlyHint": True}),
    _tool("agentkit_code_index", "Index a folder with XERJ.",
          {"path": {"type": "string"}, "prefix": {"type": "string"}}, [], {"readOnlyHint": False}),
]

# ---------------------------------------------------------------------------------------------
# C-26 WP3: manager-side schema profiles (config `[mcp_server] profile = "full" | "core"`).
#
# "full" (default, and the pre-0.3.0 behavior) exposes TOOLS unchanged.
# "core" keeps the resident set below at full input schema and turns every other tool into a
# one-line directory entry; agentkit_tool_search finds a tool by keyword and agentkit_call reaches
# it through exactly the direct-call validation and dispatch path.
#
# Resident selection. Local data is thin: the only call-frequency signal in this tree and its
# sibling checkouts is `.agentkit/logs/events*.jsonl`, which records CLI commands (the MCP tools
# map one-to-one onto them) but never MCP tools/call events. Across 10 event logs (340 records,
# 2026-11-24 .. 2026-12-10) the ranked steps are: read 120 errors, manual 108 commands,
# memory 53, run 30, edit 24, model 2. That is enough to confirm read/manual/memory/run/edit but
# not to rank the task and code-intelligence families, so the rest is reasoned judgement: the
# manager's daily loop is read -> edit -> run -> search/glob, plus dispatch (task_create) and
# independent verification (task_status, task_report). verify, logs, doctor, wait, accept/reject,
# the whole Goal and code-intelligence families stay in the directory and are one search away.
CORE_RESIDENT = (
    "agentkit_read",
    "agentkit_edit",
    "agentkit_run",
    "agentkit_search",
    "agentkit_glob",
    "agentkit_manual",       # highest measured command count; how a manager learns the CLI contract
    "agentkit_memory_search",  # third-highest measured command count
    "agentkit_task_create",
    "agentkit_task_status",
    "agentkit_task_report",
)
# Fresh tools that exist only in the core profile; full mode is byte-identical to 0.2.15.
CORE_ONLY = ("agentkit_tool_search", "agentkit_call")
TOOL_SEARCH_MAX_K = 50
TOOL_SEARCH_DEFAULT_K = 10
_DIRECTORY_DESCRIPTION_CHARS = 64


def _one_line(text: str, limit: int = _DIRECTORY_DESCRIPTION_CHARS) -> str:
    """First sentence of a tool description, cut at `limit` characters."""
    sentence = str(text).split(". ")[0].rstrip(".")
    return sentence if len(sentence) <= limit else sentence[: limit - 1].rstrip() + "…"


_TYPE_SHORT = {"string": "str", "integer": "int", "number": "num", "boolean": "bool",
               "array": "arr", "object": "obj"}


def _type_name(prop: dict) -> str:
    expected = prop.get("type")
    if isinstance(expected, list):
        return "|".join(_TYPE_SHORT.get(str(item), str(item)) for item in expected)
    return _TYPE_SHORT.get(str(expected), str(expected) if expected else "any")


def _signature(tool: dict, limit: int = 120) -> str:
    """Compact call signature: name(required:type, optional?). Not a schema."""
    schema = tool["inputSchema"]
    properties = schema.get("properties") or {}
    required = list(schema.get("required") or [])
    parts = []
    for key in required + [k for k in properties if k not in required]:
        prop = properties.get(key) or {}
        parts.append(f"{key}:{_type_name(prop)}" if key in required else f"{key}?")
    out = f"{tool['name']}({', '.join(parts)})"
    return out if len(out) <= limit else out[: limit - 1].rstrip() + "…"


def _resident_entry(tool: dict) -> dict:
    """Resident core entry: full input schema, no outputSchema (see _tools_result)."""
    return {"name": tool["name"], "description": tool["description"],
            "inputSchema": tool["inputSchema"], "annotations": tool["annotations"]}


def _directory_entry(tool: dict) -> dict:
    """One-line directory entry: name, short description, legal empty schema, no validation detail."""
    return {"name": tool["name"], "description": _one_line(tool["description"]),
            "inputSchema": {"type": "object"}}


def _tool_search_definition() -> dict:
    return _tool("agentkit_tool_search",
                 "Search all AgentKit tools by keyword; returns name, one-line description and compact "
                 "signature. Call a hit with agentkit_call.",
                 {"query": {"type": "string"},
                  "k": {"type": "integer", "minimum": 1, "maximum": TOOL_SEARCH_MAX_K}},
                 ["query"], {"readOnlyHint": True}, output_schema=None)


def _agentkit_call_definition() -> dict:
    return _tool("agentkit_call",
                 "Call any AgentKit tool by name; argument validation, permission checks and results are "
                 "identical to a direct call.",
                 {"name": {"type": "string"}, "arguments": {"type": "object"}},
                 ["name"], {}, output_schema=None)


def _core_tool_entries() -> list:
    resident = set(CORE_RESIDENT)
    entries = [_resident_entry(tool) for tool in TOOLS if tool["name"] in resident]
    entries += [_directory_entry(tool) for tool in TOOLS if tool["name"] not in resident]
    entries += [_tool_search_definition(), _agentkit_call_definition()]
    # Core entries omit outputSchema: it was byte-identical on all 39 pre-0.3.0 tools and MCP makes
    # it optional. Results still carry the same ok/data/error/truncated/next structuredContent.
    return entries


def tools_for(profile: str) -> list:
    """The tools/list payload for a profile. Unknown profiles were rejected before this point."""
    return _core_tool_entries() if profile == "core" else TOOLS


def _search_corpus(tool: dict) -> str:
    # Split identifiers so "task diff" matches agentkit_task_diff; property names are searchable too.
    name = tool["name"].replace("_", " ")
    props = " ".join(str(key).replace("_", " ") for key in (tool["inputSchema"].get("properties") or {}))
    return f"{name} {tool['description']} {props}"


def _search_hit(tool: dict, score: float, resident: bool) -> dict:
    return {"name": tool["name"], "description": _one_line(tool["description"], 120),
            "signature": _signature(tool), "resident": resident, "score": round(score, 3)}


def tool_search(query: str, k: int = TOOL_SEARCH_DEFAULT_K) -> dict:
    """Keyword (BM25) search over all 39 tools; compact hits only, never full schemas."""
    from .pack import bm25_scores

    query = str(query or "").strip()
    k = max(1, min(int(k or TOOL_SEARCH_DEFAULT_K), TOOL_SEARCH_MAX_K))
    if not query:
        return {"query": query, "total": 0, "matches": [],
                "hint": "pass a keyword such as 'task diff' or 'credential'"}
    scores = bm25_scores(query, [_search_corpus(tool) for tool in TOOLS])
    ranked = sorted(((score, index) for index, score in enumerate(scores) if score > 0),
                    key=lambda item: (-item[0], TOOLS[item[1]]["name"]))
    resident = set(CORE_RESIDENT)
    matches = [_search_hit(TOOLS[index], score, TOOLS[index]["name"] in resident)
               for score, index in ranked[:k]]
    return {"query": query, "total": len(ranked), "matches": matches,
            "hint": "call with agentkit_call(name=<match.name>, arguments={...})"}


def _argv(name: str, a: dict) -> list:
    if name == "agentkit_doctor":
        return ["doctor"]
    if name == "agentkit_manual":
        return ["manual", *(a.get("words") or []), *(["--all"] if a.get("all") else [])]
    if name == "agentkit_logs":
        out = ["logs", a["id"]]
        if a.get("errors"):
            out.append("--errors")
        if a.get("tail") is not None:
            out += ["--tail", str(a["tail"])]
        if a.get("raw"):
            out.append("--raw")
        return out
    if name == "agentkit_repo_map":
        return ["repo_map", *([a["path"]] if a.get("path") else [])]
    if name == "agentkit_search":
        out = ["search", a["pattern"]]
        if a.get("path"):
            out.append(a["path"])
        for key, flag in (("glob", "--glob"), ("offset", "--offset")):
            if a.get(key) is not None:
                out += [flag, str(a[key])]
        if a.get("fixed"):
            out.append("--fixed")
        if a.get("ignore_case"):
            out.append("--ignore-case")
        return out
    if name == "agentkit_glob":
        out = ["glob", a["pattern"]]
        if a.get("path"):
            out.append(a["path"])
        if a.get("no_ignore"):
            out.append("--no-ignore")
        if a.get("offset") is not None:
            out += ["--offset", str(a["offset"])]
        return out
    if name == "agentkit_read":
        return ["read", a["spec"], *(["--allow-secret-file"] if a.get("allow_secret_file") else [])]
    if name == "agentkit_edit":
        out = ["edit", a["path"], "--old", a["old"], "--new", a["new"]]
        if a.get("all"):
            out.append("--all")
        if a.get("dry_run"):
            out.append("--dry-run")
        return out
    if name == "agentkit_run":
        out = ["run", a["command"]]
        for key, flag in (("timeout", "--timeout"), ("cwd", "--cwd")):
            if a.get(key) is not None:
                out += [flag, str(a[key])]
        if a.get("raw"):
            out.append("--raw")
        return out
    if name == "agentkit_verify":
        out = ["verify"]
        for check in a["checks"]:
            out += ["--check", check]
        if a.get("timeout") is not None:
            out += ["--timeout", str(a["timeout"])]
        if a.get("base"):
            out += ["--base", a["base"]]
        if a.get("receipt"):
            out.append("--receipt")
        return out
    if name == "agentkit_memory_search":
        return ["memory", "search", a["query"]]
    if name == "agentkit_credential_show":
        return ["credential", "show", a["target"]]
    if name == "agentkit_credential_revoke":
        return ["credential", "revoke", a["target"]]
    if name == "agentkit_task_create":
        out = ["task", "create", a["goal"]]
        if a.get("goal_summary_en"):
            out += ["--goal-summary-en", a["goal_summary_en"]]
        for check in a["checks"]:
            out += ["--check", check]
        for path in a.get("allow") or []:
            out += ["--allow", path]
        for path in a.get("attachments") or []:
            out += ["--attach", path]
        for key, flag in (("model", "--model"), ("backend", "--backend"), ("tier", "--tier"),
                          ("budget_tokens", "--budget-tokens"), ("budget_usd", "--budget-usd"),
                          ("budget_minutes", "--budget-minutes"), ("effort", "--effort")):
            if a.get(key) is not None:
                out += [flag, str(a[key])]
        if a.get("allow_baseline_pass"):
            out.append("--allow-baseline-pass")
        if a.get("fresh"):
            out.append("--fresh")
        return out
    if name == "agentkit_task_status":
        return ["task", "status", *(a.get("ids") or [])]
    if name == "agentkit_task_wait":
        out = ["task", "wait", *(a.get("ids") or [])]
        if a.get("timeout") is not None:
            out += ["--timeout", str(a["timeout"])]
        if a.get("no_report"):
            out.append("--no-report")
        return out
    if name == "agentkit_task_report":
        return ["task", "report", a["id"], *(["--details"] if a.get("details") or a.get("include_images") else [])]
    if name == "agentkit_task_diff":
        return ["task", "diff", a["id"], *(["--offset", str(a["offset"])] if a.get("offset") is not None else [])]
    if name == "agentkit_task_steer":
        return ["task", "steer", a["id"], a["text"]]
    if name == "agentkit_task_answer":
        return ["task", "answer", a["id"], a["text"]]
    if name == "agentkit_task_accept":
        return ["task", "accept", a["id"]]
    if name == "agentkit_task_reject":
        return ["task", "reject", a["id"], *([a["reason"]] if a.get("reason") else [])]
    if name == "agentkit_task_handoff":
        out = ["task", "handoff", a["id"]]
        if a.get("model"):
            out += ["--model", a["model"]]
        if a.get("backend"):
            out += ["--backend", a["backend"]]
        for key, flag in (("budget_tokens", "--budget-tokens"), ("budget_usd", "--budget-usd"),
                          ("budget_minutes", "--budget-minutes"), ("effort", "--effort")):
            if a.get(key) is not None:
                out += [flag, str(a[key])]
        return out
    if name == "agentkit_task_resume":
        out = ["task", "resume", a["id"]]
        for key, flag in (("model", "--model"), ("backend", "--backend"),
                          ("budget_tokens", "--budget-tokens"), ("budget_usd", "--budget-usd"),
                          ("budget_minutes", "--budget-minutes"), ("effort", "--effort")):
            if a.get(key) is not None:
                out += [flag, str(a[key])]
        return out
    if name == "agentkit_task_cancel":
        return ["task", "cancel", a["id"]]
    if name == "agentkit_goal_create":
        out = ["goal", "create", a["outcome"]]
        for check in a["checks"]:
            out += ["--check", check]
        for path in a.get("allow") or []:
            out += ["--allow", path]
        for path in a.get("attachments") or []:
            out += ["--attach", path]
        for model in a.get("failover") or []:
            out += ["--failover", model]
        for key, flag in (("model", "--model"), ("budget_tokens", "--budget-tokens"),
                          ("budget_usd", "--budget-usd"), ("budget_minutes", "--budget-minutes"),
                          ("max_iterations", "--max-iterations")):
            if a.get(key) is not None:
                out += [flag, str(a[key])]
        return out
    if name == "agentkit_goal_run":
        return ["goal", "run", a["id"], *(["--timeout", str(a["timeout"])] if a.get("timeout") is not None else [])]
    if name == "agentkit_goal_status":
        return ["goal", "status", a["id"]]
    if name == "agentkit_goal_wait":
        return ["goal", "wait", a["id"], *(["--timeout", str(a["timeout"])] if a.get("timeout") is not None else [])]
    if name == "agentkit_goal_report":
        return ["goal", "report", a["id"]]
    if name == "agentkit_goal_steer":
        return ["goal", "steer", a["id"], a["text"]]
    if name == "agentkit_goal_cancel":
        return ["goal", "cancel", a["id"]]
    if name == "agentkit_goal_resume":
        out = ["goal", "resume", a["id"]]
        for key, flag in (("model", "--model"), ("budget_tokens", "--budget-tokens"),
                          ("budget_usd", "--budget-usd"), ("budget_minutes", "--budget-minutes")):
            if a.get(key) is not None:
                out += [flag, str(a[key])]
        return out
    if name == "agentkit_goal_answer":
        return ["goal", "answer", a["id"], a["text"]]
    if name == "agentkit_code_search":
        out = ["code", "search", a["query"], "-k", str(a.get("k", 5)), "--full", str(a.get("full", 600)),
               "--backend", a.get("backend", "auto")]
        if a.get("prefix"):
            out += ["--prefix", a["prefix"]]
        return out
    if name == "agentkit_code_defs":
        out = ["code", "defs", a["symbol"], "-k", str(a.get("k", 5)), "--backend", a.get("backend", "auto")]
        for key, flag in (("prefix", "--prefix"), ("kind", "--kind"), ("lang", "--lang")):
            if a.get(key):
                out += [flag, a[key]]
        return out
    if name == "agentkit_code_refs":
        out = ["code", "refs", a["symbol"], "-k", str(a.get("k", 5)), "--backend", a.get("backend", "auto")]
        for key, flag in (("path", "--path"), ("line", "--line"), ("column", "--column")):
            if a.get(key) is not None:
                out += [flag, str(a[key])]
        if a.get("include_declaration"):
            out.append("--include-declaration")
        return out
    if name == "agentkit_code_index":
        out = ["code", "index", a.get("path") or "."]
        if a.get("prefix"):
            out += ["--prefix", a["prefix"]]
        return out
    raise KeyError(name)


_NEXT_BUDGET_OPTIONS = {"--budget-tokens": "budget_tokens", "--budget-usd": "budget_usd",
                        "--budget-minutes": "budget_minutes"}
_NEXT_WORKER_OPTIONS = {"--model": "model", "--backend": "backend"}
_NEXT_EFFORT_OPTION = {"--effort": "effort"}
_NEXT_TASK_ID = re.compile(r"t[0-9a-f]{6,12}\Z")
_NEXT_GOAL_ID = re.compile(r"g[0-9a-f]{6,12}\Z")
_NEXT_COMMANDS = {
    ("doctor",): ("agentkit_doctor", (), {}),
    ("manual",): ("agentkit_manual", ("words*",), {"--all": "all"}),
    ("logs",): ("agentkit_logs", ("id",), {"--errors": "errors", "--tail": "tail", "--raw": "raw"}),
    ("repo_map",): ("agentkit_repo_map", ("path",), {}),
    ("repo-map",): ("agentkit_repo_map", ("path",), {}),
    ("map",): ("agentkit_repo_map", ("path",), {}),
    ("search",): ("agentkit_search", ("pattern", "path"),
                  {"--fixed": "fixed", "-F": "fixed", "--ignore-case": "ignore_case", "-i": "ignore_case",
                   "--glob": "glob", "-g": "glob", "--offset": "offset"}),
    ("glob",): ("agentkit_glob", ("pattern", "path"), {"--no-ignore": "no_ignore", "--offset": "offset"}),
    ("read",): ("agentkit_read", ("spec",), {"--allow-secret-file": "allow_secret_file"}),
    ("memory", "search"): ("agentkit_memory_search", ("query",), {}),
    ("task", "status"): ("agentkit_task_status", ("ids*",), {}),
    ("task", "wait"): ("agentkit_task_wait", ("ids*",), {"--timeout": "timeout", "--no-report": "no_report"}),
    ("task", "report"): ("agentkit_task_report", ("id",), {"--details": "details"}),
    ("task", "diff"): ("agentkit_task_diff", ("id",), {"--offset": "offset"}),
    ("task", "handoff"): ("agentkit_task_handoff", ("id",), {**_NEXT_WORKER_OPTIONS, **_NEXT_BUDGET_OPTIONS, **_NEXT_EFFORT_OPTION}),
    ("task", "resume"): ("agentkit_task_resume", ("id",), {**_NEXT_WORKER_OPTIONS, **_NEXT_BUDGET_OPTIONS, **_NEXT_EFFORT_OPTION}),
    ("task", "cancel"): ("agentkit_task_cancel", ("id",), {}),
    ("goal", "status"): ("agentkit_goal_status", ("id",), {}),
    ("goal", "run"): ("agentkit_goal_run", ("id",), {"--timeout": "timeout"}),
}


def _next_tool(next_str: str | None, root: Path | None = None) -> dict | None:
    if not isinstance(next_str, str):
        return None
    try:
        tokens = shlex.split(next_str)
    except ValueError:
        return None
    if len(tokens) < 2 or tokens[0] != "agentkit" or any(
            t in {";", "&&", "||", "|", "&", ">", ">>", "<", "->"} for t in tokens[1:]):
        return None
    tokens = tokens[1:]
    if root is not None:
        try:
            bound = Path(root).expanduser().resolve()
        except (OSError, RuntimeError):
            return None
        while tokens and tokens[0].startswith("--root"):
            flag, equals, value = tokens[0].partition("=")
            if flag != "--root":
                break
            if equals:
                tokens = tokens[1:]
            else:
                if len(tokens) < 2:
                    return None
                value = tokens[1]
                tokens = tokens[2:]
            try:
                candidate = Path(value).expanduser()
                if not candidate.is_absolute():
                    candidate = bound / candidate
                if candidate.resolve() != bound:
                    return None
            except (OSError, RuntimeError):
                return None
    if not tokens:
        return None
    command = (tokens[0],)
    if command not in _NEXT_COMMANDS and len(tokens) > 1:
        command = (tokens[0], tokens[1])
    spec = _NEXT_COMMANDS.get(command)
    if spec is None:
        return None
    name, positionals, options = spec
    schema = next((item["inputSchema"] for item in TOOLS if item["name"] == name), None)
    if schema is None:
        return None
    properties = schema["properties"]
    arguments = {}
    index = len(command)
    for positional in positionals:
        many = positional.endswith("*")
        field = positional[:-1] if many else positional
        if many:
            values = []
            while index < len(tokens) and not tokens[index].startswith("-"):
                values.append(tokens[index])
                index += 1
            arguments[field] = values
        elif index < len(tokens) and not tokens[index].startswith("-"):
            arguments[field] = tokens[index]
            index += 1
    while index < len(tokens):
        flag, equals, value = tokens[index].partition("=")
        index += 1
        option = options.get(flag)
        if option is None:
            return None
        field, repeated = option if isinstance(option, tuple) else (option, False)
        prop = properties.get(field)
        if prop is None:
            return None
        expected = prop.get("type")
        if expected == "boolean":
            if equals:
                return None
            parsed = True
        else:
            if not equals:
                if index >= len(tokens):
                    return None
                value = tokens[index]
                index += 1
            try:
                if expected == "integer":
                    parsed = int(value)
                elif expected == "number":
                    parsed = float(value)
                elif expected == "array":
                    item_type = (prop.get("items") or {}).get("type")
                    parsed = int(value) if item_type == "integer" else float(value) if item_type == "number" else value
                else:
                    parsed = value
            except (TypeError, ValueError):
                return None
        if repeated:
            arguments.setdefault(field, []).append(parsed)
        elif field in arguments:
            return None
        else:
            arguments[field] = parsed
    normalized, issues = _normalize_tool_arguments(name, arguments)
    if issues or _schema_issues(schema, normalized):
        return None
    if name.startswith("agentkit_task_"):
        ids = normalized.get("ids")
        if ids is None and "id" in normalized:
            ids = [normalized["id"]]
        if ids is not None and (not isinstance(ids, list) or any(
                not isinstance(item, str) or not _NEXT_TASK_ID.fullmatch(item) for item in ids)):
            return None
    if name.startswith("agentkit_goal_"):
        goal_id = normalized.get("id")
        if goal_id is not None and (not isinstance(goal_id, str) or not _NEXT_GOAL_ID.fullmatch(goal_id)):
            return None
    return {"name": name, "arguments": normalized}


def _call_tool(root: Path, name: str, arguments: dict, on_run_start=None) -> dict:
    from .cli import run_cli
    from .core import envelope

    if arguments is None:
        arguments = {}
    if name == "agentkit_tool_search":
        # tool_search does not go through CLI dispatch (same as agentkit_route below).
        env = envelope(True, tool_search(arguments.get("query", ""),
                                         arguments.get("k", TOOL_SEARCH_DEFAULT_K)),
                       next="agentkit_call")
        return {"resultType": "complete", "content": [{"type": "text", "text": dumps(env)}],
                "structuredContent": env, "isError": False}
    if name not in {t["name"] for t in TOOLS}:
        raise KeyError(name)
    if name == "agentkit_route":
        from .protocol import ModelProfile, ProtocolError, TaskRisk, ToolResult
        from .router import route

        try:
            risk = TaskRisk.from_dict({k: arguments[k] for k in
                                       ("complexity", "blast_radius", "context_pressure",
                                        "required_capabilities", "verification_strength") if k in arguments})
            profiles = [ModelProfile.from_dict(item) for item in arguments.get("profiles", [])]
            decision = route(arguments["task_id"], risk, profiles,
                             min_samples=int(arguments.get("min_samples", 5)),
                             capability_threshold=float(arguments.get("capability_threshold", 0.6)))
            env = ToolResult(ok=True, data=decision.to_dict()).to_dict()
        except (KeyError, TypeError, ValueError, ProtocolError) as e:
            env = ToolResult(ok=False, error={"what": str(e), "code": "AK-CONFIG"}).to_dict()
    else:
        env, _code, _human = run_cli(["--root", str(root), *_argv(name, arguments or {})], cwd=root,
                                     on_run_start=on_run_start)
    next_str = env.get("next")
    if not next_str and isinstance(env.get("error"), dict):
        next_str = env["error"].get("next")
    env["next_tool"] = _next_tool(next_str, root)
    content = [{"type": "text", "text": dumps(env)}]
    if name == "agentkit_task_report" and arguments.get("include_images") and env.get("ok"):
        from . import images, tasks

        task = tasks.load(root, str(env["data"]["task"]))
        worktree = root / task["worktree"]
        for item in env["data"].get("images") or []:
            raw = images.image_bytes(worktree, item, base_dir=worktree / "artifacts")
            content.append({"type": "image", "data": base64.b64encode(raw).decode("ascii"),
                            "mimeType": item["mime"]})
    return {"resultType": "complete", "content": content,
            "structuredContent": env, "isError": not bool(env.get("ok"))}


def _resources(root: Path) -> list:
    resources = [
        {"uri": "agentkit://manual", "name": "AgentKit operating manual", "mimeType": "text/markdown"},
        {"uri": "agentkit://capabilities", "name": "AgentKit capabilities", "mimeType": "application/json"},
        {"uri": "agentkit://tasks", "name": "AgentKit tasks", "mimeType": "application/json"},
        {"uri": "agentkit://goals", "name": "AgentKit goals", "mimeType": "application/json"},
    ]
    from . import goals, tasks

    try:
        for task in tasks.all_tasks(root):
            identifier = str(task.get("id") or "")
            if identifier:
                resources.append({"uri": f"agentkit://task/{identifier}", "name": f"Task {identifier}",
                                  "mimeType": "application/json"})
        for goal in goals.list_goals(root, limit=1000):
            identifier = str(goal.get("id") or "")
            if identifier:
                resources.append({"uri": f"agentkit://goal/{identifier}", "name": f"Goal {identifier}",
                                  "mimeType": "application/json"})
    except Exception:
        pass
    return resources


def _page(items: list, cursor, state: dict, fingerprint: str) -> tuple[list, str | None]:
    pages = state.setdefault("pages", {})
    if cursor is None:
        offset = 0
    else:
        entry = pages.pop(cursor, None) if isinstance(cursor, str) else None
        if not entry or entry[0] != fingerprint:
            raise ValueError("invalid or expired cursor")
        offset = entry[1]
    if offset < 0 or offset > len(items):
        raise ValueError("invalid cursor")
    end = offset + 50
    next_cursor = None
    if end < len(items):
        next_cursor = secrets.token_hex(12)
        pages[next_cursor] = (fingerprint, end)
        if len(pages) > 128:
            pages.pop(next(iter(pages)))
    return items[offset:end], next_cursor


def _read_resource(root: Path, uri: str) -> dict:
    if uri == "agentkit://manual":
        from .manual import markdown_overview

        return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": markdown_overview()}]}
    if uri == "agentkit://capabilities":
        from .backends import backend_capabilities
        from .config import load_config
        from .sandbox import capabilities as sandbox_capabilities
        from .sandbox import mode as sandbox_mode
        from .sandbox import no_sandbox_capabilities, policy_capabilities

        cfg = load_config(root)
        smode = sandbox_mode(cfg)
        sandbox_caps = (sandbox_capabilities() if smode not in ("off", "policy") else
                        policy_capabilities() if smode == "policy" else no_sandbox_capabilities())
        data = {"server": SERVER_INFO, "protocolVersions": sorted(PROTOCOL_VERSIONS), "root": str(root),
                "tools": [t["name"] for t in TOOLS],
                "backends": {name: backend_capabilities(name, cfg)
                             for name in ("builtin", "codex", "opencode", "qoder", "cursor", "claude_code")},
                "sandbox": {"mode": smode, "capabilities": sandbox_caps},
                "backend_variants": {"cursor_cli": backend_capabilities("cursor", cfg, transport="cli"),
                                     "cursor_sdk": backend_capabilities("cursor", cfg, transport="sdk")}}
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": dumps(data)}]}
    from . import goals, tasks
    from .core import Ctx

    if uri == "agentkit://tasks":
        data = {"tasks": [tasks.compact_status(root, task) for task in tasks.all_tasks(root)]}
    elif uri == "agentkit://goals":
        data = {"goals": goals.list_goals(root, limit=1000)}
    elif uri.startswith("agentkit://task/"):
        tid = uri.removeprefix("agentkit://task/")
        data = tasks.compact_status(root, tasks.load(root, tid))
    elif uri.startswith("agentkit://goal/"):
        gid = uri.removeprefix("agentkit://goal/")
        data = goals.status(Ctx(root=root, cwd=root), gid)
    else:
        raise KeyError(uri)
    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": dumps(data)}]}


def _meta(version: str) -> dict:
    return {"io.modelcontextprotocol/serverInfo": SERVER_INFO,
            "io.modelcontextprotocol/protocolVersion": version}


def _result(req_id: Any, result: dict, version: str) -> dict:
    result = dict(result)
    result["_meta"] = _meta(version)
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str, data: Any = None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _state() -> dict:
    return {"version": "2025-11-25", "initialized": False, "subscriptions": set(), "stop": threading.Event(),
            "ready": threading.Event(), "pages": {}, "request_lock": threading.Lock(),
            "active_request": None, "interrupt_reason": None}


def _resource_state(root: Path) -> dict:
    state = {"agentkit://tasks": [], "agentkit://goals": []}
    for kind, folder, filename in (("task", "tasks", "task.json"), ("goal", "goals", "goal.json")):
        base = root / ".agentkit" / folder
        for path in sorted(base.glob(f"*/{filename}")):
            try:
                stat = path.stat()
            except OSError:
                continue
            identifier = path.parent.name
            uri = f"agentkit://{kind}/{identifier}"
            state[uri] = (stat.st_mtime_ns, stat.st_size)
            state[f"agentkit://{kind}s"].append((identifier, stat.st_mtime_ns, stat.st_size))
    state["agentkit://tasks"] = tuple(state["agentkit://tasks"])
    state["agentkit://goals"] = tuple(state["agentkit://goals"])
    return state


def _notification(method: str, params: dict, version: str) -> dict:
    return {"jsonrpc": "2.0", "method": method, "params": {**params, "_meta": _meta(version)}}


def _watch(root: Path, state: dict, write) -> None:
    try:
        previous = _resource_state(root)
    except Exception:
        previous = {}
    state["ready"].set()
    while not state["stop"].wait(0.5):
        try:
            current = _resource_state(root)
        except Exception:
            continue
        if not state.get("initialized"):
            previous = current
            continue
        try:
            if set(current) != set(previous):
                write(_notification("notifications/resources/list_changed", {}, state["version"]))
            changed = {uri for uri in set(current) | set(previous) if current.get(uri) != previous.get(uri)}
            updated = sorted(changed & state["subscriptions"])
            for collection, prefix in (("agentkit://tasks", "agentkit://task/"),
                                        ("agentkit://goals", "agentkit://goal/")):
                if collection in updated and any(uri.startswith(prefix) for uri in updated):
                    updated = [uri for uri in updated if not uri.startswith(prefix)]
            for uri in updated[:20]:
                write(_notification("notifications/resources/updated", {"uri": uri}, state["version"]))
        except Exception:
            pass
        previous = current


def _profile(root: Path) -> str:
    """`[mcp_server] profile`; "full" when unset, refused (AK-CONFIG) when invalid.

    `agentkit mcp` validates the config before serving, so this normally sees validated values;
    the explicit check keeps that guarantee when the server runs directly (agentkit-mcp). An
    unreadable config keeps pre-0.3.0 behavior (full): read-only calls still work and mutating
    calls fail closed through the CLI, governed by the existing config fail-closed tests."""
    from .config import MCP_PROFILES, load_config

    cfg = load_config(root)
    if cfg.get("_error"):
        return "full"
    table = cfg.get("mcp_server")
    if table is not None and not isinstance(table, dict):
        raise AKError(f"profile: [mcp_server] must be a table, got {table!r}",
                      "invalid value(s) in .agentkit/config.toml", "agentkit doctor", code="AK-CONFIG")
    value = table.get("profile", "full") if isinstance(table, dict) else "full"
    if value not in MCP_PROFILES:
        raise AKError(f"profile: [mcp_server] profile must be one of full|core, got {value!r}",
                      "invalid value(s) in .agentkit/config.toml", "agentkit doctor", code="AK-CONFIG")
    return value


def _tool_entries(root: Path) -> list:
    """Full = the 39 entries unchanged; core = resident + directory lines + search/call."""
    return tools_for(_profile(root))


def _profile_error(exc: AKError) -> dict:
    return {"code": "AK-CONFIG", "what": exc.what, "why": exc.why, "next": exc.next}


def _tools_result(entries: list) -> dict:
    # Core entries carry no per-tool outputSchema: it was byte-identical on all 39 full-mode tools
    # (~104 tokens each) and MCP makes outputSchema optional. Results still carry structuredContent
    # with the same ok/data/error/truncated/next envelope.
    return {"resultType": "complete", "tools": entries}


def _core_only_tool(name: str) -> dict | None:
    """The two core-profile entry points. Only add them to the dispatch map in core mode."""
    if name == "agentkit_tool_search":
        return _tool_search_definition()
    if name == "agentkit_call":
        return _agentkit_call_definition()
    return None


def _callable_tools(profile: str) -> dict:
    """Name -> definition map used by tools/call. Full mode is exactly the pre-0.3.0 TOOLS set."""
    tools = {tool["name"]: tool for tool in TOOLS}
    if profile == "core":
        tools.update({name: _core_only_tool(name) for name in CORE_ONLY})
    return tools


def _dispatch(root: Path, name: str, arguments: dict, on_run_start=None, profile: str | None = None) -> dict:
    """The ONE tools/call path: normalization + schema checks + dispatch. Direct calls,
    agentkit_call, and agentkit_call's target all run through here, so validation, permissions and
    errors cannot diverge. Returns {"result": mcp_result} or {"error": (code, message, data?)}."""
    profile = _profile(root) if profile is None else profile
    tool = _callable_tools(profile).get(name)
    if tool is None:
        return {"error": (-32602, f"Unknown tool: {name}")}
    normalized, issues = _normalize_tool_arguments(name, arguments)
    issues += _schema_issues(tool["inputSchema"], normalized)
    if issues:
        return {"error": (-32602, f"Invalid arguments for {name}", {"tool": name, "issues": issues})}
    if name == "agentkit_call":
        return _call_indirect(root, normalized, on_run_start=on_run_start, profile=profile)
    try:
        return {"result": _call_tool(root, name, normalized, on_run_start=on_run_start)}
    except Exception as e:
        return {"error": (-32603, f"Tool dispatch failed: {type(e).__name__}: {e}")}


def _call_indirect(root: Path, arguments: dict, on_run_start=None, profile: str | None = None) -> dict:
    """agentkit_call: unwrap name+arguments, then hand off to the same _dispatch as a direct call.
    Failures surface as the same JSON-RPC error a direct call would produce."""
    name = arguments.get("name")
    if name in CORE_ONLY:
        # The two entry points are not call targets: nesting agentkit_call would recurse without
        # bound, and agentkit_tool_search is unnecessary one step deep.
        return {"error": (-32602, f"Unknown tool: {name}")}
    inner = arguments.get("arguments")
    if inner is None:
        inner = {}
    if not isinstance(inner, dict):
        return {"error": (-32602, f"Invalid arguments for {name}: expected an object")}
    return _dispatch(root, name, inner, on_run_start=on_run_start, profile=profile)


def handle(root: Path, msg: dict, state: dict | None = None, on_run_start=None) -> dict | None:
    state = state or _state()
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    method = msg["method"]
    req_id = msg.get("id")
    params = msg.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _error(req_id, -32602, "Invalid params: expected an object")
    meta = params.get("_meta") or {}
    if not isinstance(meta, dict):
        return _error(req_id, -32602, "Invalid params: _meta must be an object")
    version = str(meta.get("io.modelcontextprotocol/protocolVersion") or "2025-11-25")
    if version not in PROTOCOL_VERSIONS:
        return _error(req_id, -32022, "Unsupported protocol version", {"supported": sorted(PROTOCOL_VERSIONS)})
    if method == "notifications/initialized":
        state["initialized"] = True
        state["version"] = version
        return None
    if method == "notifications/cancelled":
        with state["request_lock"]:
            cancelled = state["active_request"] is not None and params.get("requestId") == state["active_request"]
            if cancelled and state["interrupt_reason"] is None:
                state["interrupt_reason"] = "MCP cancellation"
            reason = state["interrupt_reason"]
        if cancelled:
            process_run.kill_active(reason)
        return None
    if method == "notifications/progress":
        return None
    if method == "exit":
        state["stop"].set()
        return None
    if method == "initialize":
        version = str((params or {}).get("protocolVersion") or version)
        if version not in PROTOCOL_VERSIONS:
            return _error(req_id, -32022, "Unsupported protocol version", {"supported": sorted(PROTOCOL_VERSIONS)})
        state["version"] = version
        resources = {"subscribe": True, "listChanged": True}
        return _result(req_id, {"protocolVersion": version,
                                "capabilities": {"tools": {}, "resources": resources},
                                "serverInfo": SERVER_INFO}, version)
    if method == "ping":
        return _result(req_id, {}, version)
    if method == "tools/list":
        try:
            entries = _tool_entries(root)
        except AKError as e:
            return _error(req_id, -32602, e.what, _profile_error(e))
        return _result(req_id, _tools_result(entries), version)
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            return _error(req_id, -32602, "Invalid params: tool name is required")
        try:
            profile = _profile(root)
        except AKError as e:
            return _error(req_id, -32602, e.what, _profile_error(e))
        if name not in _callable_tools(profile):
            return _error(req_id, -32602, f"Unknown tool: {name}")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error(req_id, -32602, f"Invalid arguments for {name}: expected an object")
        # One dispatch path: direct calls and agentkit_call both go through _dispatch.
        outcome = _dispatch(root, name, arguments, on_run_start=on_run_start, profile=profile)
        if "error" in outcome:
            code, message, *rest = outcome["error"]
            return _error(req_id, code, message, rest[0] if rest else None)
        return _result(req_id, outcome["result"], version)
    if method == "resources/list":
        try:
            items = _resources(root)
            fingerprint = hashlib.sha256(dumps(items).encode("utf-8")).hexdigest()
            page, next_cursor = _page(items, params.get("cursor"), state, fingerprint)
        except ValueError:
            return _error(req_id, -32602, "Invalid params: cursor")
        result = {"resultType": "complete", "resources": page}
        if next_cursor:
            result["nextCursor"] = next_cursor
        return _result(req_id, result, version)
    if method == "resources/templates/list":
        return _result(req_id, {"resultType": "complete", "resourceTemplates": []}, version)
    if method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str):
            return _error(req_id, -32602, "Invalid params: uri is required")
        try:
            return _result(req_id, _read_resource(root, uri), version)
        except (KeyError, AKError):
            return _error(req_id, -32602, f"Unknown resource: {uri}")
        except Exception as e:
            return _error(req_id, -32603, f"Resource read failed: {type(e).__name__}: {e}")
    if method in ("resources/subscribe", "resources/unsubscribe"):
        uri = params.get("uri")
        if not isinstance(uri, str):
            return _error(req_id, -32602, "Invalid params: uri is required")
        if uri not in {item["uri"] for item in _resources(root)}:
            return _error(req_id, -32602, f"Unknown resource: {uri}")
        if method == "resources/subscribe":
            state["subscriptions"].add(uri)
        else:
            state["subscriptions"].discard(uri)
        return _result(req_id, {}, version)
    if method == "shutdown":
        state["stop"].set()
        return _result(req_id, {}, version)
    return _error(req_id, -32601, f"Method not found: {method}")


def serve(root: Path, terminated=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    state = _state()
    write_lock = threading.Lock()
    requests = queue.Queue()
    drain = object()

    def write(message: dict):
        with write_lock:
            sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()

    def interrupt(reason: str):
        state["stop"].set()
        with state["request_lock"]:
            if state["interrupt_reason"] is None:
                state["interrupt_reason"] = reason
            reason = state["interrupt_reason"]
        process_run.kill_active(reason)

    def dispatch(item):
        msg, begun = item
        req_id = msg.get("id") if isinstance(msg, dict) else None
        with state["request_lock"]:
            state["active_request"] = req_id
        begun.set()

        def on_start():
            with state["request_lock"]:
                reason = state["interrupt_reason"]
            if reason:
                process_run.kill_active(reason)

        try:
            response = handle(root, msg, state, on_run_start=on_start)
        except Exception as e:
            response = _error(req_id, -32603, f"Internal error: {type(e).__name__}: {e}")
        finally:
            with state["request_lock"]:
                if state["active_request"] == req_id:
                    state["active_request"] = None
                    state["interrupt_reason"] = None
        if response is not None:
            write(response)

    def work():
        while True:
            try:
                item = requests.get(timeout=0.1)
            except queue.Empty:
                if state["stop"].is_set():
                    return
                continue
            if item is drain or state["stop"].is_set():
                return
            dispatch(item)

    watcher = threading.Thread(target=_watch, args=(root, state, write), daemon=True)
    worker = threading.Thread(target=work, daemon=True)
    watcher.start()
    worker.start()
    graceful_eof = False
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                response = _error(None, -32700, "Parse error")
            else:
                if isinstance(msg, list):
                    response = _error(None, -32600, "Batch requests are not supported")
                elif isinstance(msg, dict) and msg.get("method") in (
                        "notifications/cancelled", "notifications/progress", "exit"):
                    method = msg["method"]
                    try:
                        response = handle(root, msg, state)
                    except Exception as e:
                        response = _error(msg.get("id"), -32603, f"Internal error: {type(e).__name__}: {e}")
                    if method == "exit":
                        interrupt("MCP server exit")
                        if response is not None:
                            write(response)
                        break
                else:
                    begun = threading.Event()
                    requests.put((msg, begun))
                    begun.wait()
                    continue
            if response is not None:
                write(response)
            if state["stop"].is_set():
                break
        requests.put(drain)
        worker.join()
        process_run.kill_active()
        graceful_eof = True
    except KeyboardInterrupt:
        interrupt("SIGINT")
        raise
    finally:
        if not graceful_eof:
            interrupt("SIGTERM" if terminated is not None and terminated.is_set() else "MCP server exit")
            worker.join(timeout=5)
        state["stop"].set()
        watcher.join(timeout=2)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="agentkit-mcp")
    p.add_argument("--root", default=None)
    a = p.parse_args(argv)
    cwd = Path.cwd().resolve()
    root = Path(a.root).resolve() if a.root else (find_git_root(cwd) or cwd)
    terminated = threading.Event()
    previous = None

    def on_sigterm(_signum, _frame):
        if terminated.is_set():
            return
        terminated.set()
        process_run.kill_active("SIGTERM")
        raise SystemExit(143)

    if os.name == "posix" and threading.current_thread() is threading.main_thread():
        previous = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, on_sigterm)
    try:
        try:
            return serve(root, terminated)
        except KeyboardInterrupt:
            return 130
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    raise SystemExit(main())
