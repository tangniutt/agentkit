# AGENTS.md — for agents working on this repo

agentkit is a coding tool **for agents**: a thin manager wrapper over vendored
mini-SWE-agent. Read README.md first — it is the manager manual and carries the
benchmark evidence for why the design is this small.

## Rules

- **Never edit `vendor/`** (byte-identical mini-SWE-agent @ eea7bc9, MIT).
  Upgrade = re-vendor + golden replay test. Subclass and override only.
- **Every new layer must earn its place by measurement.** The v0.3.x control
  layers (brakes, budgets, memory, scheduler) measured net-negative
  (16/40 vs bare loop 33/40; 13 empty patches). Help goes on the manager side
  (brief, status, outer acceptance), not by controlling the worker.
- Manager interface contract: single-line JSON on stdout, exit codes
  0/1/2/3, failures carry `reason` + executable `next`, status ≤800 chars,
  terminal states only `done`/`failed`. Don't break it.
- Tests green before merge: `pip install -e .[dev] && pytest -q`.
  Commits signed (`git commit -s`, DCO).
- Licenses: only MIT / Apache-2.0 / BSD code copied, with attribution in
  NOTICE. No secrets in code, tests, logs, or docs. No telemetry, no
  account-rotation / limit-bypass features.
