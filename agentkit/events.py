# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-03 diagnosability: run ids, stable error codes, append-only JSONL event logs.

- Every CLI command and every task has a run id (tasks use their task id).
- Events go to .agentkit/logs/events.jsonl (commands, shared, keyed by run_id) or
  .agentkit/logs/events-<task id>.jsonl (one file per task). Lines are redacted.
- Error codes are stable API: never rename or reuse one; add new ones at the end.
  docs/errors.md lists them all (a test keeps the two in sync).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Optional

from .redact import redact

# code -> (one-line cause, fix hint)
ERRORS: dict = {
    "AK-USAGE": ("bad command line arguments", "agentkit <command> --help"),
    "AK-SKILL-SEAT": ("skill seat refused for a worker task", "mount one worker/any skill, or enable [pack]"),
    "AK-CHECK-MAIN-REPO": ("acceptance check references the main repo root path",
                           "checks run against the task worktree: use relative paths, not the main repo absolute path"),
    "AK-CONFIG": ("unreadable .agentkit/config.toml or bad config value", "fix the TOML; agentkit doctor"),
    "AK-PATH": ("path missing, outside the repo, a directory, or protected", "check the path with agentkit ls / glob"),
    "AK-READ-BINARY": ("file is binary", "binary files are not read; pick a text file"),
    "AK-READ-SECRET": ("refused to read a secret file (.env, ~/.ssh ...)", "do not read secrets; use --allow-secret-file only if the human asks"),
    "AK-READ-SPEC": ("bad read spec or range", "use file, file:START-END or file#Symbol"),
    "AK-SEARCH-REGEX": ("invalid regular expression", "fix the regex or pass --fixed"),
    "AK-TOOL-EDIT-NOMATCH": ("old text not found (0 matches)", "read the file again; candidates are in data.candidates"),
    "AK-TOOL-EDIT-MULTI": ("old text matches more than once", "add surrounding lines to make it unique, or --all"),
    "AK-TOOL-EDIT-SYNTAX": ("the edit would introduce a syntax error", "fix the new text at the reported line"),
    "AK-TOOL-EDIT-STALE": ("file changed since it was last read", "read the file again, then edit"),
    "AK-TOOL-EDIT-OP": ("bad edit/patch operation (exists, not found, bad JSON, unknown op)", "check the op list and paths"),
    "AK-TOOL-WRITE": ("writing files failed; everything was restored", "check disk space / permissions"),
    "AK-RUN-DENIED": ("command refused by a permission rule (M-22)", "ask the human, or allow it in .agentkit/config.toml [run]"),
    "AK-CHECKPOINT": ("unknown checkpoint or checkpoint failure", "agentkit checkpoint list"),
    "AK-MEMORY": ("unknown memory id, category or anchor", "agentkit memory list"),
    "AK-VERIFY-NOCHECK": ("verify/task has no check command", 'pass --check "<test command>"'),
    "AK-VERIFY-FAIL": ("checks ran and failed", "read the failing check's why/log; fix the code"),
    "AK-VERIFY-INVALID": ("a check command is missing or broken", "fix the check command itself, not the code"),
    "AK-ENV-INVALID": ("a check command exited 126/127 or printed \"command not found\" — environment issue, not a code bug",
                       "install the missing tool or fix the check command; do not blame the worker's code"),
    "AK-VERIFY-SUSPICIOUS": ("checks passed but suspicious changes were found", "inspect the diff on the task branch before merging"),
    "AK-MODEL-NONE": ("no worker model configured (direct mode)", "use the tools directly, or agentkit model add"),
    "AK-MODEL-KEYENV": ("the model's key environment variable is not set", "export the variable named by key_env"),
    "AK-MODEL-AUTH": ("model rejected the key (401/403)", "agentkit model test NAME; check the key"),
    "AK-MODEL-CAPABILITY": ("model or backend lacks a required capability", "choose a capable model/backend or remove the unsupported input"),
    "AK-MODEL-429": ("model rate limit / quota exhausted (429)", "wait for Retry-After or the quota reset, then re-submit"),
    "AK-MODEL-TIMEOUT": ("model did not answer after 2 retries", "check the endpoint / network; re-submit later"),
    "AK-MODEL-NETWORK": ("cannot reach the model endpoint", "check base_url and network; agentkit model test"),
    "AK-MODEL-HTTP": ("model endpoint returned an HTTP error (e.g. 400/404 bad model id)", "check the model id and base_url"),
    "AK-MODEL-BAD-RESPONSE": ("model endpoint did not return an OpenAI chat completion", "check that base_url is OpenAI-compatible"),
    "AK-WORKER-MALFORMED": ("worker produced 3 malformed tool calls in a row", "try a stronger model tier"),
    "AK-WORKER-STUCK": ("worker made no progress (no new diff / same error repeated)", "narrow the goal or use a stronger model"),
    # Stall slice (2026-12-16): rounds passed with no edit to non-test source. Test-only writes
    # do not count; the worker was steered once before the stop.
    "AK-WORKER-NO-CORE-EDIT": ("worker kept working without editing non-test source (tests do not count)",
                               "point the goal at the source file; a test-only attempt cannot fix the task"),
    # Retired: round caps no longer exist (owner directive 2026-12-05). Kept as a tombstone because
    # codes are API and may never be removed or reused.
    "AK-WORKER-ROUNDS": ("retired: round limits were removed; workers stop only as stuck or by budget",
                         "nothing to raise: no round cap exists any more"),
    "AK-WORKER-CRASH": ("the worker loop raised an unexpected exception", "agentkit logs ID --errors; agentkit debug-bundle ID"),
    "AK-BUDGET": ("task stopped: token / USD / time budget exceeded", "raise --budget-* or simplify the task"),
    "AK-TASK-CANCELLED": ("task was cancelled", "re-submit with agentkit task create if needed"),
    "AK-TASK-INTERRUPTED": ("worker process died (crash / kill / reboot)", "agentkit task report ID; re-submit to retry"),
    "AK-TASK-NOGIT": ("dispatch needs a git repo with at least one commit", "git init && git add -A && git commit -m init"),
    "AK-TASK-UNKNOWN": ("unknown or invalid task id", "agentkit task status"),
    "AK-TASK-STATE": ("operation not allowed in the task's current state", "agentkit task status ID"),
    "AK-SELF-ACCEPT": ("a worker process tried to accept or reject a task (AGENTKIT_WORKER_TASK is set)",
                       "ask the manager/human to run agentkit task accept/reject outside the worker"),
    "AK-INTENT-UNKNOWN": ("no intent record with that id/version", "agentkit intake start 'brief'"),
    "AK-INTENT-UNCONFIRMED": ("intent not confirmed by the owner (or not ready: open questions / no restatement)",
                              "answer, agentkit intake restate ID, then the owner runs agentkit intake confirm ID"),
    "AK-INTENT-IMMUTABLE": ("a confirmed intent version is immutable (edit refused or sha256 mismatch)",
                            "make a new version: agentkit intake start --from ID"),
    "AK-TICKETS-CYCLE": ("the tickets graph has a dependency cycle", "make depends_on a DAG"),
    "AK-TICKETS-CONFLICT": ("tickets that may run concurrently write overlapping paths (or declare none)",
                            "add a depends_on edge or split the write sets"),
    "AK-TICKETS-NOCHECK": ("a ticket has no acceptance checks, or a multi-ticket graph has no integration_checks",
                           "give every ticket checks and the graph integration_checks"),
    "AK-ACCEPT-SECRET": ("the task's HMAC acceptance credential does not match this decision",
                         "do not edit task records; re-create the task if its acceptance MAC was tampered with"),
    "AK-MCP-UNKNOWN": ("MCP server name is not in the project [mcp_servers] registry",
                       "add [mcp_servers.NAME] to .agentkit/config.toml, then re-dispatch"),
    "AK-SANDBOX-UNAVAILABLE": ("bubblewrap could not start the isolated worker", "agentkit doctor; use a Linux host that permits the full bubblewrap launch"),
    "AK-TASK-WAITING": ("worker is waiting for a supervisor answer", "agentkit task answer ID 'answer'"),
    "AK-GIT": ("a git command failed", "agentkit doctor"),
    "AK-DISK-FULL": ("not enough free disk space", "agentkit task clean --all"),
    "AK-LOGS-UNKNOWN": ("no events for that run / task id", "ids are in error.run, task ids in task status"),
    "AK-GIT-REDIRECT": ("a task worktree's .git file or commondir no longer matches what create wrote",
                        "do not trust this task: clean it and re-dispatch; the worker may have tampered with its git link"),
    "AK-INTERNAL": ("bug in agentkit (uncaught exception)", "agentkit debug-bundle RUN and attach it to an issue"),
    "AK-MODEL-UNAVAILABLE": ("model endpoint overloaded / server error (500/502/503) after 2 retries", "re-submit later or use another model"),
    "AK-RELEASE": ("release operation failed", "agentkit release plan"),
    "AK-RELEASE-HASH": ("artifact or manifest invalid", "restore or rebuild artifacts"),
    "AK-RUN-INTERRUPTED": ("run/verify interrupted; child process group killed", "retry; raise --timeout if needed"),
    "AK-SCRIPT-DETECT": ("no verification legs detected in the repo (script store --detect)",
                         "write the verification script yourself: agentkit script store NAME --file F --purpose P"),
    "AK-SCRIPT-NAME": ("invalid script name", "lowercase letters, digits, _ or -, up to 48 chars, starting with a letter"),
    "AK-RETRO": ("retro is off ([retro] correct/hypotheses) or the id has no finished task records",
                 "set [retro] correct/hypotheses = true; agentkit task status"),
    "AK-LINT": ("dispatch lint refused the brief ([tasks] lint = \"refuse\")", "add the missing parts named in why"),
    "AK-PLAN": ("plan or slice missing, malformed, or in the wrong state", "agentkit plan show ID"),
    "AK-SCRIPT-UNKNOWN": ("no stored script with that name", "agentkit script list"),
    "AK-SCRIPT-META": ("script registry metadata/source missing or unreadable", "agentkit script show NAME; re-propose it"),
    "AK-SCRIPT-SECRET": ("script looks like it handles credentials", "scripts never touch secrets; remove the reference"),
    "AK-SCRIPT-UNVERIFIED": ("script changed or failed verification since it was stored", "agentkit script verify NAME, then re-store"),
    "AK-SCRIPT-SUSPENDED": ("script is suspended after a production failure", "review it; agentkit script verify NAME / resume"),
    "AK-SCRIPT-FAILED": ("script exited non-zero in production; it was suspended", "agentkit script show NAME to review the failure"),
    "AK-SCRIPT-NOT-GRANTED": ("script was not granted to this task",
                              "grant it at dispatch: agentkit task create ... --script NAME"),
    "AK-SCRIPT-GRANT-MISMATCH": ("script content changed since it was granted to the task",
                                 "re-verify it (agentkit script verify NAME) and dispatch the task again"),
    # C-26 WP1 tools zone + mcp-filter
    "AK-TOOLCAT-HANDSHAKE": ("MCP server did not handshake or answer tools/list",
                             "run the server by hand to see its error; agentkit tools refresh --server NAME"),
    "AK-MCP-TOOL-UNKNOWN": ("tool name is not in the server's catalog tools/list",
                            "agentkit tools list --server NAME (names are case-sensitive)"),
    "AK-MCP-FILTER-DENIED": ("mcp-filter refused a tool the packer did not select for this task",
                             "grant it (--mcp server:tool) or let --mcp-auto select it; agentkit tools export --task ID"),
    "AK-MCP-FILTER-CALL": ("the wrapped MCP server returned an error for a forwarded tool call",
                           "read the MCP error; fix the tool arguments or the server"),
    "AK-TOOL-DEFERRED": ("the builtin worker tried to load a deferred tool the task was not granted",
                         "grant it (--mcp server:tool) or let --mcp-auto select it, then re-dispatch"),
    # C-26 WP6 slice 2: task groups (schema, scheduling, state)
    "AK-GROUP": ("unknown or malformed group id / definition", "agentkit group list"),
    "AK-GROUP-SCHEMA": ("group.json is missing, unreadable or has a malformed field",
                        "fix the file against agentkit manual group create; agentkit group create --file group.json"),
    "AK-GROUP-SIZE": ("a group declares more subtasks than budget.max_tasks allows (max 8)",
                      "split the work into two groups or lower the subtask count"),
    "AK-GROUP-DUPLICATE": ("two subtasks share an id", "give every subtask a unique id"),
    "AK-GROUP-PARENT": ("a subtask depends on an id that is not in the group",
                        "fix 'after' or declare the missing subtask"),
    "AK-GROUP-CYCLE": ("the 'after' edges form a cycle (including a subtask depending on itself)",
                       "break the loop; dependencies must form a DAG"),
    "AK-GROUP-FANIN": ("a subtask declares more than one parent; 0.3.0 allows single-parent dependencies",
                       "wait on one parent and join in a following subtask"),
    "AK-GROUP-BUDGET": ("group budget is invalid (max_parallel/token_budget) or smaller than the group",
                        "fix group.json [budget]; agentkit manual group create"),
    "AK-GROUP-PATHS": ("a write subtask declares no paths, or paths overlap and were auto-serialized",
                       "declare paths per subtask so concurrent writes cannot collide"),
    "AK-GROUP-STATE": ("group state.json is missing, partial or corrupt; scheduling cannot resume",
                       "inspect the file path in why, restore it, or create the group again"),
    # C-26 WP6 slice 4: readonly presets and evidence routing
    "AK-GROUP-PRESET": ("a preset subtask's parent, paths or posture does not fit its role",
                        "see agentkit manual group create; a review follows a write subtask"),
    "AK-GROUP-REVIEW": ("a review subtask is not attached to one write branch, or a branch has two reviews",
                        "point 'after' at exactly one write subtask; 0.3.0 allows one review per branch"),
    # C-26 WP6 slice 5: explore auto-insertion cannot fit
    "AK-GROUP-EXPLORE": ("an inserted explore parent would exceed budget.max_tasks",
                         "split the group, pin 1-3 paths on the subtask, or set [groups] explore_auto=false"),
    "AK-GROUP-RESTART": ("a subtask exhausted its restart cap (RESTART_REQUESTED consumed)",
                         "inspect the subtask's task and logs; re-create the group to retry"),
    # C-26 WP6 decision seat: an advisory recommendation that was recorded, not applied
    "AK-GROUP-DECISION": ("a decision seat recommendation was recorded but not applied (advisory; "
                          "the deterministic rule stands)",
                          "set [decision] explore_recommend_insert=true to let a high-confidence "
                          "recommendation insert an explore; the owner rule is always authoritative"),
    # Post-0.3.0 batch 1 (B): cross-task evidence reuse.
    "AK-EVIDENCE": ("an evidence corpus could not be read, is not a corpus, or has no findings",
                    "agentkit evidence export --group GID (or --task TID)"),
    "AK-EVIDENCE-STALE": ("an evidence corpus cites files that changed in this tree; the import was refused",
                           "re-export from the current tree, or re-run the explore that produced it"),
    # Structural step 2: the single execution gate refused an unsafe or incomplete policy.
    "AK-EXEC-POLICY": ("an execution policy is incomplete or unsafe (no isolation decision, credential in argv, ...)",
                       "fix the spawn site; every policy-bearing spawn is declared in agentkit/executor.py"),
    # Structural step 3: one provenance/trust record for every persistent worker output.
    "AK-PROVENANCE": ("a provenance record or trust transition is illegal or unreadable",
                      "trust is born by the author and moved only by promote/revoke at the acceptance gate"),
    "AK-SCRIPT-PROVISIONAL": ("a worker-authored script is provisional: its origin task was never accepted",
                              "accept the task that wrote it, then re-dispatch / run it"),
    "AK-SCRIPT-UNTRUSTED": ("a stored script has no trusted verification hash outside the worker-writable script directory",
                            "agentkit script verify NAME to record one"),
    "AK-TURN-LIMIT": ("task reached its per-segment --max-rounds checkpoint",
                      "agentkit task resume ID (fresh round budget) or --max-rounds M"),
    # Owner dashboard S1: host-neutral snapshot contract.
    "AK-DASHBOARD": ("a dashboard snapshot could not be built, loaded or verified by the allowlist",
                     "regenerate with agentkit.dashboard_cli; every item needs item_id, state and verified_by"),
}

_RULES = [
    (r"^usage:|needs a value|must be an integer|needs task ids|needs a task id|needs a goal|unknown .*subcommand|bad (model name|tier|category)|takes the NAME", "AK-USAGE"),
    (r"no --check given|edit needs --old", None),  # resolved below by command
    (r"changed since you last read", "AK-TOOL-EDIT-STALE"),
    (r"syntax error in", "AK-TOOL-EDIT-SYNTAX"),
    (r"matches \d+ times", "AK-TOOL-EDIT-MULTI"),
    (r"no match|0 matches|old text not found", "AK-TOOL-EDIT-NOMATCH"),
    (r"write failed", "AK-TOOL-WRITE"),
    (r"empty old text|exists: |destination exists|unknown op|patch input is not JSON|^(replace|create|delete|rename).*not found", "AK-TOOL-EDIT-OP"),
    (r"refused by permission rule|check refused", "AK-RUN-DENIED"),
    (r"^binary file", "AK-READ-BINARY"),
    (r"secret", "AK-READ-SECRET"),
    (r"bad read spec|beyond end of file", "AK-READ-SPEC"),
    (r"bad regex", "AK-SEARCH-REGEX"),
    (r"checkpoint", "AK-CHECKPOINT"),
    (r"memory|anchor not found", "AK-MEMORY"),
    (r"direct mode|no worker model|no model with tier|unknown model", "AK-MODEL-NONE"),
    (r"environment variable .* is not set", "AK-MODEL-KEYENV"),
    (r"model test failed: auth", "AK-MODEL-AUTH"),
    (r"model test failed: rate_limited", "AK-MODEL-429"),
    (r"model test failed: timeout", "AK-MODEL-TIMEOUT"),
    (r"model test failed: network", "AK-MODEL-NETWORK"),
    (r"model test failed: unavailable", "AK-MODEL-UNAVAILABLE"),
    (r"model test failed: bad_response", "AK-MODEL-BAD-RESPONSE"),
    (r"model test failed", "AK-MODEL-HTTP"),
    (r"not a git repository|no commits", "AK-TASK-NOGIT"),
    (r"unknown task|invalid task id", "AK-TASK-UNKNOWN"),
    (r"^task t\w+ is |nothing to clean|worktree is gone", "AK-TASK-STATE"),
    (r"disk almost full", "AK-DISK-FULL"),
    (r"^git ", "AK-GIT"),
    (r"no events for", "AK-LOGS-UNKNOWN"),
    (r"path outside|not found:|is a directory|not a directory|refused: |no paths given", "AK-PATH"),
    (r"config", "AK-CONFIG"),
]


def classify(what: str, cmd: Optional[str] = None) -> str:
    w = what or ""
    if re.search(r"no --check given", w):
        return "AK-VERIFY-NOCHECK"
    if re.search(r"edit needs --old", w):
        return "AK-USAGE"
    for pat, code in _RULES:
        if code and re.search(pat, w, re.I):
            return code
    return "AK-INTERNAL" if w.startswith("internal error") else "AK-USAGE" if cmd is None else _generic(cmd)


def _generic(cmd: str) -> str:
    return {"read": "AK-PATH", "search": "AK-PATH", "ls": "AK-PATH", "glob": "AK-PATH", "edit": "AK-TOOL-EDIT-OP",
            "patch": "AK-TOOL-EDIT-OP", "create": "AK-TOOL-EDIT-OP", "delete": "AK-TOOL-EDIT-OP", "rename": "AK-TOOL-EDIT-OP",
            "run": "AK-RUN-DENIED", "checkpoint": "AK-CHECKPOINT", "memory": "AK-MEMORY", "verify": "AK-VERIFY-INVALID",
            "model": "AK-MODEL-HTTP", "task": "AK-TASK-STATE", "logs": "AK-LOGS-UNKNOWN"}.get(cmd, "AK-USAGE")


def model_code(kind: str) -> str:
    return {"auth": "AK-MODEL-AUTH", "rate_limited": "AK-MODEL-429", "timeout": "AK-MODEL-TIMEOUT",
            "network": "AK-MODEL-NETWORK", "unavailable": "AK-MODEL-UNAVAILABLE", "bad_response": "AK-MODEL-BAD-RESPONSE"}.get(kind, "AK-MODEL-HTTP")


def hint(code: str) -> str:
    return ERRORS.get(code, ("", ""))[1]


def new_run_id() -> str:
    return "r" + time.strftime("%m%d%H%M%S") + secrets.token_hex(2)


RUN_ID_RE = re.compile(r"^(r\d{10}[0-9a-f]{4}|t[0-9a-f]{6,12})$")
MAX_SHARED_BYTES = 5 * 1024 * 1024


def log_path(root: Path, run_id: str) -> Path:
    d = root / ".agentkit" / "logs"
    if run_id.startswith("t"):
        return d / f"events-{run_id}.jsonl"
    return d / "events.jsonl"


class EventLog:
    """Append-only, redacted JSONL. Never raises (logging must not break the tool)."""

    def __init__(self, root: Path, run_id: str, component: str = "cli"):
        self.root, self.run_id, self.component = Path(root), run_id, component
        self.path = log_path(self.root, run_id)

    def emit(self, event: str, step=None, component: Optional[str] = None, duration: Optional[float] = None,
             error_code: Optional[str] = None, **extra) -> None:
        rec = {"ts": round(time.time(), 3), "run_id": self.run_id, "step": step, "component": component or self.component,
               "event": event, "duration": None if duration is None else round(duration, 3), "error_code": error_code}
        rec.update({k: v for k, v in extra.items() if v is not None})
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.name == "events.jsonl" and self.path.exists() and self.path.stat().st_size > MAX_SHARED_BYTES:
                os.replace(self.path, self.path.with_suffix(".jsonl.1"))
            line = json.dumps(redact(rec), ensure_ascii=False, default=str)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def pointer(self) -> str:
        return f"agentkit logs {self.run_id} --errors"


def read_events(root: Path, run_id: str) -> list:
    paths = [log_path(root, run_id)]
    if not run_id.startswith("t"):
        paths.insert(0, paths[0].with_suffix(".jsonl.1"))
    out = []
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if rec.get("run_id") == run_id:
                        out.append(rec)
        except FileNotFoundError:
            pass
    return out
