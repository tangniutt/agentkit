# AgentKit error codes

Every failed command prints `error.code` (stable, never renamed or reused) and `error.run` (the run id).
Tasks show the code in `task status` (`code`, `at` = component#step, `log`) and in `task report` (`error`).

Find where it failed: `agentkit logs <run-or-task-id> --errors` · attach a redacted archive: `agentkit debug-bundle <id>` ·
draft an issue (never posted automatically): `agentkit feedback --bug <id>`.

| Code | Cause | Fix |
|---|---|---|
| `AK-USAGE` | bad command line arguments | agentkit <command> --help |
| `AK-SKILL-SEAT` | skill seat refused for a worker task ([skills] enforce_seats on, [pack] off: manager seat or more than one skill) | mount one worker/any skill, or enable [pack] |
| `AK-CONFIG` | unreadable .agentkit/config.toml or bad config value | fix the TOML; agentkit doctor |
| `AK-PATH` | path missing, outside the repo, a directory, or protected | check the path with agentkit ls / glob |
| `AK-READ-BINARY` | file is binary | binary files are not read; pick a text file |
| `AK-READ-SECRET` | refused to read a secret file (.env, ~/.ssh ...) | do not read secrets; use --allow-secret-file only if the human asks |
| `AK-READ-SPEC` | bad read spec or range | use file, file:START-END or file#Symbol |
| `AK-SEARCH-REGEX` | invalid regular expression | fix the regex or pass --fixed |
| `AK-TOOL-EDIT-NOMATCH` | old text not found (0 matches) | read the file again; candidates are in data.candidates |
| `AK-TOOL-EDIT-MULTI` | old text matches more than once | add surrounding lines to make it unique, or --all |
| `AK-TOOL-EDIT-SYNTAX` | the edit would introduce a syntax error | fix the new text at the reported line |
| `AK-TOOL-EDIT-STALE` | file changed since it was last read | read the file again, then edit |
| `AK-TOOL-EDIT-OP` | bad edit/patch operation (exists, not found, bad JSON, unknown op) | check the op list and paths |
| `AK-TOOL-WRITE` | writing files failed; everything was restored | check disk space / permissions |
| `AK-RUN-DENIED` | command refused by a permission rule (M-22) | ask the human, or allow it in .agentkit/config.toml [run] |
| `AK-CHECKPOINT` | unknown checkpoint or checkpoint failure | agentkit checkpoint list |
| `AK-MEMORY` | unknown memory id, category or anchor | agentkit memory list |
| `AK-VERIFY-NOCHECK` | verify/task has no check command | pass --check "<test command>" |
| `AK-VERIFY-FAIL` | checks ran and failed | read the failing check's why/log; fix the code |
| `AK-VERIFY-INVALID` | a check command is missing or broken | fix the check command itself, not the code |
| `AK-ENV-INVALID` | a check command exited 126/127 or printed "command not found" — environment issue, not a code bug | install the missing tool or fix the check command; do not blame the worker's code |
| `AK-VERIFY-SUSPICIOUS` | checks passed but suspicious changes were found | inspect the diff on the task branch before merging |
| `AK-MODEL-NONE` | no worker model configured (direct mode) | use the tools directly, or agentkit model add |
| `AK-MODEL-KEYENV` | the model's key environment variable is not set | export the variable named by key_env |
| `AK-MODEL-AUTH` | model rejected the key (401/403) | agentkit model test NAME; check the key |
| `AK-MODEL-CAPABILITY` | model or backend lacks a required capability | choose a capable model/backend or remove the unsupported input |
| `AK-MODEL-429` | model rate limit / quota exhausted (429) | wait for Retry-After or the quota reset, then re-submit |
| `AK-MODEL-TIMEOUT` | model did not answer after 2 retries | check the endpoint / network; re-submit later |
| `AK-MODEL-NETWORK` | cannot reach the model endpoint | check base_url and network; agentkit model test |
| `AK-MODEL-HTTP` | model endpoint returned an HTTP error (e.g. 400/404 bad model id) | check the model id and base_url |
| `AK-MODEL-BAD-RESPONSE` | model endpoint did not return an OpenAI chat completion | check that base_url is OpenAI-compatible |
| `AK-WORKER-MALFORMED` | worker produced 3 malformed tool calls in a row | try a stronger model tier |
| `AK-WORKER-STUCK` | worker made no progress (no new diff / same error repeated) | narrow the goal or use a stronger model |
| `AK-WORKER-NO-CORE-EDIT` | worker kept working without editing non-test source (tests do not count) | point the goal at the source file; a test-only attempt cannot fix the task |
| `AK-WORKER-ROUNDS` | retired: round limits were removed; workers stop only as stuck or by budget | nothing to raise: no round cap exists any more |
| `AK-WORKER-CRASH` | the worker loop raised an unexpected exception | agentkit logs ID --errors; agentkit debug-bundle ID |
| `AK-BUDGET` | task stopped: token / USD / time budget exceeded | raise --budget-* or simplify the task |
| `AK-TASK-CANCELLED` | task was cancelled | re-submit with agentkit task create if needed |
| `AK-TASK-INTERRUPTED` | worker process died (crash / kill / reboot) | agentkit task report ID; re-submit to retry |
| `AK-TASK-NOGIT` | dispatch needs a git repo with at least one commit | git init && git add -A && git commit -m init |
| `AK-TASK-UNKNOWN` | unknown or invalid task id | agentkit task status |
| `AK-TASK-STATE` | operation not allowed in the task's current state | agentkit task status ID |
| `AK-STALL` | supervisor resume cap reached: the task stopped growing for too long | agentkit task report ID --details; narrow the goal or resume by hand |
| `AK-SELF-ACCEPT` | a worker process tried to accept or reject a task (`AGENTKIT_WORKER_TASK` is set) | ask the manager/human to run agentkit task accept/reject outside the worker |
| `AK-INTENT-UNKNOWN` | no intent record with that id/version | agentkit intake start 'brief' |
| `AK-INTENT-UNCONFIRMED` | intent not confirmed by the owner (or not ready: open questions / no restatement) | answer, agentkit intake restate ID, then the owner runs agentkit intake confirm ID |
| `AK-INTENT-IMMUTABLE` | a confirmed intent version is immutable (edit refused or sha256 mismatch) | make a new version: agentkit intake start --from ID |
| `AK-TICKETS-CYCLE` | the tickets graph has a dependency cycle | make depends_on a DAG |
| `AK-TICKETS-CONFLICT` | tickets that may run concurrently write overlapping paths (or declare none) | add a depends_on edge or split the write sets |
| `AK-TICKETS-NOCHECK` | a ticket has no acceptance checks, or a multi-ticket graph has no integration_checks | give every ticket checks and the graph integration_checks |
| `AK-ACCEPT-SECRET` | the task's HMAC acceptance credential does not match this decision | do not edit task records; re-create the task if its acceptance MAC was tampered with |
| `AK-MCP-UNKNOWN` | MCP server name is not in the project `[mcp_servers]` registry | add `[mcp_servers.NAME]` to .agentkit/config.toml, then re-dispatch |
| `AK-SANDBOX-UNAVAILABLE` | bubblewrap could not start the isolated worker | agentkit doctor; use a Linux host that permits the full bubblewrap launch |
| `AK-TASK-WAITING` | worker is waiting for a supervisor answer | agentkit task answer ID 'answer' |
| `AK-GIT` | a git command failed | agentkit doctor |
| `AK-GIT-REDIRECT` | a task worktree's .git file or commondir no longer matches what create wrote | do not trust this task: clean it and re-dispatch; the worker may have tampered with its git link |
| `AK-DISK-FULL` | not enough free disk space | agentkit task clean --all |
| `AK-LOGS-UNKNOWN` | no events for that run / task id | ids are in error.run, task ids in task status |
| `AK-MODEL-UNAVAILABLE` | model endpoint overloaded / server error (500/502/503) after 2 retries | re-submit later or use another model |
| `AK-RELEASE` | release operation failed | agentkit release plan |
| `AK-RELEASE-HASH` | artifact or manifest invalid | restore or rebuild artifacts |
| `AK-INTERNAL` | bug in agentkit (uncaught exception) | agentkit debug-bundle RUN and attach it to an issue |
| `AK-RUN-INTERRUPTED` | run/verify interrupted; child process group killed | retry; raise --timeout if needed |
| `AK-SCRIPT-DETECT` | no verification legs detected in the repo (script store --detect) | write the verification script yourself: agentkit script store NAME --file F --purpose P |
| `AK-SCRIPT-NAME` | invalid script name | lowercase letters, digits, _ or -, up to 48 chars, starting with a letter |
| `AK-RETRO` | retro is off ([retro] correct/hypotheses) or the id has no finished task records | set [retro] correct/hypotheses = true; agentkit task status |
| `AK-LINT` | dispatch lint refused the brief ([tasks] lint = "refuse") | add the missing parts named in why |
| `AK-CHECK-MAIN-REPO` | acceptance check references the main repo root path | checks run against the task worktree: use relative paths |
| `AK-PLAN` | plan or slice missing, malformed, or in the wrong state | agentkit plan show ID |
| `AK-SCRIPT-UNKNOWN` | no stored script with that name | agentkit script list |
| `AK-SCRIPT-META` | script registry metadata/source missing or unreadable | agentkit script show NAME; re-propose it |
| `AK-SCRIPT-SECRET` | script looks like it handles credentials | scripts never touch secrets; remove the reference |
| `AK-SCRIPT-UNVERIFIED` | script changed or failed verification since it was stored | agentkit script verify NAME, then re-store |
| `AK-SCRIPT-SUSPENDED` | script is suspended after a production failure | review it; agentkit script verify NAME / resume |
| `AK-SCRIPT-FAILED` | script exited non-zero in production; it was suspended | agentkit script show NAME to review the failure |
| `AK-SCRIPT-NOT-GRANTED` | script was not granted to this task | grant it at dispatch: agentkit task create ... --script NAME |
| `AK-SCRIPT-GRANT-MISMATCH` | script content changed since it was granted to the task | re-verify it (agentkit script verify NAME) and dispatch the task again |
| `AK-TOOLCAT-HANDSHAKE` | MCP server did not handshake or answer tools/list | run the server by hand to see its error; agentkit tools refresh --server NAME |
| `AK-MCP-TOOL-UNKNOWN` | tool name is not in the server's catalog tools/list | agentkit tools list --server NAME (names are case-sensitive) |
| `AK-MCP-FILTER-DENIED` | mcp-filter refused a tool the packer did not select for this task | grant it (--mcp server:tool) or let --mcp-auto select it; agentkit tools export --task ID |
| `AK-MCP-FILTER-CALL` | the wrapped MCP server returned an error for a forwarded tool call | read the MCP error; fix the tool arguments or the server |
| `AK-TOOL-DEFERRED` | the builtin worker tried to load a deferred tool the task was not granted | grant it (`--mcp server:tool`) or let `--mcp-auto` select it, then re-dispatch |
| `AK-GROUP` | unknown or malformed group id / definition | agentkit group list |
| `AK-GROUP-SCHEMA` | group.json is missing, unreadable or has a malformed field | fix the file against `agentkit manual group create` |
| `AK-GROUP-SIZE` | a group declares more than 8 subtasks (or more than budget.max_tasks) | split the work into two groups |
| `AK-GROUP-DUPLICATE` | two subtasks share an id | give every subtask a unique id |
| `AK-GROUP-PARENT` | a subtask depends on an id that is not in the group | fix `after` or declare the missing subtask |
| `AK-GROUP-CYCLE` | the `after` edges form a cycle | break the loop; dependencies must form a DAG |
| `AK-GROUP-FANIN` | a subtask declares more than one parent; 0.3.0 allows single-parent dependencies | wait on one parent and join in a following subtask |
| `AK-GROUP-BUDGET` | group budget is invalid or smaller than the group | fix `[budget]` in group.json |
| `AK-GROUP-PATHS` | a write subtask declares no paths, or paths overlap and were auto-serialized | declare `paths` per subtask |
| `AK-GROUP-STATE` | group state.json is missing, partial or corrupt | inspect the path in `why`, restore it, or re-create the group |
| `AK-GROUP-PRESET` | a preset subtask (explore/review) has no parent or an incompatible role | add `after`, or use `kind: "write"` |
| `AK-GROUP-REVIEW` | a review subtask has no write parent, or a branch already has a review | point `after` at one write subtask; one review per branch |
| `AK-GROUP-EXPLORE` | an auto-inserted explore parent would exceed `budget.max_tasks` | split the group, pin 1-3 paths on the subtask, or set `[groups] explore_auto=false` |
| `AK-GROUP-RESTART` | a subtask exhausted its restart cap (`RESTART_REQUESTED` consumed) | inspect the subtask's task and logs; re-create the group to retry |
| `AK-GROUP-DECISION` | a decision seat recommendation was recorded but not applied (advisory; the deterministic rule stands) | set `[decision] explore_recommend_insert=true` to let a high-confidence recommendation insert an explore; the owner rule is always authoritative |
| `AK-GROUP-ENVELOPE` | this host reports no post-reserve capacity, so `group check` cannot cap workers | check the host's capacity limits; workers are not capped by an unknown envelope |
| `AK-EVIDENCE` | an evidence corpus could not be read, is not a corpus, or has no findings | `agentkit evidence export --group GID` (or `--task TID`) |
| `AK-EVIDENCE-STALE` | an evidence corpus cites files that changed in this tree; the import was refused | re-export from the current tree, or re-run the explore that produced it |
| `AK-EXEC-POLICY` | an execution policy is incomplete or unsafe (no isolation decision, credential in argv, ...) | fix the spawn site; every policy-bearing spawn is declared in agentkit/executor.py |
| `AK-PROVENANCE` | a provenance record or trust transition is illegal or unreadable | trust is born by the author and moved only by promote/revoke at the acceptance gate |
| `AK-SCRIPT-PROVISIONAL` | a worker-authored script is provisional: its origin task was never accepted | accept the task that wrote it, then re-dispatch / run it |
| `AK-SCRIPT-UNTRUSTED` | a stored script has no trusted verification hash outside the worker-writable script directory | agentkit script verify NAME to record one |
| `AK-TURN-LIMIT` | task reached its per-segment `--max-rounds` checkpoint | `agentkit task resume ID` (fresh round budget) or `--max-rounds M` |
| `AK-DASHBOARD` | a dashboard snapshot could not be built, loaded or verified by the allowlist | regenerate with `agentkit.dashboard_cli`; every item needs `item_id`, `state` and `verified_by` |

Event log line fields (JSONL, redacted): `ts, run_id, step, component, event, duration, error_code` + event-specific extras.
Commands log to `.agentkit/logs/events.jsonl` (rotated at 5 MB); each task logs to `.agentkit/logs/events-<task id>.jsonl`.
Uncaught exceptions: the traceback goes to `.agentkit/logs/crash-<run id>.log`; the JSON output only carries `AK-INTERNAL` + run id.
