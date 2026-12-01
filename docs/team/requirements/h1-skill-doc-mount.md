---
status: confirmed
version: 1
---

# Requirements: H1 — task create --skill / --doc mounting

Source: docs/ai-dev-team-design.md section 5 (hook H1), approved by the project
owner 2026-12-02. This run also dogfoods the ai-dev-team flow itself.

## Problem

`task create --attach` mounts images only. A supervisor who wants the worker to
follow a bundled skill (e.g. code-reviewer discipline) or a confirmed project
document (requirements/design) has no first-class way to put that text in front
of the worker; today it must be pasted into the goal by hand, untracked.

## Requirements

1. `agentkit task create` accepts `--skill <name>` (repeatable) and
   `--doc <path>` (repeatable).
2. `--skill` resolves against the bundled skills shipped in the package
   (`agentkit/skills/<name>/SKILL.md`). Unknown name = usage error at create
   time; no task is created.
3. `--doc` takes a path relative to the project root; the file must exist and
   be readable UTF-8 text. Missing/unreadable = usage error at create time.
4. The full text of each mounted skill and doc is placed in a clearly marked
   MUST-READ section at the head of the brief the worker receives, in the
   order given (skills first, then docs).
5. The task record stores what was mounted: for skills, name + content version
   (sha256 of the SKILL.md, first 12 hex chars); for docs, the path as given.
6. Mounting is optional and additive: task create without the new flags behaves
   exactly as before.
7. The new flags are documented in the manual SPEC (manual.py) and the
   generated docs/agent-manual.md is regenerated.

## Out of scope

- No skill loader/engine changes beyond create-time mounting; no runtime
  skill registry, no versioning scheme beyond the content hash.
- No changes to the task state machine, verify, or accept paths.
- External (non-bundled) skill directories are not resolved in H1.

## Acceptance criteria

- A1: `task create "goal" --skill acceptance --doc docs/team/tasks/h1-dev-task.md`
  succeeds; the created task's stored goal begins with a MUST-READ section
  containing the acceptance skill text and this repo's doc text.
- A2: `task create "goal" --skill no-such-skill` fails with AK-USAGE and
  creates no task; same for `--doc missing.md`.
- A3: The task record (task.json) lists mounted skills with name+version and
  docs with paths.
- A4: tests/test_manual.py passes (SPEC and generated manual in sync).
- A5: Existing task-create behavior is unchanged when the flags are absent
  (existing test suite: no new failures vs the pristine-main baseline).
