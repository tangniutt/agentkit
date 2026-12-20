# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Config loading: <repo>/.agentkit/config.toml, then ~/.config/agentkit/config.toml (model only)."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

EXAMPLE = """# .agentkit/config.toml
# Saved-login opt-in belongs in the user config, never this project file:
# ~/.config/agentkit/config.toml -> [security] allow_saved_credentials=true
[output]
budget = 2000          # tokens (~4 chars each)

[run]
timeout = 120          # seconds
allow = []             # regexes; a matching command segment bypasses the built-in deny list
deny = []              # regexes; always refused (wins over allow)

[logs]
retain_days = 7        # .agentkit/logs older than this are deleted automatically (0 = keep forever)

[tasks]
concurrency = 2        # global worker limit
max_handoffs = 2       # model switches per task
snapshot_tokens = 600  # cap of the compact retry snapshot a retried/resumed task gets (0 = off)
zero_change_resumes = 1  # a task that ends with zero file changes and a failing check is auto-resumed once (0 = off)

[worker]
supervisor_enabled = true  # external stall detection: a segment with no growth at 2x its expected time is killed and resumed (max 2)
zero_edit_brake = 25     # zero-edit brake: tool calls without a file edit before one steering reminder (0 = off)
core_edit_steer = 15     # rounds without an edit to non-test source before one steering reminder (0 = off)
core_edit_stop = 25      # rounds without a core edit before a hard stop, error AK-WORKER-NO-CORE-EDIT (0 = off)
test_edit_grace = 5      # a test-file write buys this many extra rounds once, never a permanent exemption (0 = off)
readonly_steer = 8       # consecutive read-only tool calls (Read/Grep/read-only Bash) before one steer (0 = off)
bash_same_file_limit = 3 # Bash reads of one file before the call is blocked and steered to `read` (0 = off)
fold_after = 30          # builtin worker: tool calls before old tool results become one-line stubs (0 = off)
fold_keep_recent = 10    # builtin worker: rounds whose tool results always stay verbatim

[worktree]
link = []              # repo-relative dependency dirs that live only in the main checkout (e.g. ["node_modules"]);
                       # task worktrees and verify's clean copy symlink them in; never counted as worker changes

[workers.codex]
command = ["codex"]    # argv, never a shell string
model = ""             # optional default Codex model id
key_env = ""           # optional dedicated Codex API key variable; never the key itself
sandbox = "workspace-write"  # read-only | workspace-write | danger-full-access
price_in = 0.0         # USD per million input tokens; 0 means cost unknown
price_out = 0.0        # USD per million output tokens; 0 means cost unknown
allow_unsandboxed = false  # test-only escape hatch; keep false in production

[workers.opencode]
command = ["opencode"]  # official CLI; argv, never a shell string
version = "v1"         # v1 | v2; V2 supports signed-out free models with rate limits
model = ""             # optional default in provider/model format (for example opencode/beam-free on V2)
agent = "build"        # primary AgentKit-controlled agent
key_env = ""           # optional dedicated key variable; provider env keys also work
allow_bash = false     # keep false: AgentKit runs acceptance checks independently
allow_account_login = false  # true explicitly binds real OpenCode credential/data directories
cost_known = false     # true only when zero reported cost is confirmed to mean free
price_in = 0.0         # optional fallback USD per million input tokens
price_out = 0.0        # optional fallback USD per million output tokens
allow_unsandboxed = false  # test-only escape hatch; keep false in production

[workers.qoder]
command = ["qodercli"]  # official CLI; uses `qodercli login` or QODER_PERSONAL_ACCESS_TOKEN
model = ""             # optional Qoder model alias or configured custom model id
config_dir = ""        # empty uses a dedicated XDG_CONFIG_HOME/agentkit/qoder directory; set explicitly to reuse another login
key_env = ""           # optional dedicated PAT variable; empty uses normal CLI login/PAT discovery
max_retries = 0        # let AgentKit classify failures and hand off instead of retrying internally
price_in = 0.0         # optional fallback USD per million input tokens
price_out = 0.0        # optional fallback USD per million output tokens
cost_known = false     # true only for confirmed zero-USD models
allow_unsandboxed = false  # test-only escape hatch; keep false in production

[workers.cursor]
command = ["agent"]     # official Cursor CLI; used when transport = "cli"
transport = "cli"      # cli | sdk; sdk requires the optional cursor-sdk package
model = ""             # optional Cursor model id; required when transport = "sdk"
key_env = "CURSOR_API_KEY"
config_dir = ""        # empty uses XDG_CONFIG_HOME/agentkit/cursor; never store credentials here
allow_unsandboxed = false
# CLI stream-json has no token/cost fields; SDK reports usage when the runtime provides it.

[workers.claude_code]
command = ["claude"]   # official Claude Code CLI (or a launcher serving the Anthropic API); argv, never a shell string
model = ""             # optional default Claude Code model id (aliases like sonnet are accepted)
key_env = ""           # optional env var whose value is passed as ANTHROPIC_API_KEY
allowed_tools = "Read,Glob,Grep,Edit,Write,Bash"
price_in = 0.0         # optional fallback USD per million input tokens
price_out = 0.0        # optional fallback USD per million output tokens
cost_known = false     # true only when this CLI's reported cost is confirmed to be authoritative
allow_unsandboxed = false  # test-only escape hatch; keep false in production

[sandbox]
mode = "auto"          # auto | required: fail closed without bubblewrap; policy: explicit no process jail; off: test-only
network = true         # false = no network; ["api.openai.com"] = domain allowlist via isolated proxy

[groups]               # C-26 WP6: resource envelope for parallel group workers (not enforced yet)
reserve_mib = 1843     # memory kept for OS + local gateway + duty officer (~1.8 GiB)
write_worker_mib = 2048
write_worker_cpus = 1.5
write_worker_pids = 256
readonly_mib = 768
readonly_cpus = 0.5
readonly_pids = 128
max_parallel = 2
handover_tokens = 900  # cap of the parent report a group child gets in its resume zone (0 = header only)
# C-26 WP6 slice 5: perform the explore insertion at create; spread subtasks over >=2 HEALTHY
# supplier aliases (health measured from the [usage] gateway ledger; never invented). With no
# aliases listed the default path pins each subtask's declared alias, exactly as before.
explore_auto = true
supplier_aliases = []  # e.g. ["DeepSeek-V4.1-Flash-TR", "DeepSeek-V4.1-Flash"]
alias_window_s = 21600  # health window (6 h) of gateway-measured requests per alias
alias_min_requests = 5  # fewer measured requests -> declared-healthy, and the record says so
alias_min_success = 0.9  # measured success ratio at or above this counts as healthy
restart_cap = 2        # reserve funded restarts per subtask (RESTART_REQUESTED)
# C-26 WP6 slice 5, item 4: reserve split and per-subtask weight shares of the token budget.
budget_reserve_pct = 15.0   # share of budget.token_budget held for restart caps
budget_alarm_pct = 80.0     # crossing this records an ALARM event; never a stop
weight_explore = 0.5        # readonly helpers: explore/review/readonly share
weight_write = 1.0
weight_multifile = 1.5      # a write touching more than weight_multifile_paths paths
weight_multifile_paths = 3
scratchpad_tokens = 800     # cap of the group known-findings scratchpad fed to dispatches (0 = off)

[codeintel]
backend = "auto"        # auto | builtin | xerj
xerj_path = ""          # optional absolute path; otherwise PATH
url = "http://127.0.0.1:9200"
prefix = "ax"
api_key_env = "XERJ_API_KEY"
worker_tools = false    # expose code_search/code_defs to the built-in worker

[codeintel.lsp.python]  # optional semantic references; no third-party code is bundled
command = ["pylsp"]
args = []
timeout = 30
# Credential-like environment variables are not inherited by the server.

[compress]             # C-08 context compression
enabled = true         # master switch
run_filters = true     # command-aware filters for `run` output (raw: agentkit logs RUN --raw)
dedup = true           # worker: identical tool results -> same_as_turn reference
aging = true           # worker: tool results older than the last 2 turns -> one-line summaries
age_min_chars = 4000   # age in batches of at least this much old text (keeps the cached prefix stable longer)
style = "auto"         # worker terse-style note: auto (big repo -> in the prompt from round 1; else appended
                       # once when the transcript grows) | terse (always) | normal (never)
style_min_files = 40   # auto: tracked files that count as a big repo
style_after_chars = 4000  # auto: transcript size (beyond system + task) that triggers the appended note

[language]             # C-23: conversation follows the user; records and briefs are English
chat = "auto"          # auto = the user's language; or a tag like "en", "zh"
brief = "en"           # language of the final instruction and worker notes
records = "en"         # language of model-written records (memory, decisions, pages, plans, proposals)

[mcp_server]           # C-26 WP3 (0.3.0): manager-side schema budget
profile = "full"       # full | core; core keeps ~10 common tools resident and lists the rest in one line each

[usage]                # C-26 WP0: per-task usage read from the local gateway log (read-only)
enabled = false        # true only when gateway_db points at the new-api SQLite file
gateway_db = ""        # absolute path to the new-api database; never a key

# C-26 WP6 decision seats: optional structured decision questions (probability per option).
# OFF BY DEFAULT. Disabled or absent = every seat keeps today's behaviour, byte-for-byte.
#
# FREE-TIER DATA WARNING: a free tier may use submitted content to improve the provider's
# products. Point this ONLY at PUBLIC project content. Never send private repository content,
# credentials, customer data or anything under NDA to a free-tier decision endpoint.
#
# The seat is advisory: it may record, escalate or (with an explicit opt-in below) RECOMMEND.
# It never accepts a task, never overrides the deterministic owner rules, never blocks a job.
# The reference configuration is a Gemini Decision 1 endpoint; any endpoint with the same
# request shape works (`{"model", "input": [{"type": "text", "text"}], "questions": ...}`).
[decision]
enabled = false        # master switch; false = byte-identical behaviour everywhere
endpoint = ""          # e.g. "https://generativelanguage.googleapis.com/v1beta/decisions"
model = ""             # e.g. "gemini-decision-1"; must be set for the seat to answer
key_env = ""           # the ENV VAR NAME holding the key; never the key itself
timeout_s = 30.0
confidence_threshold = 0.8   # below this a seat escalates to the existing path, never acts
explore_recommend_insert = false  # true = a high-confidence recommendation may INSERT an explore
tool_rank_apply = false       # true = a high-confidence ranking may reorder within the candidate set
"""


# Project-level registry of named MCP servers. A task grant names one of these by name;
# the raw argv (and any credential values) never enter the task record.
MCP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MCP_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# C-23: "auto" (follow the user) or a short BCP-47-style tag ("en", "zh", "pt-BR").
_LANG_TAG_RE = re.compile(r"^(auto|[a-z]{2,3}(-[A-Za-z0-9]{2,8})*)$")

# C-26 WP3: manager-side MCP schema profiles. "full" exposes all 39 tools with full schemas (the
# pre-0.3.0 behavior); "core" keeps a resident set and defers the rest to agentkit_tool_search.
MCP_PROFILES = ("full", "core")


def mcp_servers(cfg: dict) -> dict:
    table = (cfg or {}).get("mcp_servers")
    return table if isinstance(table, dict) else {}


def _mcp_argv(entry: dict) -> list[str] | None:
    command = entry.get("command")
    if isinstance(command, str):
        argv = [command]
    elif isinstance(command, list):
        argv = command
    else:
        return None
    if not argv or any(not isinstance(x, str) or not x.strip() for x in argv):
        return None
    return [x for x in argv]


def mcp_server_problem(name: str, entry) -> str | None:
    """One descriptive problem for a [mcp_servers.<name>] entry, or None when it is valid."""
    if not MCP_NAME_RE.match(str(name)):
        return f"[mcp_servers.{name}] name must match {MCP_NAME_RE.pattern}"
    if not isinstance(entry, dict):
        return f"[mcp_servers.{name}] must be a table (command/args/env), got {entry!r}"
    if _mcp_argv(entry) is None:
        return f"[mcp_servers.{name}] command must be a non-empty string or argv list of strings"
    args = entry.get("args", [])
    if not isinstance(args, list) or any(not isinstance(x, str) for x in args):
        return f"[mcp_servers.{name}] args must be a list of strings, got {args!r}"
    env = entry.get("env", [])
    if isinstance(env, dict):
        return (f"[mcp_servers.{name}] env must list environment variable NAMES only, "
                "never values; declare e.g. env = [\"BLENDER_TOKEN\"]")
    if not isinstance(env, list) or any(not isinstance(x, str) or not MCP_ENV_RE.match(x) for x in env):
        return f"[mcp_servers.{name}] env must be a list of environment variable names, got {env!r}"
    return None


def mcp_registry_problems(cfg: dict) -> list[str]:
    table = (cfg or {}).get("mcp_servers")
    if table is None:
        return []
    if not isinstance(table, dict):
        return [f"[mcp_servers] must be a table of named servers, got {table!r}"]
    problems = []
    for name in sorted(table):
        problem = mcp_server_problem(name, table[name])
        if problem:
            problems.append(problem)
    return problems


def mcp_server_spec(cfg: dict, name: str) -> dict | None:
    """Normalized {command: [argv...], args: [...], env: [NAMES]} for a registered server."""
    table = mcp_servers(cfg)
    if name not in table:
        return None
    problem = mcp_server_problem(name, table[name])
    if problem:
        raise ValueError(problem)
    entry = table[name]
    return {"command": _mcp_argv(entry), "args": list(entry.get("args") or []),
            "env": list(entry.get("env") or [])}


_RULES = {
    "output": {"budget": ("positive_int", "a positive integer")},
    "run": {"timeout": ("positive_number", "a positive number"),
            "allow": ("regex_list", "a list of strings"),
            "deny": ("regex_list", "a list of strings")},
    "logs": {"retain_days": ("nonnegative_number", "a number >= 0")},
    "tasks": {"lint": ("lint_mode", '"warn", "refuse" or "off"'), "lint_goal_tokens": ("positive_int", "an integer >= 1"),
              # Brief contract lint: warnings only; "off" silences the LINT-CONTRACT family.
              "contract_lint": ("contract_lint_mode", '"warn" or "off"'),
              "concurrency": ("positive_int", "an integer >= 1"),
              "max_handoffs": ("nonnegative_int", "an integer >= 0"),
              # Post-0.3.0 batch 1: cap of the compact retry snapshot; 0 disables it entirely.
              "snapshot_tokens": ("nonnegative_int", "an integer >= 0"),
              # Zero-change self-exit guard: automatic resumes after a run that changed no file
              # and failed its check; 0 disables it (the cap is structural, never a loop).
              "zero_change_resumes": ("nonnegative_int", "an integer >= 0"),
              "min_free_mb": ("nonnegative_int", "an integer >= 0"),
              # Upgrade queue item 5, both off by default: TDD red/green evidence on verify, and
              # the handoff/v2 normaliser at the report/snapshot producers.
              "tdd_evidence": ("bool", "a boolean"),
              "handoff_v2": ("bool", "a boolean")},
    "worker": {"supervisor_enabled": ("bool", "a boolean"),
               # One-pipeline zero-edit brake: tool calls without a file edit before the single
               # steering reminder; 0 disables it (the token-burn no-progress guard is untouched).
               "zero_edit_brake": ("nonnegative_int", "an integer >= 0"),
               # Stall slice (2026-12-16): core-edit + read-only loop brakes. Every threshold is
               # a count; 0 disables that brake. They key on the ABSENCE of core progress, so a
               # worker editing non-test source is never stopped by them.
               "core_edit_steer": ("nonnegative_int", "an integer >= 0"),
               "core_edit_stop": ("nonnegative_int", "an integer >= 0"),
               "test_edit_grace": ("nonnegative_int", "an integer >= 0"),
               "readonly_steer": ("nonnegative_int", "an integer >= 0"),
               "bash_same_file_limit": ("nonnegative_int", "an integer >= 0"),
               # History folding for long builtin worker runs: 0 disables it.
               "fold_after": ("nonnegative_int", "an integer >= 0"),
               "fold_keep_recent": ("nonnegative_int", "an integer >= 0")},
    "worktree": {"link": ("regex_list", "a list of strings")},
    "sandbox": {"mode": ("sandbox_mode", "one of auto|required|policy|off"),
                "network": ("network", 'a boolean, "true"/"false", or a list of strings')},
    # C-26 WP6: resource envelope for parallel group workers. Validation only; enforcement
    # lands with group core, so a config without [groups] keeps behaving exactly as before.
    "groups": {"reserve_mib": ("nonnegative_int", "an integer >= 0"),
               "write_worker_mib": ("positive_int", "a positive integer"),
               "write_worker_cpus": ("positive_number", "a positive number"),
               "write_worker_pids": ("positive_int", "a positive integer"),
               "readonly_mib": ("positive_int", "a positive integer"),
               "readonly_cpus": ("positive_number", "a positive number"),
               "readonly_pids": ("positive_int", "a positive integer"),
               "max_parallel": ("positive_int", "an integer >= 1"),
               # C-26 WP6 slice 3: cap of the parent-handover section in a child's resume zone.
               "handover_tokens": ("nonnegative_int", "an integer >= 0"),
               # C-26 WP6 slice 4: routed evidence-pack cap and the explore trigger's path limit.
               "evidence_tokens": ("nonnegative_int", "an integer >= 0"),
               "explore_path_limit": ("nonnegative_int", "an integer >= 0"),
               # C-26 WP6 slice 5: auto-insert an explore parent at create, supplier alias
               # spreading (round-robin only with >=2 healthy aliases) and restart caps.
               "explore_auto": ("bool", "a boolean"),
               "supplier_aliases": ("str_list", "a list of non-empty strings"),
               "alias_window_s": ("positive_int", "a positive integer"),
               "alias_min_requests": ("nonnegative_int", "an integer >= 0"),
               "alias_min_success": ("nonnegative_number", "a number >= 0"),
               "restart_cap": ("nonnegative_int", "an integer >= 0"),
               # C-26 WP6 slice 5, item 4: group token reserve and per-subtask weight shares.
               "budget_reserve_pct": ("nonnegative_number", "a number >= 0"),
               "budget_alarm_pct": ("nonnegative_number", "a number >= 0"),
               "weight_explore": ("nonnegative_number", "a number >= 0"),
               "weight_write": ("nonnegative_number", "a number >= 0"),
               "weight_multifile": ("nonnegative_number", "a number >= 0"),
               "weight_multifile_paths": ("nonnegative_int", "an integer >= 0"),
               # Post-0.3.0 batch 1: cap of the group known-findings scratchpad (0 = off).
               "scratchpad_tokens": ("nonnegative_int", "an integer >= 0")},
    "pack": {"enabled": ("bool", "a boolean"), "skill_sections": ("bool", "a boolean"),
             **{f"{z}_tokens": ("nonnegative_int", "an integer >= 0")
                for z in ("project", "code", "skills", "docs", "decisions", "procedures", "memory", "resume", "tools")},
             "reminder_rounds": ("int_list", "a list of positive integers"),
             # Task-ranked code zone: opt-in via code_tokens > 0; top_k is a hard result count.
             "code_top_k": ("nonnegative_int", "an integer >= 0"),
             # C-26 WP1 tools zone: top_k / defer threshold are counts, the override table is a list.
             "tools_top_k": ("nonnegative_int", "an integer >= 0"),
             "tools_min_score": ("nonnegative_number", "a number >= 0"),
             "tools_defer_threshold": ("nonnegative_int", "an integer >= 0"),
             "tools_native_keep": ("str_list", "a list of strings"),
             "tools_deferred": ("bool", "a boolean"),
             # C-26 WP4: room held for must-inject content inside the decisions zone budget.
             "must_tokens": ("nonnegative_int", "an integer >= 0"),
             # te44129: memory-zone relevance floor on the recall RRF score scale; 0 disables it.
             "memory_floor": ("nonnegative_number", "a number >= 0"),
             # 0.3.21: the same floor for the procedures zone; 0 disables it.
             "procedures_floor": ("nonnegative_number", "a number >= 0"),
             # Pack portability: a JSON snapshot (`agentkit memory export`) an off-host pack reads
             # its memory entries from when the local store is absent or empty.
             "memory_snapshot": ("string", "a string (path to a memory snapshot JSON file)")},
    "compress": {"enabled": ("bool", "a boolean"),
                 "run_filters": ("bool", "a boolean"),
                 "dedup": ("bool", "a boolean"),
                 "aging": ("bool", "a boolean"),
                 "style": ("style", "one of auto|terse|normal"),
                 "age_min_chars": ("nonnegative_int", "an integer >= 0"),
                 "style_min_files": ("nonnegative_int", "an integer >= 0"),
                 "style_after_chars": ("nonnegative_int", "an integer >= 0")},
    # 0.3.24: recall noise demotion. "on" scales an entry's fused score by the IDF of the query
    # terms it matches (an entry matching only ubiquitous terms sinks below a specific one);
    # "off" (the default -- the box-store measurement did not shrink the noise set) keeps plain RRF.
    "memory": {"idf_demotion": ("on_off", '"on" or "off"')},
    # C-23: chat follows the user; briefs and model-written records are English unless overridden.
    "language": {"chat": ("language_tag", '"auto" or a language tag such as "en", "zh"'),
                 "brief": ("language_tag", 'a language tag such as "en" or "zh"'),
                 "records": ("language_tag", 'a language tag such as "en" or "zh"')},
    # C-26 WP3: manager-side MCP server schema profile. "full" is the pre-0.3.0 behavior.
    "mcp_server": {"profile": ("mcp_profile", 'one of full|core')},
    # Upgrade queue item 1: five-tier brief routing, record-only, off by default. Only the switch is
    # validated here; [routing] profiles (model routing for goals) keeps its own checks.
    "routing": {"enabled": ("bool", "a boolean")},
    # Upgrade queue item 6, both off: guard-task drafts for repeat error classes; retro hypotheses.
    "retro": {"correct": ("bool", "a boolean"), "hypotheses": ("bool", "a boolean")},
    # Upgrade queue item 3: intake chain + immutable intent records, off by default.
    "intake": {"enabled": ("bool", "a boolean"), "strong_model": ("string", "a string (a model alias)"),
               "skip_tiers": ("tier_list", "a list of direct|investigate|clarify|plan|design"),
               # Queue item 4: to-spec / to-tickets, off by default; spec_tiers = complexity trigger.
               "spec": ("bool", "a boolean"),
               "spec_tiers": ("tier_list", "a list of direct|investigate|clarify|plan|design")},
    # Upgrade queue item 2: SKILL.md seat metadata, off by default. worker_tokens is the effective
    # skills-zone budget of a worker pack (200-400); [pack] skills_tokens stays the hard ceiling.
    "skills": {"enforce_seats": ("bool", "a boolean"),
               "worker_tokens": ("worker_skill_tokens", "an integer between 200 and 400")},
    # C-26 WP0: per-task gateway accounting. Off by default; the DB is opened read-only, never created.
    "usage": {"enabled": ("bool", "a boolean"),
              "gateway_db": ("string", "a string (path to the new-api SQLite database)")},
    # C-26 WP6 decision seats: optional, off by default. key_env is a NAME, never a value;
    # the free-tier data warning lives beside the table (this module's EXAMPLE and the docs).
    "decision": {"enabled": ("bool", "a boolean"),
                 "endpoint": ("string", "a string (the decision endpoint URL)"),
                 "model": ("string", "a string (the decision model id)"),
                 "key_env": ("env_name", "an environment variable NAME such as DECISION_API_KEY, "
                             "never a key value"),
                 "auth_header": ("string", "a string (the request header that carries the key)"),
                 "auth_scheme": ("string", 'a string (the auth scheme, e.g. "Bearer")'),
                 "timeout_s": ("positive_number", "a positive number"),
                 "confidence_threshold": ("threshold", "a number between 0 and 1"),
                 "explore_recommend_insert": ("bool", "a boolean"),
                 "tool_rank_apply": ("bool", "a boolean")},
}

# C-23 defaults: no fixed conversation language, English final instructions and records.
LANGUAGE_DEFAULTS = {"chat": "auto", "brief": "en", "records": "en"}

# 0.3.36 config-defaults audit: the [groups] keys whose validator accepts 0. They must also
# accept an explicit 0 in group_settings; a hard-coded allow-list silently replaced e.g.
# ``restart_cap = 0`` / ``weight_write = 0`` with the non-zero default, so an explicit value
# never won. Derived from _RULES so the validator and the reader cannot drift apart again.
GROUP_ZERO_KEYS = frozenset(
    key for key, (kind, _) in _RULES["groups"].items()
    if kind in ("nonnegative_int", "nonnegative_number"))


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid(kind: str, value) -> bool:
    if kind == "lint_mode":
        return value in ("warn", "refuse", "off")
    if kind == "contract_lint_mode":
        return value in ("warn", "off")
    if kind == "int_list":
        return isinstance(value, list) and all(_is_int(v) and v > 0 for v in value)
    if kind == "str_list":
        return isinstance(value, list) and all(isinstance(v, str) and v for v in value)
    if kind in ("positive_int", "nonnegative_int"):
        return _is_int(value) and (value > 0 if kind == "positive_int" else value >= 0)
    if kind in ("positive_number", "nonnegative_number"):
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and (value > 0 if kind == "positive_number" else value >= 0))
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "worker_skill_tokens":
        return _is_int(value) and 200 <= value <= 400
    if kind == "sandbox_mode":
        return isinstance(value, str) and value.lower() in ("auto", "required", "policy", "off")
    if kind == "network":
        return (isinstance(value, bool)
                or (isinstance(value, str) and value.lower() in ("true", "false"))
                or (isinstance(value, list) and all(isinstance(item, str) for item in value)))
    if kind == "style":
        return isinstance(value, str) and value in ("auto", "terse", "normal")
    if kind == "on_off":
        return isinstance(value, str) and value in ("on", "off")
    if kind == "language_tag":
        return isinstance(value, str) and bool(_LANG_TAG_RE.match(value))
    if kind == "mcp_profile":
        return isinstance(value, str) and value in MCP_PROFILES
    if kind == "threshold":
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and 0.0 <= float(value) <= 1.0)
    if kind == "env_name":
        # A config carries the NAME of the variable; a value here is a leaked credential. An empty
        # string is the documented "no key configured" default.
        return value == "" or (isinstance(value, str) and bool(MCP_ENV_RE.match(value)))
    if kind == "string":
        return isinstance(value, str)
    if kind == "tier_list":
        from .tiers import TIERS

        return isinstance(value, list) and all(isinstance(v, str) and v in TIERS for v in value)
    return False


def config_problems(cfg: dict) -> list[str]:
    problems = []
    for table, rules in _RULES.items():
        if table not in cfg:
            continue
        values = cfg[table]
        if not isinstance(values, dict):
            problems.append(f"[{table}] must be a table, got {values!r}")
            continue
        for key, (kind, expected) in rules.items():
            if key not in values:
                continue
            value = values[key]
            if kind == "regex_list":
                if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                    problems.append(f"[{table}] {key} must be a list of strings, got {value!r}")
                    continue
                for index, pattern in enumerate(value):
                    try:
                        re.compile(pattern)
                    except re.error as e:
                        problems.append(f"[{table}] {key}[{index}] must be a valid regex, got {pattern!r} ({e})")
                continue
            if not _valid(kind, value):
                problems.append(f"[{table}] {key} must be {expected}, got {value!r}")
    problems.extend(mcp_registry_problems(cfg))
    return problems


def _read(p: Path) -> dict:
    try:
        with open(p, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:  # malformed config: surface it but do not crash
        return {"_error": f"{p}: {e}"}


def user_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "agentkit" / "config.toml"


def load_user_config() -> dict:
    return _read(user_config_path())


def config_error(cfg: dict) -> str | None:
    error = cfg.get("_error")
    return str(error) if error else None


def load_config(root: Path) -> dict:
    cfg = _read(root / ".agentkit" / "config.toml")
    project_error = config_error(cfg)
    errors = [project_error] if project_error else []
    snapshot = os.environ.get("AGENTKIT_USER_CONFIG_SNAPSHOT")
    if snapshot is not None:
        try:
            user = json.loads(snapshot)
        except (ValueError, RecursionError) as e:
            user = {}
            errors.append(f"AGENTKIT_USER_CONFIG_SNAPSHOT: {e}")
        else:
            if not isinstance(user, dict):
                user = {}
                errors.append("AGENTKIT_USER_CONFIG_SNAPSHOT: expected a JSON object")
    else:
        user = load_user_config()
    user_error = config_error(user)
    if user_error:
        errors.append(user_error)
    if errors:
        cfg["_error"] = "; ".join(errors)
    project_models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    for k in ("model", "models"):
        if k in user and k not in cfg:
            cfg[k] = user[k]
    user_models = user.get("models") if isinstance(user.get("models"), dict) else {}
    if user_models or project_models:
        cfg["models"] = {**user_models, **project_models}
    cfg["_model_scopes"] = {name: "project" for name in project_models}
    for name in user_models:
        cfg["_model_scopes"].setdefault(name, "global")
    security = user.get("security")
    cfg["_user_security"] = security if isinstance(security, dict) else {}
    return cfg


def language_settings(cfg: dict) -> dict:
    """C-23 language policy in effect: chat (conversation), brief (final instruction), records.

    Invalid or missing values fall back to the defaults so diagnostics never crash;
    validation still reports them through :func:`config_problems`.
    """
    raw = (cfg or {}).get("language")
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for key, default in LANGUAGE_DEFAULTS.items():
        value = raw.get(key)
        out[key] = value if isinstance(value, str) and _LANG_TAG_RE.match(value) else default
    return out


def language_directive(cfg: dict) -> str:
    """The rules-zone line for C-23 rules 1/2/4/5, compressed to one deterministic sentence."""
    lang = language_settings(cfg)
    brief = "English" if lang["brief"] == "en" else lang["brief"]
    records = "English" if lang["records"] == "en" else lang["records"]
    return (f"Language: chat in the user's language (chat={lang['chat']}); final instruction and notes "
            f"in {brief} (brief={lang['brief']}); records in {records} (records={lang['records']}); "
            "never translate user text, code, errors, paths or quoted names.")


def saved_credentials_allowed(cfg: dict) -> bool:
    security = cfg.get("_user_security")
    return isinstance(security, dict) and security.get("allow_saved_credentials") is True


def model_configured(cfg: dict) -> bool:
    if cfg.get("models"):
        return True
    m = cfg.get("model") or {}
    return bool(m.get("base_url") or m.get("name") or os.environ.get("AGENTKIT_MODEL"))


# C-26 WP0: gateway usage accounting is opt-in; an invalid value falls back to disabled.
USAGE_DEFAULTS = {"enabled": False, "gateway_db": ""}


def usage_settings(cfg: dict) -> dict:
    """[usage] in effect: presence + read-only path of the gateway log. Never reads the file."""
    raw = (cfg or {}).get("usage")
    raw = raw if isinstance(raw, dict) else {}
    enabled, path = raw.get("enabled"), raw.get("gateway_db")
    return {"enabled": enabled is True,
            "gateway_db": path if isinstance(path, str) else USAGE_DEFAULTS["gateway_db"]}


# C-26 WP6: parallel-group resource envelope. Version 0.3.0 defaults: about 1.8 GiB
# reserved for OS + local gateway + duty officer, then one write and one readonly worker
# at the concurrency limit. Pure defaults; nothing is enforced until group core lands.
GROUP_DEFAULTS = {
    "handover_tokens": 900,
    # C-26 WP6 slice 4: cap of a routed evidence pack in a child's resume zone, and the
    # owner-approved explore trigger ("no evidence, paths empty or more than this many").
    "evidence_tokens": 600,
    "explore_path_limit": 3,
    # C-26 WP6 slice 5: perform the explore insertion at create (owner rule; switchable off),
    # supplier spreading only with >=2 healthy aliases, and the restart cap drawn from reserve.
    "explore_auto": True,
    "supplier_aliases": [],
    "alias_window_s": 6 * 3600,
    "alias_min_requests": 5,
    "alias_min_success": 0.9,
    "restart_cap": 2,
    # C-26 WP6 slice 5, item 4: the group token budget splits this share into RESERVE (restart
    # caps draw from it); per-subtask caps come from weight shares of the non-reserve pool.
    "budget_reserve_pct": 15.0,
    "budget_alarm_pct": 80.0,
    "weight_explore": 0.5,
    "weight_write": 1.0,
    "weight_multifile": 1.5,
    "weight_multifile_paths": 3,
    # Post-0.3.0 batch 1: the group known-findings scratchpad, bounded like every other zone.
    # 0 disables it and restores byte-identical behaviour (no scratchpad.json is written).
    "scratchpad_tokens": 800,
    "reserve_mib": 1843,
    "write_worker_mib": 2048,
    "write_worker_cpus": 1.5,
    "write_worker_pids": 256,
    "readonly_mib": 768,
    "readonly_cpus": 0.5,
    "readonly_pids": 128,
    "max_parallel": 2,
}


def group_settings(cfg: dict) -> dict:
    """[groups] in effect: defaults, overridden by valid values. Invalid values keep the default
    (validation still reports them through config_problems) so diagnostics never crash."""
    raw = (cfg or {}).get("groups")
    raw = raw if isinstance(raw, dict) else {}
    out = dict(GROUP_DEFAULTS)
    for key, default in GROUP_DEFAULTS.items():
        value = raw.get(key)
        if isinstance(default, bool):
            if isinstance(value, bool):
                out[key] = value
            continue
        if isinstance(default, str):
            if isinstance(value, str) and value.strip():
                out[key] = value.strip()
            continue
        if isinstance(default, list):
            # C-26 WP6 slice 5: supplier aliases are names; an empty or malformed list keeps []
            # so the default path (pin each subtask's declared alias, or no alias at all) holds.
            if isinstance(value, list) and all(isinstance(x, str) and x.strip() for x in value):
                out[key] = [x.strip() for x in value]
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value > 0 or (key in GROUP_ZERO_KEYS and value == 0):
            out[key] = value
    return out


def repo_config_path(root: Path) -> Path:
    return root / ".agentkit" / "config.toml"


TASK_DEFAULTS = {"snapshot_tokens": 600, "zero_change_resumes": 1}


def task_settings(cfg: dict) -> dict:
    """[tasks] in effect: the retry-snapshot cap (default 600; 0 disables the feature) and the
    zero-change resume cap (default 1; 0 disables the auto-resume)."""
    raw = (cfg or {}).get("tasks")
    raw = raw if isinstance(raw, dict) else {}
    out = dict(TASK_DEFAULTS)
    value = raw.get("snapshot_tokens")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        out["snapshot_tokens"] = value
    cap = raw.get("zero_change_resumes")
    if isinstance(cap, int) and not isinstance(cap, bool) and cap >= 0:
        out["zero_change_resumes"] = cap
    return out


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def _set_table_path(p: Path, header: str, values: dict) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = p.read_text().splitlines() if p.exists() else []
    out, skip = [], False
    for ln in lines:
        st = ln.strip()
        if st.startswith("[") and not st.startswith("[["):
            skip = st == f"[{header}]"
            if skip:
                continue
        elif st.startswith("[["):
            skip = False
        if not skip:
            out.append(ln)
    while out and not out[-1].strip():
        out.pop()
    if values is not None:
        if out:
            out.append("")
        out.append(f"[{header}]")
        out += [f"{k} = {_toml_value(v)}" for k, v in values.items() if v is not None]
    p.write_text("\n".join(out) + "\n")
    return p


def set_table(root: Path, header: str, values: dict) -> Path:
    """Replace (or append) one `[header]` table in the repo config, keeping everything else verbatim."""
    return _set_table_path(repo_config_path(root), header, values)


def set_user_table(header: str, values: dict) -> Path:
    return _set_table_path(user_config_path(), header, values)
