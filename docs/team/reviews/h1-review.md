---
status: confirmed
version: 1
---

# Code Review: H1 — task create --skill/--doc mounting

Reviewer: supervisor (code-reviewer role), independent of the worker.
Subject: uncommitted diff on feat/h1-skill-doc-mount (agentkit/cli.py,
agentkit/tasks.py, agentkit/manual.py, docs/agent-manual.md,
tests/test_skill_doc_mount.py).

## Process note (read first)

The contracted worker (builtin, gw-deepseek) failed twice with zero edits
(tasks tbf82bf and t2e9be3; see docs/team/testing/h1-dogfood-runs.md). Per the
dev-task contract's escalation rule the supervisor implemented H1 personally.
Reviewer and implementer are therefore the same person in this run — a known
independence compromise of the fallback path, recorded here rather than
hidden. Acceptance (docs/team/acceptance/h1-acceptance.md) compensates with
fresh-evidence checks only.

## Findings

Blocking (found in review, fixed before acceptance):
0. Skill-name path traversal: `--skill <name>` was resolved as
   skills/<name>/SKILL.md without validating the name, so a name with ../
   segments mounted an arbitrary SKILL.md from anywhere on disk into the
   worker brief (reproduced with a planted file under /tmp). The supervisor
   runs the CLI with their own privileges, so impact is limited, but a name
   copied from an untrusted source could pull unintended content into a
   brief and the record would misreport what was mounted. Fixed in
   _mount_reading (names must be a single directory name) with a regression
   test (test_skill_name_traversal_is_rejected).

Non-blocking:
1. Design deviation (accepted): the design pack said "add the two flags to
   the manual SPEC"; in reality SPEC carries no per-flag data — args are
   derived from the live parser (manual.arg_info), so only regeneration of
   docs/agent-manual.md was needed. Recorded here; design intent (manual in
   sync, drift-tested) is met.
2. Manual token budget: the two flags pushed the full manual from 4998 to
   5006 tokens (budget <5000, tests/test_manual.py). Offset by
   meaning-preserving trims in manual.py prose (MODES.direct/delegate,
   COMPRESSION) — full manual now 4996. The budget bar was NOT raised.
3. _mount_reading runs before the git-repo check in create(), so a bad mount
   in a non-git directory reports AK-USAGE before AK-TASK-NOGIT. Harmless
   ordering; left as is.
4. Mounted goal text is also what `task_type` should classify — create()
   deliberately keeps task_type(a.goal) on the original goal. Correct.

## Checklist (code-reviewer skill)

- Standards/style: follows surrounding code (AKError shape, getattr defaults,
  conditional record keys mirror attachments handling). ✔
- Architecture: create-time mounting only; no state-machine, verify, or
  worker changes; dedupe hash now covers the mounted goal text, so tasks
  differing only in mounts do not collide. ✔
- Logic: unknown skill / missing or non-UTF-8 doc raise AK-USAGE before any
  task record or worktree exists (unit-tested); empty mounts return the goal
  unchanged with no record keys (unit-tested). ✔
- Security: doc paths are read from the project tree only at create time by
  the supervisor's own CLI invocation; no new worker-side surface. Skill
  resolution is confined to the package's skills/ directory (finding 0).
- Tests: 5 new unit tests; manual suite green after budget trims. ✔
