# Changelog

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
