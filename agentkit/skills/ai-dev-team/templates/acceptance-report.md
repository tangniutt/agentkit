# Final Acceptance Report

- **Report ID:** `<acc-id>`
- **Project / Milestone:** `<project or feature name>`
- **Acceptance Agent:** `<acceptance — distinct backend/model from development and code review on M/L tiers>`
- **Confirmed Inputs Verified:**
  - Requirements: `<docs/team/requirements/<spec>.md @ version>` (`status: confirmed`)
  - Design & Criteria: `<docs/team/architecture/<design>.md @ version>` (`status: confirmed`)
- **Evaluated Commit / Branch:** `<branch @ SHA>`
- **Date:** `YYYY-MM-DD`

## Per-Criterion Verdict Table

Verify every confirmed acceptance criterion directly with fresh command output or inspection—never accept worker self-claims as evidence:

| Criterion | Requirement / Feature | Evidence (Command, Exit Code, Observed Output) | Verdict |
|---|---|---|---|
| `<AC-1: exact criterion>` | `<FR-1>` | `<cmd -> exit 0; observed ...>` | `pass | partial | fail` |
| `<AC-2: exact criterion>` | `<FR-2>` | `<cmd -> exit N; observed ...>` | `pass | partial | fail` |

## Overall Verdict

- **Verdict:** `pass | partial | fail | fix-and-retest`
- **Decision Basis:** `<Concise summary tying the overall verdict to the per-criterion results above>`

> **Gate rule:** Only `pass` clears the gate to Phase 9 (Delivery). Any `partial`, `fail`, or `fix-and-retest` verdict returns the work to the fix loop—never wave it through.

## Required Follow-Ups

List every unresolved item, linked defect/fix task, re-test command, or explicit user approval required before delivery (write `None — cleared for Phase 9 Delivery` only when overall verdict is `pass`):

1. **Blocking Defects / Fix Tasks:** `<docs/team/testing/<defect>.md -> docs/team/tasks/<fix-task>.md>`
2. **Re-Verification Scope:** `<Commands and criteria that must be re-run after fixes>`
3. **High-Risk User Approvals (if applicable):** `<Deployment, data deletion, payment, or credential changes awaiting explicit user sign-off>`
