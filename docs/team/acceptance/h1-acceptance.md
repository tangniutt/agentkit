---
status: confirmed
version: 1
---

# Acceptance Report: H1 — task create --skill/--doc mounting

Acceptor: supervisor (acceptance role). Evidence before assertions: every
criterion below was re-verified fresh in this run against the integrated
branch feat/h1-skill-doc-mount; worker claims were not used (the contracted
worker produced no code — see docs/team/testing/h1-dogfood-runs.md — and the
supervisor implemented under the contract's escalation rule).

## Criterion-by-criterion verdicts

| # | Criterion (from requirements v1) | Evidence | Verdict |
|---|---|---|---|
| A1 | create with --skill + --doc succeeds; stored goal begins with MUST-READ containing both texts | Live run of the branch CLI: task tfb453c created with `--skill cost-efficient-ai-development --doc docs/team/tasks/h1-dev-task.md`; task.json goal starts with "MUST-READ (mounted by the supervisor...)", contains the full skill text under `----- skill: cost-efficient-ai-development (version 50f99955b589) -----` and the doc text; goal ends with "GOAL:\n<original goal>". (The requirements example named the acceptance skill; that skill ships on the skills branch, so the live check used the bundled skill present on this branch — the mechanism under test is identical, and the unit test pins the version computation against the real file bytes.) | pass |
| A2 | unknown skill / missing doc fail with AK-USAGE and create no task | tests/test_skill_doc_mount.py::test_create_unknown_skill_is_usage_error_and_creates_nothing, ::test_create_missing_doc_is_usage_error_and_creates_nothing, ::test_skill_name_traversal_is_rejected — all pass | pass |
| A3 | task record lists mounted skills (name + version) and docs (paths) | tfb453c task.json: skills == [{"name": "cost-efficient-ai-development", "version": "50f99955b589"}], docs == ["docs/team/tasks/h1-dev-task.md"]; version equals sha256(SKILL.md)[:12] computed independently in the unit test | pass |
| A4 | tests/test_manual.py passes (SPEC/manual in sync) | Full suite run (below) includes test_manual: pass. Full manual is 4996 tokens, inside the <5000 budget, after meaning-preserving prose trims that offset the two new flags (4998 baseline -> 5006 untrimmed -> 4996) | pass |
| A5 | no behavior change without the flags | Unit test ::test_create_without_mounts_is_unchanged passes; full suite: **712 passed / 6 failed / 88 skipped** — the 6 failures are exactly the pre-existing environmental set measured on pristine main (llms_install fresh-venv, sandbox doctor x2, verify doctor x2, space_paths); the branch adds only new passing tests over the fix-branch baseline (708) | pass |

## Overall verdict: pass

H1 is accepted on feat/h1-skill-doc-mount. Delivery (Phase 9) = the
implementation commit + this knowledge-base record on the same branch;
merging to main remains the project owner's call, as with all current
branches.

## Run notes

- Code review (docs/team/reviews/h1-review.md) found and fixed one blocking
  issue before acceptance: skill-name path traversal.
- The dogfood's main product finding is about the worker, not the feature:
  issue #34 (explore-watchdog run-tool bypass; rounds-exhaustion never
  engages auto-retry), filed with transcript evidence.
