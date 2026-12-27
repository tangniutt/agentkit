---
name: agentkit-manager
description: How to drive agentkit workers as the manager agent — grading, five-boundary spec, lean briefs, serial dispatch, clean-copy verification, landing, night queue, and the evidence gate for changing these rules. Load before dispatching, verifying, or landing any agentkit worker run.
---

# agentkit manager skill

Audience: the manager agent driving agentkit workers. Not for humans, not for workers.

## Daily loop
1. Grade the task; small fixes skip ceremony.
2. Five-boundary spec before dispatch (business boundary, data structures, interface contracts, impact scope, acceptance criteria). Missing one = no dispatch.
3. Brief <=400 tokens, only what bash cannot find: outcome with contract names/paths pinned, runnable Done-when, blacklist (never whitelist), unfindable facts, assumptions, stuck default.
4. One worker per box, serial. Parallel only across machines/channels. Two workers on one free box froze twice (measured 2026-12-26).
5. Explicit wall (120 min default) and fresh idempotent key per retry; retry must change state (capsule note with failure evidence).
6. Verify yourself on a clean copy of current main: apply patch, full test suite in clean venv. Worker self-report = 0. Hidden checks fail at baseline (run them at baseline to prove).
7. Land immediately: branch, PR mapping each checklist item, merge, push, close issue pending re-audit. Tag per audit round.
8. Night queue: a scheduled manager wakes every 30 min, silent while worker runs or box cools, verifies+lands+dispatches next. Patrol only watches; manager dispatches. Never leave a finished worker unverified overnight.

## Hard lessons (measured)
- Control layers on the worker are net-negative (brakes/condensing/memory): help manager-side (brief, outer acceptance, environment prep, prior-art).
- Slow != stuck, zero edits != idle. Wall-clock kill only.
- Acceptance must fail closed: skip/0-test/forged junit/non-pytest = fail.
- Secrets: worker env whitelist, clean-env spawn, redact trajectory; key never in brief/patch/logs.
- Salvage wall-killed worktree diffs, but they must pass the full clean-copy suite (worked #59, rejected #60 attempt).
- Channel diversity beats angle diversity for best-of-N; quota/429 = infrastructure, not capability.
- Prior-art first for new projects: license gate MIT/Apache/BSD; GPL/ELv2/no-license = read architecture only, never copy, never feed source to workers.

## Daily retro (5 min)
Append to ledger: dispatched/landed/failed, steps, wall, failure class (dispatch-completeness vs infra vs model), one rule change max, only if evidence supports it. Prune rules that stopped paying.

## Evidence gate for skill changes (tan, 2026-12-27)
Every rule needs evidence (measured run, reproduced failure, verified check) — no guessing. An upgrade stays only if it is demonstrably better or leaner; otherwise roll it back. Same bar as code: compare winner or revert.
