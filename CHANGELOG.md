# Changelog

## Unreleased

- Per-task MCP grants for workers (`task create --mcp`).
- Round-limit mechanism removed across all backends; budgets (tokens / USD / minutes) are the only stop.
- Script sedimentation: `agentkit script list|show|verify|store|edit|run|suspend|resume`. Deterministic operations are stored only after their fixtures (success, failure, edge) pass and a broken variant is shown to fail; any edit voids verification; a production failure suspends the script. Runs cost zero model tokens and use the same minimal environment as verification. Demo: `examples/scripts/gateway-health`.
- Memory write-time secret/privacy scan (C-22 addendum 1): every memory write path (add, update, curator apply, automatic learning, curator proposal files) masks credential- and identifier-shaped text with `[MASKED:<rule>]`, reports it (`masked` in the output) and appends it to `.agentkit/logs/memory-masked.jsonl`; 50+ deterministic rules with checksum validation for card and ID numbers.
- Memory time filtering (C-22 addendum 3): `memory list|search --since/--until` take YYYY-MM-DD (whole day, inclusive), an ISO time, or 7d / 2w / 12h; results report the applied `window`.
- Cold-start memory (C-22 addendum 2): `memory curate --from-git [--limit N]` mines git history (commit conventions, sign-off, merge style, co-changing files, hotspots, fix-prone files, test command) into a curator PROPOSAL with evidence per entry; nothing is written until `memory curate --apply`. No model call.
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
