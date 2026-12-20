---
name: manager-dispatch
description: "The manager's dispatch discipline: grade the task, write the five-piece brief, demand baseline-failing acceptance, steer files-first when a worker stalls, and attribute every gap to dispatch or worker afterwards. Use whenever creating, steering, resuming, or reviewing a worker task."
seat: manager
---

# Manager Dispatch

## Mission

Most worker failures are dispatch failures. The worker can only execute the task it
was actually given: a vague brief produces exploration, a missing boundary produces
scope damage, and an acceptance check that already passes produces nothing. The
manager owns the contract; the worker owns the typing.

## Grade before dispatching

- Simple, mechanical, fully-named work gets a light brief.
- Long or design-heavy work MUST carry the full package below. The bigger the task,
  the more of its thinking the manager does up front — that is the job.

## The five-piece brief

1. **Skills** — mount the skills the task needs (`task create --skill`); a mounted
   skill the worker never receives teaches nothing.
2. **Memory** — a context pack of relevant prior outcomes and lessons, selected for
   THIS task, not the whole memory dumped in.
3. **Work content** — step-level instructions with exact file and line anchors,
   in execution order. "Implement the feature" is not work content.
4. **Boundaries** — an allow list of paths the worker may touch, plus explicit
   don'ts (frozen files, no commits, no credential handling).
5. **Acceptance** — deliverable-shaped checks the manager will run independently.

Plus, always: an explicit time budget on every dispatch and resume (never rely on
a silent default), and the brief stored in durable project storage — never in a
temp directory that a machine restart wipes.

## Acceptance discipline

- **Checks must fail at baseline.** Run the acceptance check on the unchanged tree
  before dispatching: if it passes, it proves nothing and the task's verdict will
  be invalid. When no existing check fails, prescribe a not-yet-existing test or
  artifact as the check.
- **The acceptance command must resolve in the baseline.** Extract the exact path
  or node id from the acceptance command and run it in the unmodified baseline
  with the same interpreter/venv: it must fail on assertion/behaviour, not on
  collection (`file or directory not found`). If it cannot resolve, repair the
  brief before dispatch — point it at an existing file, or make creating that
  file an explicit deliverable. Four dispatches burned rounds on unresolvable
  acceptance commands and landed `changed: (none)`; that is a dispatch fault.
- **Cite task verdicts by segment, never by task id alone.** One task id can
  carry several segments with different verdicts; check which segment a verdict
  belongs to before treating it as evidence.
- Only independent verification counts as success. A worker's self-report, a
  summary, or a green-looking log is a claim, not evidence. The manager re-runs
  the checks, reads the diff, and spot-reads the code before accepting.
- The reviewer is never the worker.

## Evidence packs beat exploration

Workers burn rounds rediscovering the codebase. Before dispatching, the manager
(or a cheap scout pass) digests the relevant code — a file:line map plus the key
passages — into the brief or an attached document. A worker that starts with the
right code in hand starts editing in its first rounds; a worker sent in blind
spends its budget on grep. (Measured: one task spent 15 rounds with zero file
edits while exploring; after a files-first steer with an exact order, it produced
the deliverable immediately.)

## Steering a stalled worker

Rounds without file edits are the stall signal. Steer with a fixed file order —
one file at a time, every round ends with a file edit, first edit within the
current round. Name the files; do not re-explain the whole task. If the worker is
at its budget or round cap, do not resume it into the same wall: checkpoint-land
its worktree onto the main line and split the remainder into a fresh task (fresh
worktrees branch from the main line, so unlanded work is invisible to them).

## After every task

Attribute each gap: dispatch fault or worker fault? Exploration starvation,
missing context, and mushy acceptance are dispatch faults — write them back into
this skill's lessons or the project dispatch guide so the next dispatch is better.
Capability failures are worker faults — they justify escalating the model tier;
infrastructure failures (quota, network, gateway) are neither, and never count as
a capability verdict.

## Anti-patterns

- Dispatching to "see what the worker comes up with" on a design-heavy task.
- A check command that passes before any work is done.
- Resuming a capped task repeatedly instead of splitting it.
- Finishing the worker's task yourself because it is faster — the manager's
  tokens and attention are the scarcest resource in the system; brief, verify,
  accept, report.
- Grading generously: check for missing parts as well as extra ones, and verify
  against the original requirement, not against the worker's summary of it.
