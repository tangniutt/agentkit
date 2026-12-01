# Development Task Contract

- **Task ID:** `<task-id>`
- **Title:** `<Short imperative summary of the verifiable change>`
- **Status:** `draft | confirmed | dispatched | review | done`
- **Owner Role:** `<developer / specialist role>`

## Input Documents

List only `status: confirmed` documents relevant to this task (agents read only these files, never the entire `docs/team/` directory):

- `<docs/team/requirements/<spec>.md @ version>` (`status: confirmed`)
- `<docs/team/architecture/<design>.md @ version>` (`status: confirmed`, sections: `<relevant sections>`)

## Deliverables

List exact files, interfaces, or behaviors this task must produce:

1. `<Target file or module change 1>`
2. `<Target test file or artifact 2>`

## Dependent Tasks

- **Depends On (must be accepted and merged first):** `<task-ids or none>`
- **Blocks (downstream tasks waiting on this deliverable):** `<task-ids or none>`

## Workspace

Each task executes in its own isolated `agentkit` worktree—never run two workers in the same worktree:

- **Worktree / Branch:** `agentkit/<task-id>` (created by `agentkit task create`)
- **Allowed Paths (`--allow`):** `<explicit file/directory globs this task may modify>`
- **Forbidden Paths:** `<frozen check scripts, unrelated modules, docs/team/ confirmed baselines>`

## Required Skills

Load or follow only the skills required for this task:

- `<cost-efficient-ai-development>`
- `<additional role or domain skill, e.g. code-reviewer / qa-engineer / none>`

## Acceptance Checks (Commands)

Freeze these commands before dispatch; workers must never weaken or edit check commands:

- **Baseline Check (expected to fail before implementation, or `--allow-baseline-pass` if new test added):** `<command>`
- **Post-Change Required Checks (`--check`):**
  - `<pytest -q path/to/test_feature.py>`
  - `<typecheck / lint / build command>`
- **Regression Checks:** `<command>`

## Test Requirements

- **New / Updated Unit & Integration Tests:** `<Behaviors and edge cases that must have automated assertions>`
- **Determinism & Isolation:** `<No external network calls, no secret access, clean fixtures>`

## Retry Cap and Routing Budget

Follow `cost-efficient-ai-development` for risk scoring, failure classification, and escalation:

- **Retry Cap:** `<e.g. max 2 worker attempts / max 1 model handoff>` (never retry endlessly)
- **Model Tier / Profile:** `<low | mid | high; distinct reviewer backend required in Phase 6>`
- **Budget Caps:** `tokens: <N> | usd: <N> | minutes: <N>`
- **Escalation Rule:** Escalate model tier only on verified capability failures; pause or fix config on infrastructure/auth errors; escalate design conflicts to `chief-architect` instead of editing the confirmed architecture baseline.

## Execution Constraints

- Read only the listed input documents and directly relevant source/test files before editing.
- Keep diffs minimal and strictly within Allowed Paths; never commit or push.
- Never alter the approved architecture baseline (`docs/team/architecture/`); escalate incompatibilities through the supervisor.
- Worker self-reports do not count as completion; only independent verification and review accept the task.
