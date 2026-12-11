# Changelog

## Unreleased

- C-26 WP6 slice 2: task groups. `agentkit group create --file group.json|status ID|wait ID|list` runs up to 8 subtasks as ordinary tasks from a small DAG (`after` is single-parent in 0.3.0; more than one is `AK-GROUP-FANIN`). A child dispatches only after its parent's verifier returned `pass` AND the manager accepted it -- a process exiting 0 opens nothing. Concurrent write subtasks whose `paths` overlap get a recorded `paths-overlap` scheduling edge (`--allow-overlap` opts out); readonly subtasks take a concurrency slot without writing and a diff from one is a reported `readonly_violation`. Concurrency is `min(group max_parallel, envelope max_parallel)` with write and readonly drawing from ONE post-reserve memory/CPU budget, so `doctor`'s per-pool `write=2, readonly=2` can no longer be spent as if both fit together (`envelope()` itself is unchanged). The group token budget is checked at dispatch boundaries only (running subtasks finish); a failed/rejected parent blocks its descendants; terminal states are `done`, `partial`, `failed`. State lives under `$AGENTKIT_HOME/groups/<id>/` (`group.json`, atomic `state.json`, append-only `events.jsonl`, `handovers/`), so it survives a replaced manager VM; a corrupt `state.json` is `AK-GROUP-STATE` with the path. `group status` is disk-only, stays under 1500 tokens for eight subtasks, and a fresh `group wait` resumes scheduling after any interruption. New codes: `AK-GROUP`, `AK-GROUP-SCHEMA/SIZE/DUPLICATE/PARENT/CYCLE/FANIN/BUDGET/PATHS/STATE`.

## 0.2.10

Released 2026-12-09.

- Per-task MCP grants for workers (`task create --mcp`).
- Round-limit mechanism removed across all backends; budgets (tokens / USD / minutes) are the only stop.
- Script sedimentation: `agentkit script list|show|verify|store|edit|run|suspend|resume`. Deterministic operations are stored only after their fixtures (success, failure, edge) pass and a broken variant is shown to fail; any edit voids verification; a production failure suspends the script. Runs cost zero model tokens and use the same minimal environment as verification. Demo: `examples/scripts/gateway-health`.
- Memory write-time secret/privacy scan (C-22 addendum 1): every memory write path (add, update, curator apply, automatic learning, curator proposal files) masks credential- and identifier-shaped text with `[MASKED:<rule>]`, reports it (`masked` in the output) and appends it to `.agentkit/logs/memory-masked.jsonl`; 50+ deterministic rules with checksum validation for card and ID numbers.
- Memory time filtering (C-22 addendum 3): `memory list|search --since/--until` take YYYY-MM-DD (whole day, inclusive), an ISO time, or 7d / 2w / 12h; results report the applied `window`.
- Cold-start memory (C-22 addendum 2): `memory curate --from-git [--limit N]` mines git history (commit conventions, sign-off, merge style, co-changing files, hotspots, fix-prone files, test command) into a curator PROPOSAL with evidence per entry; nothing is written until `memory curate --apply`. No model call.
- Prompt condenser phase 1 / C-22 P1: `agentkit/pack.py` is the single funnel for worker context on all six backends (builtin, codex, opencode, qoder, claude_code, cursor). Memory renders as plain text with pinned and task-pack entries deduplicated by id and content hash; `decisions` (new memory category) whose anchors touch the task are forced in full; mounted skills/docs are split into sections, MUST/rules sections kept, the rest BM25-selected against the goal into per-zone budgets (CJK-aware token counts, `agentkit/tokens.py`); the external-backend resume diff goes through the git-diff filter instead of a 6000-character cut. Every task writes `pack.json` (kept/dropped/levels/tokens). `agentkit pack --task ID [--raw|--manifest]` shows it. `[pack] enabled = false` reproduces the 0.2.9 context byte-for-byte (snapshot test). Eval: `python -m eval.run --pack both --memory-fixture` (offline gate: pass rate 100% both ways, worker tokens per passed task 10104 -> 10043).
- Memory v2 / C-22 P2: optional entry fields `kind` (fact/decision/procedure/observation), `abstract` (L0), `overview` (L1), `evidence`, `contradicts`, `supersedes`/`superseded_by`, `used`/`helped`, `applies_to`; old files round-trip unchanged. `memory add --kind/--abstract/--overview/--applies-to/--no-merge`; a decision needs an anchor. Write-time merge: Jaccard >= 0.8 with the same kind AND a shared anchor updates the existing entry (evidence appended); otherwise >= 0.5 writes a merge proposal and changes nothing. used/helped are counted from each task's pack.json joined with the verifier's verdict (the worker's `USED_MEMORY:` line only when no manifest exists). Recall (`select_for_task`) fuses FTS bm25, anchor hits and recency with RRF (k=60); superseded entries never return; weak observations (< 3 evidence) are listed, not injected; pin suggestions for v2 entries need 3 evidence and no contradiction.
- Memory v2 / C-22 P3: four project pages (`architecture`, `constraints`, `rejected`, `verification`) drafted deterministically by `memory curate --pages` as a proposal (each line cites its source entry, <= 400 tokens a page), written by `--apply`, shown by `memory show page:<name>`; `constraints` and `rejected` are binding in every pack. A refresh note is queued for the curator every 10 verified passes. `kind=procedure` entries with `applies_to` matching the task type fill a procedures zone; the curator can propose them. The builtin worker gets an append-only reminder of the binding decisions/procedures at rounds 6, 11, then every 5 (`[pack] reminder_rounds`).
- Prompt condenser scheduler: `agentkit plan create|add|show|run`. A plan is an ordered list of manager-authored slices (survey/build/integration, each with goal, evidence pointers, boundaries, checks, binding clauses). Each slice runs as a fresh task whose goal is assembled from its own record plus the plan's one-line context, the survey evidence map and the previous slice's relay card (written by script from git); no conversation crosses slices. Slice k starts only after slice k-1 is verified pass (then merged with `--no-ff --signoff`); a failed slice is retried in a fresh session at most twice, then the plan halts. The assembled prompt is measured; over `[plans] slice_prompt_tokens` is an `AK-PLAN-BUDGET` lint, or a refusal with `refuse_over_budget = true`. `plan create --from` copies a proven plan as a template. New error code `AK-PLAN`.
- Smoothness WP3: `agentkit pack --query TEXT [--tokens N] [--out FILE]` builds a code evidence pack: Python chunked by symbol (`ast`), other files by 40-line windows, ranked by RRF over BM25, symbol hits and path hits, packed to the budget with file:line ranges; mount it with `task create --doc FILE`.
- Smoothness WP4: at every segment boundary the task records a resume state (files changed, done/current/next step from the worker's plan, open blockers, why it stopped); on resume the pack puts this RESUME PACK first.
- Smoothness WP5: dispatch lint on `task create` - named warnings `LINT-CHECK`, `LINT-BUDGET`, `LINT-BOUNDARIES`, `LINT-STEPS`, `LINT-WIDE` (brief over `[tasks] lint_goal_tokens`, default 1500) in `lint`; `[tasks] lint = "refuse"` refuses with `AK-LINT`, `"off"` disables.
- Retrieval eval (`python -m eval.retrieval_bench`, 24 memory + 24 code queries): hybrid beats BM25-only on both surfaces (memory recall@5 1.000 vs 0.958, MRR 0.854 vs 0.819; code 0.854 vs 0.833, MRR 0.746 vs 0.631) and a sabotaged hybrid is strictly worse. Memory recall weights recency as a tie-breaker (0.1).
- Manual: compact `--all` view writes str args without a type, flags as `[--x]`, error codes without the `AK-` prefix as one string, and `out` up to 52 characters (full detail stays in `agentkit manual <command>`).
- Dependency: `tree-sitter-language-pack` pinned below 2.0 (2.0.0 removed `get_parser`, breaking symbol reads and the edit syntax gate).

## 0.2.9

Released 2026-12-03.

- Declared worktree links: a project config `[worktree] link = ["node_modules"]` makes task worktrees and verify's clean copy symlink dependency directories from the main checkout. Declared links are environment, never worker changes (a real replacement at the same path is still an ordinary change). Fixes verification for JS/TS projects, where checks previously died in the clean copy with missing-dependency errors.
- Task budgets are visible: `task create` results and `task status` now show the effective budget (including the 30-minute default when no budget is given).
- Memory curator, observer half of skill evolution: curate proposals now include structured observations (correction / thrashing / repetition / skill failure / blind spot, with evidence, scope and confidence) and full skill-change proposals (add/edit/delete). Still proposal-only - the manager verifies and decides.

## 0.2.8

Released 2026-12-03.

- ai-dev-team skills pack: two structural seats adopted from the "Aligning AI Teams" findings (diffusion of responsibility in agent teams). The acceptance seat is now the designated system-level safety lead (owns integration checks, runs or demands the full suite after multi-task chains, answers Tested/Detected/Fixed at every acceptance, may block on system-level grounds); the chief-architect seat gains the coordinator duty (publishes and maintains the standing Safety & Integration Spec); new templates/safety-spec.md.

## 0.2.7

Released 2026-12-03.

- Memory curator: `agentkit memory curate` runs a proposal-only maintenance pass over the project memory store (a worker model reviews task outcomes and the entry inventory, then proposes add/update/delete/noop actions with reasons and an evidence grade). It never writes entries itself; `memory curate --apply FILE` is the manager's explicit approval step. Plus `memory.update_entry` for curator-driven updates.

## 0.2.6

Released 2026-12-02.

- Claude Code backend: agentkit can now drive Claude Code as a worker backend.
- Fix B: `accept` now accepts `--force` and the lock-file flags.
- Fix C: handoff routing fixed, and added an external supervisor process.
- Builtin worker v2: batching prompt, watchdog scaling with productive resets, plan artifact, and a self-test gate.
- Fix D: `learn` writes outcome entries, a persistent FTS memory index, and `dispatch` attaches memory packs with pin suggestions.

Install: default venv moved to `~/workspace/tools/agentkit-026-venv`; the 0.2.5 venv is kept for rollback.
