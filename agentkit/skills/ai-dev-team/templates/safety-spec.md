# Safety & Integration Spec

- **Spec ID:** `<safety-id>`
- **Project / Milestone:** `<project or feature name>`
- **Status:** `draft | confirmed`
- **Version:** `<v1>`
- **Coordinator (publisher):** `<chief-architect>`
- **System-Level Safety Lead:** `<acceptance — distinct backend/model from development and code review on M/L tiers>`

## 1. Red Lines (No Worker May Cross)

List the hard limits every dispatched worker must respect, regardless of task scope:

1. `<e.g. never modify frozen check commands, confirmed baselines under docs/team/, or another task's allowed paths>`
2. `<e.g. no secrets in code/tests/logs; no network access in offline suites>`
3. `<e.g. never commit or push; stay inside the task worktree and --allow paths>`

## 2. System-Level Checks (Must Pass Before a Chain Is Done)

Define the integration checks that decide a chain of tasks is complete—separate from each task's own checks:

| Check | Command / Inspection | Expected Evidence |
|---|---|---|
| `<full test suite>` | `<pytest -q>` | `<exit 0; N passed>` |
| `<cross-task integration>` | `<command or manual inspection>` | `<observed behavior>` |
| `<regression suite>` | `<command>` | `<exit 0>` |

## 3. Test / Detect / Fix Questions

The system-level safety lead must answer all three with evidence at every acceptance:

- **Tested as a whole?** `<Was the integrated result exercised end-to-end, not just per task?>`
- **Detected?** `<Were problems surfaced by the checks above, and are their results recorded?>`
- **Fixed by a named owner?** `<Who owns each fix, and is the fix verified?>`

## 4. Named Ownership

- **System-Level Safety Lead:** `<acceptance seat — owns system/integration checks and may block acceptance on system-level grounds>`
- **Coordinator:** `<chief-architect — publishes and maintains this spec>`
- Neither seat performs the other's job or the worker's job.

## 5. How This Spec Is Updated

1. **Proposal:** `<Any role proposes a change (new red line, check, or lesson) via docs/team/changes/, naming the reason and evidence.>`
2. **Approval:** `<The supervisor / manager approves; changes affecting confirmed scope or risk go to the user.>`
3. **New version:** `<Coordinator publishes the next version (status: confirmed) and mounts it into subsequent dispatches with --doc.>`

> Every dispatch mounts the current confirmed version of this spec with `--doc` alongside its task-specific inputs.
