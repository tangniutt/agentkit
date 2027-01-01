---
name: agentkit-manager
description: How to drive agentkit workers as the manager agent — grading, five-boundary spec, lean briefs, serial dispatch, clean-copy verification, landing, night queue, and the evidence gate for changing these rules. Load before dispatching, verifying, or landing any agentkit worker run.
---

# agentkit manager skill

Audience: the manager agent driving agentkit workers. Not for humans, not for workers.

## Daily loop
1. Grade the task; small fixes skip ceremony.
2. Five-boundary spec before dispatch (business boundary, data structures, interface contracts, impact scope, acceptance criteria). Missing one = no dispatch.
3. Brief <=400 tokens, only what bash cannot find: outcome with contract names/paths pinned, runnable Done-when, blacklist (never whitelist), unfindable facts, assumptions, stuck default. Forbid binary/large-output reads and cap command output — a NUL byte in the prompt killed #73 attempt 1 (step 157) and #75 attempt 1 (step 45), 2026-12-28. Require a WIP commit in the worktree after each item (`git commit -m "WIP #N <slice> itemK"`) so salvage survives any terminal: on 2027-01-01, 8 of 9 non-DONE terminals (6 crash, 1 byte-budget, 1 cooldown wall-kill; the ninth was zero-edit) salvage-landed complete or as a verified gap base from those WIP commits, and slice B still merged via PR #119.
4. Serial is the default: one worker per box in the normal loop, with parallelism across machines/channels. Best-of-N is the deliberate exception — it launches parallel workers via `examples/bestof.py` and picks a winner. Two ad-hoc workers on one free box froze twice (measured 2026-12-26).
5. Explicit wall (60 min default) and fresh idempotent key per retry; retry must change state (capsule note with failure evidence). A wall-kill with zero edits means the slice is too big: split it into independently landable slices before redispatching — a tighter brief alone did not save #83 (two 7200 s zero-edit wall-kills, 2026-12-28; split A/B/C after). Exception: a run frozen by box cooldown is infra, not slice size — check cooldown/wake before dispatch and redispatch the same slice with a fresh key (S1/#96 first run zero-edit wall-kill in cooldown, same slice landed on redispatch, 2026-12-29).
6. Verify yourself on a clean copy of current main: apply patch, full test suite in clean venv. Worker self-report = 0. Hidden checks fail at baseline (run them at baseline to prove). Then adversarially re-attack the fix yourself (reviewer != worker) — self-review caught a default-refuse bypass in #73 that the clean-copy suite passed (2026-12-28).
7. Land immediately: branch, PR mapping each checklist item, merge only on CI green for every supported Python (3.10+3.12), push, close issue pending re-audit. Tag per audit round. (#62-#65 merged CI-red; Python 3.10 collection error went undetected until the #71 re-audit.) Partial-slice PRs/commits must say `Refs #N`, never `fix/close #N`, and verify issue state after merge — slice A auto-closed #83 and S1 auto-closed #96 while slices remained (2026-12-28/29). Version bump: grep hardcoded version assertions into the same PR (v0.4.6 release PR #95 first CI red on exactly that).
8. Night queue: a scheduled manager wakes every 30 min, silent while worker runs or box cools, verifies+lands+dispatches next. Patrol only watches; manager dispatches. Never leave a finished worker unverified overnight.

## Hard lessons (measured)
- Control layers on the worker are net-negative (brakes/condensing/memory): help manager-side (brief, outer acceptance, environment prep, prior-art).
- Patching variants does not converge when the mechanism is wrong: if a subsystem fails external re-audit twice with severe count flat/rising, stop dispatching variant fixes and redesign the trust boundary first (delete the mechanism or move it out of the worker). Acceptance severe went 8 -> 9 across rounds 4-5 despite #83 slices A/B/C all landing CI-green; round 5 switched to exit-code-only acceptance + key-holder proxy (2026-12-29).
- Slow != stuck, zero edits != idle. Wall-clock kill only.
- Acceptance must fail closed: skip/0-test/forged junit/non-pytest = fail.
- Secrets: worker env whitelist, clean-env spawn, redact trajectory; key never in brief/patch/logs.
- Salvage from the worktree `git diff`, never the stored patch.diff — redaction corrupted #82's stored patch (2026-12-28). Salvage must pass the full clean-copy suite (worked #59/#72/#73/#74, rejected #60 attempt). A terminal crash, `model_error`/byte-budget, or wall-kill is not a failed slice until salvage is checked: clean-copy-verify the worktree diff before redispatching anything, and redispatch only the verified gap, never the whole slice — S5 (step 133), #99 (step 110), and #100 (step 137) all terminated on holder byte budget on 2026-12-30 and all landed from salvage (S5 after two fix slices).
- Channel diversity beats angle diversity for best-of-N; quota/429 = infrastructure, not capability.
- Prior-art first for new projects: license gate MIT/Apache/BSD; GPL/ELv2/no-license = read architecture only, never copy, never feed source to workers.
- Route by seat protocol limits, not just quota: a secret-filtered seat (Codex/Pirten) dies reading key-leak tests with fake `sk-` strings — send secret-adjacent issues straight to an unfiltered seat, don't burn a session proving it again (measured #71, 2026-12-27; #72 routed direct).
- One flaky test never blocks a landing alone: rerun it, check it at baseline, record both; block only if it fails deterministically on the patch and passes at baseline (supervisor queue test flaked on #65 and #71, baseline-proven both times).
- Capability-gated paths must be proven in every environment that can take them, not just the box: a probe result has to gate the behavior AND be simulated in tests for the probe-true branch. Repeated zero-edit format/model errors across retries = suspect the worker's bootstrap/environment before the model — probe one real minimal bash call in the worker's exact spawn shape before redispatching. (#112 attempts 3-5 died zero-edit because salvage sandboxing unconditionally added `--unshare-pid` while the box cannot mount fresh procfs, though the probe already measured that; the same flag then broke process-group kill only in CI where proc mount works — PR #117 first CI red on 5 tests the box could not reproduce, 2026-12-31.)

## Daily retro (5 min)
Append to ledger: dispatched/landed/failed, steps, wall, failure class (dispatch-completeness vs infra vs model), one rule change max, only if evidence supports it. Prune rules that stopped paying.

## Evidence gate for skill changes (tan, 2026-12-27)
Every rule needs evidence (measured run, reproduced failure, verified check) — no guessing. An upgrade stays only if it is demonstrably better or leaner; otherwise roll it back. Same bar as code: compare winner or revert.
