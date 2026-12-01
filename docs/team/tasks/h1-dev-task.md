---
status: confirmed
version: 1
---

# Development Task Contract

- **Task ID:** (assigned by agentkit task create)
- **Title:** Implement H1: task create --skill/--doc mounting
- **Status:** confirmed
- **Owner Role:** developer (builtin worker, gw-deepseek)

## Input Documents

- `docs/team/requirements/h1-skill-doc-mount.md` (status: confirmed, v1)
- `docs/team/architecture/h1-design.md` (status: confirmed, v1 — follow its
  Design section exactly: helper `_mount_reading`, MUST-READ format, record
  fields, error codes)

## Deliverables

1. `agentkit/cli.py`: `--skill` / `--doc` (append, default []) on the
   task-create parser, beside `--attach`.
2. `agentkit/tasks.py`: `_mount_reading()` helper + create() wiring per the
   design (AK-USAGE on unknown skill / missing doc; goal prepend; record
   `skills`/`docs` only when non-empty).
3. `agentkit/manual.py`: SPEC for the two flags; regenerate
   `docs/agent-manual.md`.
4. `tests/test_skill_doc_mount.py`: the four unit tests from the design's
   test strategy.

## Dependent Tasks

- **Depends On:** none
- **Blocks:** Phase 6 review / Phase 8 acceptance of the H1 run

## Workspace

- **Worktree / Branch:** created by `agentkit task create`
- **Allowed Paths:** `agentkit/cli.py`, `agentkit/tasks.py`,
  `agentkit/manual.py`, `docs/agent-manual.md`, `tests/test_skill_doc_mount.py`
- **Forbidden Paths:** everything else, including docs/team/ (confirmed
  baselines), agentkit/verify.py, agentkit/worker.py

## Acceptance Checks (Commands)

Frozen before dispatch (run in the worktree):

- `/home/hatch/workspace/tools/agentkit-repo-venv/bin/python -m pytest tests/test_skill_doc_mount.py tests/test_manual.py -q`

## Test Requirements

- The four tests in the design's test strategy, all passing.
- No network, no secrets; use the existing fake-model/temp-repo fixtures.

## Retry Cap and Routing Budget

- **Retry Cap:** 2 worker attempts total (max_handoffs 2)
- **Model Tier / Profile:** high (gw-deepseek)
- **Escalation Rule:** capability failure only -> supervisor implements
  personally; infrastructure errors (429/network) are not capability failures.

## Execution Constraints

- WORK METHOD (mandatory, from the supervisor's proven recipe): read the two
  input documents and the relevant code sections ONCE, then write code in
  small increments — create tests/test_skill_doc_mount.py early, implement
  cli.py + tasks.py next, manual last; run the frozen check command after
  each increment instead of exploring further.
- Minimal diff, strictly within Allowed Paths; never commit or push.
- Do not edit the frozen check commands or weaken any test.
