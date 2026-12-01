# Defect Report

- **Defect ID:** `<defect-id>`
- **Title:** `<Concise summary of the observed failure>`
- **Status:** `open | in-fix | retesting | closed`
- **Severity:** `critical | high | medium | low` (`critical`/`high` block release and phase transition)
- **Found By:** `<role (e.g. qa-engineer | code-reviewer | acceptance) — session/model id>`
- **Date:** `YYYY-MM-DD`

## Environment

- **Branch / Commit / Worktree:** `<git branch / SHA / task worktree>`
- **Runtime & OS:** `<OS, language/tool versions>`
- **Configuration / Flags:** `<Relevant test config or feature flags, with secrets redacted>`

## Reproduction Steps

Provide minimal, deterministic steps starting from a clean state:

1. `<Setup step or fixture command>`
2. `<Command or action that triggers the failure>`
3. `<Observed failure check>`

## Expected vs Actual

- **Expected (per confirmed spec/design):** `<Behavior defined in docs/team/requirements/ or docs/team/architecture/>`
- **Actual:** `<Observed wrong behavior, crash, or failed assertion>`

## Evidence

Include exact, secret-free verification outputs (exit code, stdout/stderr lines, assertion trace, or `agentkit logs <run-id>` pointer):

```text
<command executed>
<exit code and verbatim error/assertion output>
```

## Linked Task

- **Originating Dev Task:** `<docs/team/tasks/<task-id>.md>`
- **Affected Requirement / Criterion:** `<FR-id / AC-id>`
- **Assigned Fix Task:** `<docs/team/tasks/<fix-task-id>.md or pending dispatch>`
- **Fix Verification Evidence:** `<Re-review and re-test command output required before closing>`
