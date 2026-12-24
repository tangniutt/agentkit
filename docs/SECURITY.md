# Security principles

## Secrets never reach the worker

- The model API key is captured before launch, then the worker
  environment is scrubbed: every `*_API_KEY`, `*_TOKEN`, `*_SECRET`
  variable is removed from what worker bash can see.
- No secrets in code, tests, logs, or docs. Status output carries
  paths and diffstats only, never worker free text that could echo a
  credential back to the manager.
- The tool holds no accounts and does no telemetry, account rotation,
  or limit bypass.

## Isolation

- Each run works in its own git worktree (or docker container); the
  source repo is never modified by a run.
- The janitor only deletes its own run dirs/worktrees (marker-checked,
  symlink-refusing whitelist). Nothing else on disk is touched.
- Docker runs are killed with their container; no orphan containers.

## Acceptance cannot be gamed by editing tests

Outer acceptance applies the patch to a clean checkout, then restores
protected paths to baseline before running checks. A worker that edits
tests to pass gains nothing — the edits are reverted, not detected and
argued about. The audit cheating samples (issue #56) are the gate for
this behavior.

## Supply chain

- Only MIT / Apache-2.0 / BSD code is copied, with attribution in
  NOTICE. No-license code is never copied; GPL is not taken by default.
- Vendored mini-SWE-agent is byte-identical to upstream, so its
  provenance is auditable by diff.
- Prior-art checks before building are read-only: strangers' code is
  never run outside an isolated environment without credentials.

## Reporting

Security issues: open a GitHub issue without exploit details, or
contact the maintainer through the repository. There is no bounty;
this is a free open-source tool.
