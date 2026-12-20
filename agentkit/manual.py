# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-09 operating manual for the supervising AI (the "AI 管家" that drives AgentKit).

Generated from the real CLI: the command tree, every argument's type / default / help and the
purpose of top-level commands come from `cli.build_parser()`; error causes and fixes come from the
`events.ERRORS` registry (= docs/errors.md). Only what argparse cannot know lives in SPEC below
(output keys, error codes, side effects, one example). tests/test_manual.py fails when a command has
no SPEC entry, an example does not parse, or a code is not in the registry.

    agentkit manual                 overview + one-line index (fits the default 2000-token budget)
    agentkit manual task create     full detail for one command (or a group: agentkit manual task)
    agentkit manual --all           everything as JSON
    agentkit manual --format md     the same, as Markdown (docs/agent-manual.md is this output)
"""

from __future__ import annotations

import argparse
import shlex
from typing import Optional

from .core import AKError, CHARS_PER_TOKEN, Result, dumps

HIDDEN = {"_task-run", "script-mcp"}

# side-effect tags (legend in the manual)
FX = {
    "ro": "read-only",
    "repo": "changes repo files; checkpointed",
    "state": "writes .agentkit/ only",
    "exec": "runs shell commands",
    "tokens": "calls a model (tokens/USD)",
    "destructive": "deletes, no checkpoint",
    "net": "network access",
}

# what argparse cannot know: output keys, error codes, side effects, example
SPEC: dict = {
    "read": {"do": "file | file:A-B | file#Sym", "out": "path,lines[a,b],total_lines,sha,content", "err": ["AK-PATH", "AK-READ-BINARY", "AK-READ-SECRET", "AK-READ-SPEC"],
             "fx": ["ro"], "ex": "agentkit read src/app.py:40-80"},
    "search": {"do": "regex/keyword search", "out": "pattern,engine,total,offset,matches", "err": ["AK-PATH", "AK-SEARCH-REGEX"],
               "fx": ["ro"], "ex": "agentkit search 'def add'"},
    "ls": {"do": "list dir", "out": "dir,total,offset,entries", "err": ["AK-PATH"], "fx": ["ro"], "ex": "agentkit ls src -r"},
    "glob": {"do": "find files by glob", "out": "pattern,total,offset,paths", "err": ["AK-PATH"], "fx": ["ro"], "ex": "agentkit glob '**/*.py'"},
    "repo_map": {"out": "files,langs,engine,dirs,symbols{path:[defs]}", "err": ["AK-PATH"], "fx": ["ro"],
                 "ex": "agentkit repo_map"},
    "edit": {"out": "checkpoint,files[{path,action,sha}],undo|dry_run",
             "err": ["AK-PATH", "AK-TOOL-EDIT-NOMATCH", "AK-TOOL-EDIT-MULTI", "AK-TOOL-EDIT-SYNTAX", "AK-TOOL-EDIT-STALE", "AK-TOOL-EDIT-OP"],
             "fx": ["repo"], "ex": "agentkit edit a.py --old x --new y"},
    "patch": {"do": "atomic multi-file ops", "out": "checkpoint,files[path,action,sha],undo",
              "err": ["AK-TOOL-EDIT-OP", "AK-TOOL-EDIT-NOMATCH", "AK-TOOL-EDIT-MULTI", "AK-TOOL-EDIT-SYNTAX", "AK-TOOL-WRITE"],
              "fx": ["repo"], "ex": "agentkit patch --file o.json"},
    "create": {"out": "checkpoint,files[path,action,sha],undo", "err": ["AK-PATH", "AK-TOOL-EDIT-OP", "AK-TOOL-EDIT-SYNTAX", "AK-TOOL-WRITE"],
               "fx": ["repo"], "ex": "agentkit create notes.txt 'hello'"},
    "delete": {"out": "checkpoint,files[{path,action}],undo", "err": ["AK-PATH", "AK-TOOL-EDIT-OP"], "fx": ["repo"],
               "ex": "agentkit delete old.py"},
    "rename": {"do": "rename/move file", "out": "checkpoint,files[{path,action}],undo", "err": ["AK-PATH", "AK-TOOL-EDIT-OP"], "fx": ["repo"],
               "ex": "agentkit rename a.py b.py"},
    "run": {"do": "shell cmd, filtered", "out": "exit_code,timed_out,stdout_tail,stderr_tail,logs",
            "err": ["AK-RUN-DENIED", "AK-PATH"], "fx": ["exec"], "ex": "agentkit run 'pytest -q'"},
    "checkpoint list": {"do": "list snapshots, newest first", "out": "total,checkpoints['ID time reason']",
                        "err": ["AK-CHECKPOINT"], "fx": ["ro"], "ex": "agentkit checkpoint list"},
    "checkpoint diff": {"do": "snapshot vs current files", "out": "id,changed,offset,diff[lines]",
                        "err": ["AK-CHECKPOINT"], "fx": ["ro"], "ex": "agentkit checkpoint diff cp-3"},
    "checkpoint rollback": {"do": "restore a snapshot",
                            "out": "rolled_back_to,hash_match,files,undo", "err": ["AK-CHECKPOINT"], "fx": ["repo"],
                            "ex": "agentkit checkpoint rollback cp-3"},
    "checkpoint create": {"do": "snapshot files now", "out": "id,files", "err": ["AK-CHECKPOINT", "AK-PATH"], "fx": ["state"],
                          "ex": "agentkit checkpoint create a.py"},
    "verify": {"do": "checks in clean copy", "out": "verdict,checks,changed,suspicious,cost,receipt?",
               "err": ["AK-VERIFY-NOCHECK", "AK-VERIFY-INVALID", "AK-RUN-DENIED", "AK-GIT", "AK-DISK-FULL"],
               "fx": ["exec"], "ex": "agentkit verify --check 'pytest -q'"},
    "memory add": {"do": "save a memory", "out": "id,category,pinned,anchors", "err": ["AK-MEMORY"], "fx": ["state"],
                   "ex": "agentkit memory add t 'pytest -q'"},
    "memory list": {"do": "list memories", "out": "total,offset,memories['id: title [category]']", "err": ["AK-MEMORY"],
                    "fx": ["ro"], "ex": "agentkit memory list"},
    "memory search": {"do": "search memories", "out": "query,engine,total,offset,results", "err": ["AK-MEMORY"],
                      "fx": ["ro"], "ex": "agentkit memory search 'pytest'"},
    "memory show": {"do": "one memory, with body", "out": "id,title,category,pinned,anchors,maybe_stale,body",
                    "err": ["AK-MEMORY"], "fx": ["ro"], "ex": "agentkit memory show run-tests"},
    "memory forget": {"do": "delete a memory", "out": "forgotten", "err": ["AK-MEMORY"], "fx": ["state"],
                      "ex": "agentkit memory forget run-tests"},
    "memory brief": {"do": "AGENTS.md + pinned, ≤500 tok",
                     "out": "agents_md,core,index,total", "err": [], "fx": ["ro"], "ex": "agentkit memory brief"},
    "memory export": {"do": "memory snapshot JSON out",
                      "out": "path,entries,version", "err": [], "fx": ["state"], "ex": "agentkit memory export snap.json"},
    "memory import": {"do": "merge snapshot in; local wins conflicts",
                      "out": "path,added,replaced,conflicts,counts", "err": [], "fx": ["state"],
                      "ex": "agentkit memory import snap.json --theirs"},
    "memory curate": {"do": "propose memory+skill edits",
                      "out": "proposal,actions,by_op",
                      "err": ["AK-MEMORY", "AK-USAGE"],
                      "fx": ["state"], "ex": "agentkit memory curate --since 7d"},
    "doctor": {"do": "checks + isolation tier + envelope", "out": "healthy,direct_ready,dispatch_ready,checks", "err": [],
               "fx": ["ro"], "fx_online": True, "ex": "agentkit doctor --no-probe"},
    "model add": {"do": "add model; env name",
                  "out": "added,scope,key_env_set", "err": ["AK-USAGE"], "fx": ["state"],
                  "ex": "agentkit model add x --preset nvidia"},
    "model list": {"do": "models; no keys", "out": "models[{name,model,tier,key_env}],default",
                   "err": [], "fx": ["ro"], "ex": "agentkit model list"},
    "model test": {"do": "tiny chat call", "out": "model,ok,latency_s,reply,usage,reasoning_only?",
                   "err": ["AK-MODEL-NONE", "AK-MODEL-AUTH", "AK-MODEL-429", "AK-MODEL-TIMEOUT", "AK-MODEL-NETWORK"],
                   "fx": ["tokens", "net"], "ex": "agentkit model test cheap"},
    "model remove": {"do": "remove model", "out": "removed,scope", "err": ["AK-MODEL-NONE"], "fx": ["state"],
                     "ex": "agentkit model remove cheap"},
    "model-ledger": {"do": "rates/costs; --human table",
                     "out": "days,models,totals,gateway,notes,table",
                     "err": ["AK-USAGE"], "fx": ["ro"], "ex": "agentkit model-ledger --days 30"},
    # C-26 WP0: the gateway token NAME; the key never enters AgentKit.
    "task create": {"do": "dispatch",
                    "out": "id,status,deduped,budget,language,warn?,fast?",
                    "err": ["AK-MODEL-NONE", "AK-VERIFY-NOCHECK", "AK-TASK-STATE", "AK-LINT",
                            "AK-SCRIPT-NAME", "AK-SCRIPT-UNKNOWN"],
                    "fx": ["tokens", "net", "exec"],
                    "ex": "agentkit task create x --check true"},
    "task status": {"do": "<100 tokens; bare=recent", "out": "id,status,budget,verdict?,tok,code?", "err": ["AK-TASK-UNKNOWN"], "fx": ["ro"],
                    "ex": "agentkit task status t1"},
    "task wait": {"do": "wait; inline done report",
                  "out": "done + report keys | done,tasks[status]", "err": ["AK-TASK-UNKNOWN"], "fx": ["ro"],
                  "ex": "agentkit task wait t1"},
    "task report": {"do": "verdict; details=rounds", "out": "status,verdict,checks,changed,cost,handover,error?",
                    "err": ["AK-TASK-UNKNOWN", "AK-SANDBOX-UNAVAILABLE"], "fx": ["ro"],
                    "ex": "agentkit task report t1"},
    "task resume": {"do": "resume; --effort; batch paused",
                    "out": "id,status,resumes,handoff?,models?",
                    "err": ["AK-TASK-STATE", "AK-BUDGET", "AK-TURN-LIMIT"], "fx": ["tokens", "exec", "state"], "ex": "agentkit task resume t1"},
    "task handoff": {"do": "handoff; keep budgets; --effort",
                     "out": "id,status,resumes,from_model,to_model",
                     "err": ["AK-TASK-STATE", "AK-BUDGET"],
                     "fx": ["tokens", "net", "exec", "state"], "ex": "agentkit task handoff t1 --model w2"},
    "task diff": {"do": "budgeted diff", "out": "task,offset,diff",
                  "err": ["AK-TASK-UNKNOWN", "AK-TASK-STATE", "AK-GIT"], "fx": ["ro"],
                  "ex": "agentkit task diff t1"},
    "task steer": {"do": "add constraint (queued/paused/running: mid-run built-in)", "out": "id,status,steering",
                   "err": ["AK-TASK-STATE", "AK-USAGE"], "fx": ["state"],
                   "ex": "agentkit task steer t1 'keep API'"},
    "task answer": {"do": "answer worker, resume", "out": "id,status,resumes",
                    "err": ["AK-TASK-STATE", "AK-TASK-WAITING", "AK-USAGE"], "fx": ["tokens", "net", "exec", "state"],
                    "ex": "agentkit task answer t1 'yes'"},
    "task accept": {"do": "accept pass; no merge; learns memory",
                    "out": "id,accepted,verdict,next",
                    "err": ["AK-TASK-STATE"], "fx": ["state"], "ex": "agentkit task accept t1 --force"},
    "task reject": {"do": "record rejection and reason", "out": "id,rejected,verdict",
                    "err": ["AK-TASK-UNKNOWN"], "fx": ["state"], "ex": "agentkit task reject t1 'why'"},
    "task cancel": {"do": "stop queued/running task", "out": "status of each task", "err": ["AK-TASK-UNKNOWN"],
                    "fx": ["state"], "ex": "agentkit task cancel t1"},
    "task clean": {"do": "rm finished worktrees", "out": "cleaned,branches_kept",
                   "err": ["AK-TASK-UNKNOWN", "AK-TASK-STATE", "AK-GIT"], "fx": ["destructive"],
                   "ex": "agentkit task clean --all"},
    "credential": {"do": "grant metadata; no secrets",
                   "out": "grant,binding,active? | revocation_id", "err": ["AK-CONFIG"],
                   "fx": ["state"], "ex": "agentkit credential show t1"},
    "plan create": {"do": "new slice plan; --from copies", "out": "id,status,slices", "err": ["AK-PLAN"], "fx": ["state"],
                    "ex": "agentkit plan create fix"},
    "plan add": {"do": "append a slice", "out": "plan,slice,kind,checks", "err": ["AK-PLAN", "AK-VERIFY-NOCHECK"],
                 "fx": ["state"], "ex": "agentkit plan add p1a2b3c --goal x --check true"},
    "plan show": {"do": "list | slices | slice prompt", "out": "id,status,slices,measure?", "err": ["AK-PLAN"],
                  "fx": ["ro"], "ex": "agentkit plan show"},
    "plan run": {"do": "gated slices; retry 2x", "out": "plan,status,actions", "err": ["AK-PLAN"],
                 "fx": ["tokens", "exec", "state", "repo"], "ex": "agentkit plan run p1a2b3c --once"},
    "plan export-group": {"do": "slices -> group.json", "out": "plan,file,subtasks,warnings",
                          "err": ["AK-PLAN", "AK-USAGE"], "fx": ["ro"],
                          "ex": "agentkit plan export-group p1 --out g.json"},
    "group create": {"do": "group.json -> gated dispatch", "out": "id,status,subtasks,inserted_explores,serialized,warnings",
                    "err": ["AK-GROUP-SCHEMA", "AK-GROUP-SIZE", "AK-GROUP-DUPLICATE", "AK-GROUP-PARENT",
                            "AK-GROUP-CYCLE", "AK-GROUP-FANIN", "AK-GROUP-BUDGET", "AK-GROUP-PATHS",
                            "AK-GROUP-STATE", "AK-GROUP-PRESET", "AK-GROUP-REVIEW", "AK-GROUP-EXPLORE",
                            "AK-GROUP-RESTART"],
                    "fx": ["tokens", "net", "exec", "state"], "ex": "agentkit group create --file g.json"},
    "group check": {"do": "dry-run: validate + fit", "out": "valid,subtasks,serialized,fit,explore_inserted,warnings",
                    "err": ["AK-GROUP-SCHEMA", "AK-GROUP-SIZE", "AK-GROUP-DUPLICATE", "AK-GROUP-PARENT",
                            "AK-GROUP-CYCLE", "AK-GROUP-FANIN", "AK-GROUP-BUDGET", "AK-GROUP-PRESET",
                            "AK-GROUP-REVIEW", "AK-GROUP-EXPLORE"],
                    "fx": ["ro"], "ex": "agentkit group check --file g.json"},
    "group status": {"do": "disk summary <=1500 tok", "out": "id,status,budget,aliases,counts,subtasks[]",
                     "err": ["AK-GROUP", "AK-GROUP-STATE"], "fx": ["ro"], "ex": "agentkit group status g1a2b3c"},
    "group wait": {"do": "block, drive scheduler", "out": "id,done,status,summary | timed_out,next",
                   "err": ["AK-GROUP", "AK-GROUP-STATE"], "fx": ["state"], "ex": "agentkit group wait g1"},
    "group list": {"do": "groups + counts", "out": "total,groups[{id,status,counts}]", "err": [], "fx": ["ro"],
                   "ex": "agentkit group list"},
    "evidence export": {"do": "findings corpus", "out": "source,entries,stale_at_export,out? | corpus",
                        "err": ["AK-EVIDENCE", "AK-GROUP-STATE", "AK-TASK-UNKNOWN"],
                        "fx": ["ro"], "ex": "agentkit evidence export --group g1 --out f.json"},
    "evidence import": {"do": "carry facts; stale refused", "out": "into,added,deduped,entries | findings,doc",
                        "err": ["AK-EVIDENCE-STALE", "AK-USAGE"],
                        "fx": ["state"], "ex": "agentkit evidence import f.json --into group:g1"},
    "pack": {"do": "context | evidence | direct | audit",
             "out": "task,tokens,brief,resume? | direct,text,tokens,estimate | manifest | audit,text",
             "err": ["AK-TASK-UNKNOWN", "AK-USAGE"], "fx": ["ro", "state"],
             "ex": "agentkit pack audit t1a2b3c"},
    "eval": {"do": "terminal tasks -> corpus", "out": "backfilled,total,read,skipped,corpus",
             "err": ["AK-USAGE"], "fx": ["repo"], "ex": "agentkit eval"},
    "tools refresh": {"do": "cache tool catalog", "out": "servers,refreshed,failed",
                      "err": ["AK-MCP-UNKNOWN", "AK-TOOLCAT-HANDSHAKE"], "fx": ["exec", "state"],
                      "ex": "agentkit tools refresh --server N"},
    "tools list": {"do": "cached tools + signatures", "out": "servers | server,tools",
                   "err": ["AK-MCP-UNKNOWN"], "fx": ["ro"], "ex": "agentkit tools list --server NAME"},
    "tools export": {"do": "task selection as MCP config", "out": "task,config,servers,saved_tokens,mount",
                     "err": ["AK-TASK-UNKNOWN", "AK-MCP-FILTER-DENIED"], "fx": ["state"],
                     "ex": "agentkit tools export --task t1"},
    "script list": {"do": "stored scripts", "out": "total,scripts", "err": [], "fx": ["ro"], "ex": "agentkit script list"},
    "script show": {"do": "metadata + track record", "out": "name,status,verified_at,runs,failures,fixtures",
                    "err": ["AK-SCRIPT-UNKNOWN"], "fx": ["ro"], "ex": "agentkit script show health"},
    "script verify": {"do": "run fixtures, no store", "out": "ok,problems,fixtures", "err": ["AK-SCRIPT-UNKNOWN"],
                      "fx": ["exec"], "ex": "agentkit script verify health"},
    "script store": {"do": "verify+register", "out": "name,status,stored",
                     "err": ["AK-SCRIPT-SECRET", "AK-SCRIPT-DETECT"], "fx": ["exec", "state"], "ex": "agentkit script store h --file h.py --purpose p"},
    "script edit": {"do": "replace source; voids verify", "out": "name,status", "err": ["AK-SCRIPT-SECRET"],
                    "fx": ["state"], "ex": "agentkit script edit h --file h.py"},
    "script run": {"do": "run verified; 0 tokens", "out": "name,exit,output",
                   "err": ["AK-SCRIPT-UNVERIFIED", "AK-SCRIPT-SUSPENDED", "AK-SCRIPT-FAILED"], "fx": ["exec"], "ex": "agentkit script run h"},
    "script suspend": {"do": "take out of service", "out": "name,status", "err": [], "fx": ["state"],
                       "ex": "agentkit script suspend h"},
    "script resume": {"do": "re-verify, back in service", "out": "name,status", "err": ["AK-SCRIPT-UNVERIFIED"],
                      "fx": ["exec", "state"], "ex": "agentkit script resume h"},
    "logs": {"do": "run/task events; --raw shows output", "out": "id,events,lines", "err": ["AK-LOGS-UNKNOWN"],
             "fx": ["ro"], "ex": "agentkit logs t1 --errors"},
    "debug-bundle": {"do": "redacted bug-report archive", "out": "bundle,bytes,files,note", "err": ["AK-LOGS-UNKNOWN"], "fx": ["state"],
                     "ex": "agentkit debug-bundle t1"},
    "feedback": {"do": "draft; --improve adds evidence",
                 "out": "posted,title,url,search_first", "err": ["AK-LOGS-UNKNOWN", "AK-RETRO"], "fx": ["ro", "state"],
                 "ex": "agentkit feedback --improve x"},
    "uninstall": {"do": "remove all; dry run default", "out": "plan,uninstalled",
                  "err": ["AK-TASK-STATE"], "fx": ["destructive"], "ex": "agentkit uninstall --this-repo"},
    "release": {"do": "build/sign; never publishes",
                "out": "version,manifest,artifacts,verified?",
                "err": ["AK-RELEASE", "AK-RELEASE-HASH"], "fx": ["state", "exec", "net"],
                "ex": "agentkit release plan"},
    "manual": {"do": "this manual", "out": "overview | commands{path:detail}", "err": [], "fx": ["ro"], "ex": "agentkit manual task create"},
    "status": {"do": "owner", "out": "v1", "err": [], "fx": ["ro"], "ex": "agentkit status"},
    "intake": {"do": "intent gate; spec/tickets->group", "out": "id,version,status,questions?",
               "err": ["AK-INTENT-UNKNOWN", "AK-INTENT-UNCONFIRMED", "AK-INTENT-IMMUTABLE", "AK-SELF-ACCEPT",
                       "AK-TICKETS-CYCLE", "AK-TICKETS-CONFLICT", "AK-TICKETS-NOCHECK"],
               "fx": ["state"], "ex": "agentkit intake start 'add x'"},
    "route": {"do": "5-tier route", "out": "tier,rule,reason", "err": [], "fx": ["ro"],
              "ex": "agentkit route 'fix a.py'"},
    "goal create": {"do": "bounded Goal", "out": "id,task_id,status",
                    "err": ["AK-USAGE", "AK-TASK-STATE"], "fx": ["tokens", "net", "exec", "state"],
                    "ex": "agentkit goal create x"},
    "goal run": {"do": "run, verify, retry", "out": "id,status,verdict?,iterations",
                 "err": ["AK-TASK-STATE", "AK-BUDGET"], "fx": ["tokens", "net", "exec", "state"],
                 "ex": "agentkit goal run g1 --timeout 60"},
    "goal status": {"do": "Goal/task status", "out": "id,status,iteration",
                    "err": ["AK-TASK-UNKNOWN"], "fx": ["ro"], "ex": "agentkit goal status g1"},
    "goal wait": {"do": "wait for terminal Goal", "out": "status", "err": ["AK-TASK-UNKNOWN"], "fx": ["ro"],
                  "ex": "agentkit goal wait g1 --timeout 60"},
    "goal report": {"do": "Goal plus task evidence", "out": "id,status,iteration,task,receipt",
                    "err": ["AK-TASK-UNKNOWN"], "fx": ["ro"], "ex": "agentkit goal report g1"},
    "goal steer": {"do": "append constraint; keep outcome", "out": "id,status,steering",
                   "err": ["AK-TASK-STATE", "AK-USAGE"], "fx": ["state"],
                   "ex": "agentkit goal steer g1 'keep API'"},
    "goal cancel": {"do": "cancel Goal/task", "out": "status", "err": ["AK-TASK-UNKNOWN"], "fx": ["state"],
                    "ex": "agentkit goal cancel g1"},
    "goal resume": {"do": "resume Goal/task", "out": "id,status,task_id",
                    "err": ["AK-TASK-STATE", "AK-BUDGET"], "fx": ["tokens", "net", "exec", "state"],
                    "ex": "agentkit goal resume g1"},
    "goal answer": {"do": "answer worker, continue", "out": "id,status,task_id,task_resumes",
                    "err": ["AK-TASK-STATE", "AK-TASK-WAITING", "AK-USAGE"], "fx": ["tokens", "net", "exec", "state"],
                    "ex": "agentkit goal answer g1 'yes'"},
    "code search": {"do": "search code passages", "out": "backend,query,hits",
                    "err": ["AK-USAGE", "AK-INTERNAL"], "fx": ["ro", "net"],
                    "ex": "agentkit code search 'retry policy'"},
    "code defs": {"do": "find symbol definitions", "out": "backend,symbol,hits",
                  "err": ["AK-USAGE", "AK-INTERNAL"], "fx": ["ro", "net"],
                  "ex": "agentkit code defs ChatClient"},
    "code refs": {"do": "references (LSP/lexical)", "out": "backend,symbol,semantic,hits",
                  "err": ["AK-USAGE"], "fx": ["ro", "net"],
                  "ex": "agentkit code refs add --path calc.py"},
    "code index": {"do": "index a folder with XERJ", "out": "backend,prefix,files_indexed,records_total",
                   "err": ["AK-PATH", "AK-MODEL-NONE", "AK-INTERNAL"], "fx": ["state", "net"],
                   "ex": "agentkit code index ."},
    "code memory store": {"do": "store a note in XERJ memory", "out": "backend,namespace,result",
                          "err": ["AK-INTERNAL"], "fx": ["state", "net"],
                          "ex": "agentkit code memory store p 'x'"},
    "code memory recall": {"do": "recall XERJ memory", "out": "backend,namespace,hits",
                           "err": ["AK-INTERNAL"], "fx": ["ro", "net"],
                           "ex": "agentkit code memory recall p 'x'"},
    "mcp": {"do": "run MCP stdio server", "out": "tools/resources", "err": [], "fx": ["state", "net"],
            "ex": "agentkit mcp"},
}

QUICK_START = [
    "agentkit doctor; agentkit memory brief; agentkit repo_map",
    "agentkit model add NAME --base-url URL --model ID",
    "agentkit task create 'GOAL' --check 'pytest -q' --budget-tokens N",
    "agentkit task wait ID --timeout 600",
    "pass->merge; needs_review->diff; fail->logs",
    "paused->resume; done->clean",
]

MODES = {
    "direct": "you read/edit/run; your tokens.",
    "delegate": "task create: cheap worker; you pay ~200-600.",
    "hybrid": "hard part direct, rest delegated.",
    "group": "group create: parallel subtasks.",
}

SAFETY = [
    "keys: env var NAME only; values never printed",
    "feedback drafts (posted:false); ask first",
    "uninstall: dry-run unless --yes; source untouched",
    "workers cannot commit/push; you merge",
    "scripts: --script grant; unverified refused",
    "money: --budget-*; usd needs --price-in/out",
    "language: chat=user; records English; --goal-summary-en",
    "decision: off; advisory",
]

RECOVER = ["AK-MODEL-NONE", "AK-MODEL-KEYENV", "AK-MODEL-AUTH", "AK-MODEL-429", "AK-TASK-NOGIT", "AK-VERIFY-NOCHECK",
           "AK-VERIFY-INVALID", "AK-VERIFY-SUSPICIOUS", "AK-BUDGET", "AK-WORKER-STUCK", "AK-TASK-INTERRUPTED",
           "AK-TOOL-EDIT-NOMATCH", "AK-RUN-DENIED", "AK-GROUP-STATE", "AK-INTERNAL"]

COMPRESSION = ("run/check output filtered; error/fail/assert lines kept; "
               "raw: logs RUN --raw; repeats -> same_as_turn.")

NOTATION = "err: minus AK-; args name[:type], [--x] flag, ? opt, * zero+, + one+, =default, ! req, [r] repeat"
COMMON_ERR = ["AK-USAGE", "AK-CONFIG", "AK-INTERNAL"]


# ---------------------------------------------------------------- introspection of the real parser


def _subparsers(p: argparse.ArgumentParser):
    return next((a for a in p._actions if isinstance(a, argparse._SubParsersAction)), None)


def walk(parser: Optional[argparse.ArgumentParser] = None) -> dict:
    """{path: (parser, help, aliases)} for every user-visible leaf command, from the live parser."""
    if parser is None:
        from .cli import build_parser

        parser = build_parser()
    out: dict = {}

    def rec(p, prefix):
        sp = _subparsers(p)
        if sp is None:
            return False
        helps = {ca.dest: ca.help for ca in sp._choices_actions}
        seen = {}
        for name, child in sp.choices.items():
            seen.setdefault(id(child), []).append(name)
        for names in seen.values():
            name = names[0]
            if name in HIDDEN or helps.get(name) == argparse.SUPPRESS:
                continue
            child = sp.choices[name]
            path = f"{prefix} {name}".strip()
            if not rec(child, path):
                out[path] = (child, helps.get(name), names[1:])
        return True

    rec(parser, "")
    return out


def _type(a) -> str:
    if a.nargs == 0:
        return "bool"
    t = a.type
    return {int: "int", float: "float"}.get(t, "str") if t else "str"


def arg_info(p: argparse.ArgumentParser) -> list:
    res = []
    for a in p._actions:
        if isinstance(a, (argparse._HelpAction, argparse._SubParsersAction)):
            continue
        d = {"name": a.dest if not a.option_strings else max(a.option_strings, key=len), "type": _type(a)}
        if a.option_strings and len(a.option_strings) > 1:
            d["alias"] = min(a.option_strings, key=len)
        if not a.option_strings:
            d["nargs"] = {None: "1", "?": "?", "*": "*", "+": "+"}.get(a.nargs, str(a.nargs))
        if a.required and a.option_strings:
            d["required"] = True
        if isinstance(a, argparse._AppendAction):
            d["repeatable"] = True
        if a.nargs != 0 and not (a.default is None or a.default is False or a.default == [] or a.default == argparse.SUPPRESS):
            d["default"] = a.default
        if a.choices:
            d["choices"] = list(a.choices)
        if a.help and a.help != argparse.SUPPRESS:
            d["help"] = a.help
        groups = [g for g in p._mutually_exclusive_groups if a in g._group_actions]
        if groups:
            d["one_of"] = [max(x.option_strings, key=len) for x in groups[0]._group_actions]
        res.append(d)
    return res


def compact_arg(d: dict) -> str:
    if d["type"] == "bool":
        s = f"[{d['name']}]"   # a flag
    else:
        s = d["name"] + ("" if d["type"] == "str" else ":" + d["type"])  # str is implicit
    if d.get("nargs") not in (None, "1"):
        s += d["nargs"]
    if "default" in d:
        s += f"={d['default']}"
    if d.get("required"):
        s += "!"
    if d.get("repeatable"):
        s += "[r]"
    return s


def fx_of(path: str) -> list:
    s = SPEC[path]
    return list(s["fx"]) + (["tokens if --online"] if s.get("fx_online") else [])


def purpose(path: str, help_: Optional[str]) -> str:
    return SPEC[path].get("do") or help_ or ""


def detail(path: str, entry) -> dict:
    p, help_, aliases = entry
    s = SPEC[path]
    d = {"do": purpose(path, help_), "args": arg_info(p), "out": s["out"], "err": s["err"],
         "fx": fx_of(path), "ex": s["ex"]}
    if aliases:
        d["aliases"] = aliases
    return d


def compact_detail(path: str, entry) -> dict:
    d = detail(path, entry)
    d["do"] = short(d["do"], 40)
    # Slice 4 added `group check` to the index; clipping output keys from 38 to 34 chars pays for
    # it inside the hard 5000-token cap (the full key list stays in `agentkit manual <cmd>`).
    # WP6 decision seats cost the manual ~10 tokens; clipping to 32 pays for them without raising
    # either cap (full < 5000, overview < 1900) -- trim, never raise. Upgrade-queue item 1
    # (`route`) clipped it to 28 for the same reason.
    d["out"] = short(d["out"], 28)
    args = [compact_arg(x) for x in d["args"]]
    # A high-arity command cannot spell every grant flag in the ~180-token full manual and still fit
    # its 5000-token cap; the compact row names the count and the detail views list them all.
    if len(args) > 20:
        args = args[:6] + [f"+{len(args) - 6} flags: agentkit manual {path}"]
    d["args"] = " ".join(args)  # one string: ~180 tokens cheaper than a list
    d["fx"] = ",".join(d["fx"])
    if not d["args"]:
        del d["args"]
    # listed once in common_err; the shared AK- prefix is implied (see notation)
    # Compact rows keep the FIRST error code only: the overview's job is which failure to look up
    # first; `agentkit manual <cmd>` and --format md list every code. (Slice 3 needed this trim
    # to keep --all under its hard 5000-token cap after adding one command.)
    d["err"] = ",".join(c[3:] if c.startswith("AK-") else c for c in d["err"][:1] if c not in COMMON_ERR)
    # fx_legend spells every tag out; the compact row keeps only the most consequential one, so a
    # reviewer still sees "this spends money" / "this deletes" without 20 chars of tag soup.
    d["fx"] = next((t for t in ("destructive", "tokens", "repo", "exec", "net", "state", "ro") if t in d["fx"]), "")
    if not d["err"]:
        del d["err"]
    return d


META_ARGS = ("--script", "--mcp", "--mcp-auto", "--mcp-allow", "--role-line")  # high-arity grants / manager-only fields


def detail_json(path: str, entry) -> dict:
    """Per-command view: full arg objects (type, default, help) since the caller asked for just this command.

    An option that declares `metavar` already names its value shape there, so its help line is dropped.
    High-arity commands drop a metavar'd grant flag to stay within the per-command budget; it remains
    visible in the compact (`--all`) view and in `--format md` (which prints every help line)."""
    p, help_, aliases = entry
    d = detail(path, entry)
    rows = [x for x in p._actions if not isinstance(x, (argparse._HelpAction, argparse._SubParsersAction))]
    for a, row in zip(rows, d["args"]):
        if getattr(a, "metavar", None):
            row.pop("help", None)
    if len(d["args"]) > 20:
        d["args"] = [row for a, row in zip(rows, d["args"]) if not a.option_strings or a.option_strings[0] not in META_ARGS]
    d["fx"] = ",".join(d["fx"])
    for k in ("args", "err"):
        if not d[k]:
            del d[k]
    return d


def recover() -> dict:
    """code -> fix, straight from the error registry (causes: docs/errors.md / agentkit manual --format md).

    The fix is clipped here, not in the registry: the overview has a hard token cap and the
    full text stays one call away (agentkit manual --format md | docs/errors.md)."""
    from .events import ERRORS

    return {c: short(ERRORS[c][1], 30) for c in RECOVER}


def short(text: str, n: int = 64) -> str:
    """Clip on a word boundary without an ellipsis glyph: it costs 7 bytes in ASCII JSON."""
    text = text.split(" (")[0] if len(text) > n else text
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0]


def overview(tree: Optional[dict] = None) -> dict:
    tree = tree or walk()
    return {
        "about": "AgentKit: frugal coding tools + verified cheap worker; one JSON line {ok,data,error,truncated,next}.",
        "globals": "--budget N=2000, --human, --root DIR",
        "quick_start": QUICK_START,
        "modes": MODES,
        "safety": SAFETY,
        "recover": recover(),
        "compression": COMPRESSION,
        "fx_legend": FX,
        "commands": {k: f"{short(purpose(k, v[1]), 32)} [{','.join(fx_of(k))}]" for k, v in tree.items()},
        "more": "agentkit manual <cmd>; --all",
    }


def full(tree: Optional[dict] = None) -> dict:
    tree = tree or walk()
    ov = overview(tree)
    ov.pop("more")
    ov["notation"] = NOTATION
    ov["common_err"] = COMMON_ERR
    ov["commands"] = {k: compact_detail(k, v) for k, v in tree.items()}
    return ov


def select(words: list, tree: Optional[dict] = None) -> dict:
    tree = tree or walk()
    key = " ".join(words)
    alias = {a: k for k, (_, _, al) in tree.items() for a in al}
    key = alias.get(key, key)
    hits = {k: v for k, v in tree.items() if k == key or k.startswith(key + " ")}
    if not hits:
        raise AKError(f"no manual entry for '{key}'", "not a command", "agentkit manual", code="AK-USAGE")
    return hits


def tokens(obj) -> int:
    return len(dumps(obj)) // CHARS_PER_TOKEN


# ---------------------------------------------------------------- markdown


def _md_cmd(path: str, d: dict) -> list:
    from .events import ERRORS

    out = [f"### `agentkit {path}`", "", d["do"], ""]
    if d.get("aliases"):
        out += [f"Aliases: {', '.join('`' + a + '`' for a in d['aliases'])}", ""]
    if d["args"]:
        out += ["| arg | type | default | notes |", "|---|---|---|---|"]
        for a in d["args"]:
            notes = []
            if a.get("alias"):
                notes.append(f"alias `{a['alias']}`")
            if a.get("nargs") and a["nargs"] != "1":
                notes.append({"?": "optional", "*": "zero or more", "+": "one or more"}.get(a["nargs"], a["nargs"]))
            if a.get("required"):
                notes.append("required")
            if a.get("repeatable"):
                notes.append("repeatable")
            if a.get("one_of"):
                notes.append("one of " + " / ".join(a["one_of"]))
            if a.get("help"):
                notes.append(a["help"].replace("|", "\\|"))
            out.append(f"| `{a['name']}` | {a['type']} | {('`' + str(a['default']) + '`') if 'default' in a else ''} | {'; '.join(notes)} |")
        out.append("")
    out += [f"- **Output `data`:** `{d['out']}`",
            "- **Errors:** " + (", ".join(f"`{c}` ({ERRORS[c][0]})" for c in d["err"]) or "only the common ones"),
            "- **Side effects:** " + ", ".join(d["fx"]),
            f"- **Example:** `{d['ex']}`", ""]
    return out


def markdown_overview() -> str:
    """--human text for bare `agentkit manual`: the guide sections + a one-line command index."""
    return markdown(index_only=True)


def markdown(tree: Optional[dict] = None, words: Optional[list] = None, index_only: bool = False) -> str:
    from .events import ERRORS

    tree = tree or walk()
    if words:
        sel = select(words, tree)
        return "\n".join(ln for k, v in sel.items() for ln in _md_cmd(k, detail(k, v))).rstrip() + "\n"
    ov = overview(tree)
    out = ["# AgentKit operating manual (for the supervising AI)", "",
           "<!-- GENERATED by `agentkit manual --format md > docs/agent-manual.md` from the CLI definitions "
           "(agentkit/cli.py, agentkit/manual.py) and the error registry. Do not edit by hand; tests fail on drift. -->", "",
           ov["about"], "", f"Global options: {ov['globals']}.", "",
           f"JSON form: `agentkit manual` (overview, ~{tokens(ov)} tokens), `agentkit manual <command>` (one command), "
           f"`agentkit manual --all` (everything, ~{tokens(full(tree))} tokens).", "",
           "## Quick start (supervisor)", ""]
    out += [f"{i}. `{s.split('  # ')[0]}`" + (f" — {s.split('  # ')[1]}" if "  # " in s else "") if s.startswith("agentkit") else f"{i}. {s}"
            for i, s in enumerate(QUICK_START, 1)]
    out += ["", "## Direct vs delegate mode", ""] + [f"- **{k}**: {v}" for k, v in MODES.items()]
    out += ["", "## Budget and safety rules", ""] + [f"- {s}" for s in SAFETY]
    out += ["", "## Recovering from common errors", "", "| code | cause | fix |", "|---|---|---|"]
    out += [f"| `{c}` | {ERRORS[c][0]} | {ERRORS[c][1].replace('|', chr(92) + '|')} |" for c in RECOVER]
    out += ["", f"Every command can also fail with {', '.join('`' + c + '`' for c in COMMON_ERR)}. Full registry: docs/errors.md.",
            "", "## Output compression", "", COMPRESSION, "", "## Side-effect legend", ""]
    out += [f"- `{k}`: {v}" for k, v in FX.items()]
    out += ["", "## Commands", ""]
    if index_only:
        out += [f"- `agentkit {k}` — {v}" for k, v in ov["commands"].items()]
        out += ["", "Detail: `agentkit manual <command> --human`."]
        return "\n".join(out).rstrip() + "\n"
    for k, v in tree.items():
        out += _md_cmd(k, detail(k, v))
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------- command


def cmd_manual(ctx, a) -> Result:
    tree = walk()
    if a.words:
        sel = select(a.words, tree)
        return Result({"commands": {k: detail_json(k, v) for k, v in sel.items()},
                       "common_err": COMMON_ERR, "fx_legend": {t: FX[t] for t in FX if any(t in SPEC[k]["fx"] for k in sel)}})
    if a.all:
        data = full(tree)
        need = len(dumps({"ok": True, "data": data, "error": None, "truncated": False, "next": None})) // CHARS_PER_TOKEN + 50
        if need > ctx.budget:
            n = (need // 500 + 1) * 500
            return Result({"tokens": need, "hint": "the full manual is larger than --budget; rerun with next, or fetch "
                           "agentkit manual (overview) + agentkit manual <command>", "commands": list(tree)},
                          True, f"agentkit manual --all --budget {n}")
        return Result(data)
    return Result(overview(tree))


def main() -> int:  # python -m agentkit.manual > docs/agent-manual.md
    import sys

    sys.stdout.write(markdown())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
