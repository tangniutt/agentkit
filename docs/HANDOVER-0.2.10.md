# HANDOVER — 0.2.10 release chain (read this first)

Written 2026-12-09 by the manager (Muse) for the incoming engineer/model who
takes over the 0.2.10 chain. Everything below is verified against the
repository state at the time of writing; where something is NOT verified, it
says so explicitly. Read `AGENTS.md` first for the project's own rules, then
this file, then the contract for the step you are working on.

## The mission

Ship **0.2.10** (next release after 0.2.9) containing five changes, in this
order, then push → cut the release → install as default → STOP. After the
install, the owner runs a production acceptance exam (real end-to-end runs of
every feature; no code-reading-only sign-off). Do not start the exam yourself.

| # | Step | Status |
|---|------|--------|
| 1 | MCP grants | **DONE, landed on main** (`d0ee15a`), manager-verified: 825 passed / 6 known env failures / 100 skipped |
| 2 | Round-limit removal | **DONE, landed on main** (`5a2a149`), manager re-verified the specified six-file set: 231 passed |
| 3 | Script sedimentation | **IN PROGRESS — you are here.** WIP committed on `feat/script-sedimentation` (`8c3d70a`), unverified, see below |
| 4 | Prompt condenser + C-22 memory v2 | Design done and registered; **no code yet**. Docs on branch `docs/c22-registration` (`415a5b1`); contracts in `docs/chain/` |
| 5 | Smoothness package (revised) | Not started. Contract in `docs/chain/contract-smoothness-xerj-retrieval.md` (read the C-22 amendments at its end) |
| 6 | Push all → release 0.2.10 → install as default → STOP | Push of steps 1–3 + docs already done 2026-12-09; release/install remain |

## Branches on GitHub (tangniutt/agentkit)

- `main` = `5a2a149` — steps 1+2 landed and verified. Nothing else is on main.
- `feat/script-sedimentation` = `8c3d70a` — step 3 WIP (one commit on top of
  main). This is the branch to continue.
- `docs/c22-registration` = `415a5b1` — step 4's first slice (docs only):
  C-22 registered in `docs/v1.0-baseline.md` §10 + design doc
  `docs/c22-memory-v2-packer.md`. Land it together with step 4.

## Step 3 state — exactly what exists and what is missing

Spec: `docs/chain/contract-script-sedimentation.md` (authoritative; do not
edit the contract).

On disk in the WIP commit (+899/−1 vs main):

- `agentkit/scripts.py` — NEW, 546 lines: registry + lifecycle
  (propose → fixture-verify → store with metadata → run / grant; edit
  invalidates verification; production failure suspends; no credentials).
  **Manager-verified: compiles and imports cleanly.** Nothing more is
  verified about it.
- `agentkit/cli.py` +36, `agentkit/events.py` +7 — CLI surface for scripts.
- `agentkit/manual.py` +20, `docs/errors.md` +7, `tests/test_manual.py` ±1 —
  manual/error-registry sync, **partial**: `docs/agent-manual.md` has NOT
  been regenerated yet, so the manual drift test will fail until you run the
  repo's own regeneration (`agentkit manual --format md > docs/agent-manual.md`,
  see AGENTS.md C-09).
- `tests/test_script_sedimentation.py` — NEW, 282 lines: lifecycle,
  edit-invalidates-verification, suspension, sabotage control.
  **Never yet run to completion by anyone.** Its pass/fail state is unknown.

Still missing (in this order):

1. Run the test file and fix what fails:
   `python -m pytest tests/test_script_sedimentation.py -q`
   (dev setup: `pip install -e .[dev]`, per AGENTS.md).
2. Finish manual + error-registry sync; regenerate `docs/agent-manual.md`.
   Budgets are hard (enforced by tests/test_manual.py): full manual
   < 5000 tokens, per-command < 450, overview < 1900. Trim wording, never
   raise the caps.
3. Acceptance demo, end to end: sediment ONE real repeated operation — a
   gateway health-check + restart (probe `http://127.0.0.1:3000/api/status`,
   restart the local new-api process if down, wait until it answers) — as
   the first stored script, with real fixtures (≥1 edge case, ≥1 failure
   case), and show a deliberately broken variant being REFUSED storage.
   (In the previous work environment the gateway was a local new-api
   instance; adapt the demo target to whatever equivalent local service you
   have — the point is a real operation with real fixtures, not a toy.)
4. Run `tests/test_script_sedimentation.py`, `tests/test_manual.py`,
   `tests/test_mcp_grants.py`, `tests/test_config_validate.py` — all green.
   Then the full suite `python -m pytest tests/ -q`. Known baseline:
   **6 environmental failures** are accepted (llms_install fresh-venv,
   2× sandbox doctor, 2× verify_memory doctor, verify_paths space-paths).
   Anything beyond those is a regression to fix. Reference totals: 0.2.9 =
   807 passed; after step 1 = 825 passed.
5. Report: files changed, demo result, test totals. **Do not merge to main
   until the suite is green** (project rule).

Boundaries for step 3: do not change MCP-grants behavior; scripts never
handle credentials; do not edit the contract file.

## Step 4 — prompt condenser + C-22 (after step 3 lands)

Specs: `docs/chain/contract-prompt-condenser.md` (engine: `pack.py` as the
single prompt exit for all backends; pipeline clean → dedup → BM25 select →
partitioned budgets with CJK-aware token counting → fixed-template render →
protected-token validation; outputs prompt + `pack.json` manifest; CLI
`agentkit pack`; `[pack] enabled=false` must be byte-identical to 0.2.9
behaviour) and `docs/chain/contract-c22-memory-v2.md` (memory v2, merged
into the condenser/smoothness contracts by owner decision — read the merger
note at its end). Phase mapping: C-22 P1 = condenser phase 1; P2 joins
condenser phase 2 + smoothness WP2 (memory fields L0/L1/kind/evidence,
`decisions` category + anchor-forced injection, write-time merge,
used/helped computed from pack.json manifests × acceptance outcomes — NOT
worker self-report; three-way RRF recall FTS BM25 + anchor hits + recency,
k=60); P3 project pages; P4 merges with condenser P4. Embeddings are
conditional only (add only if the eval shows RRF insufficient on
recall@5/MRR). Jaccard ≥0.8 auto-merge additionally requires same kind +
anchor overlap, else proposal-only.

**Three additions ride step 4, in this order** (amendment at the end of the
C-22 contract): (1) write-time secret/privacy scan + masking on all memory
write paths, FIRST, deterministic rules, with an adversarial fixture;
(2) git-history cold-start memory proposals via the curator proposal channel
only (never auto-write); (3) memory time filtering (since/until queries)
with boundary tests. The decision-model idea is parked (P4-optional) — do
not build it.

First slice of step 4 is already done on `docs/c22-registration` (docs
registration). Implementation starts from there.

## Step 5 — smoothness (revised)

Spec: `docs/chain/contract-smoothness-xerj-retrieval.md`. Remaining: WP3
code evidence packs, WP4 resume pack, WP5 dispatch lint. WP2 is replaced by
C-22's three-way RRF (see step 4); WP1 embeddings conditional on eval.
Acceptance: fixed eval set (≥20 memory + ≥20 code queries), hybrid must
beat BM25-only on recall@5 and MRR, sabotage control strictly worse, full
suite green, manual synced.

## Hard rules (owner + project)

- Commits signed: `git commit -s`. Merges `--no-ff --signoff`, only after
  pytest is green.
- Scope frozen to baseline Musts M-01..M-22; new ideas are registered in
  the baseline (§9/§10 change log), not implemented directly. Owner's
  direct orders outrank the freeze.
- Command-surface changes must sync `agentkit/manual.py` SPEC + regenerate
  `docs/agent-manual.md`; new error codes go in `docs/errors.md` and the
  registry in `manual.py`.
- Copy only MIT / Apache-2.0 / BSD code, keep notices, register in NOTICE.
  AGPL sources (e.g. OpenViking) are ideas only, never code.
- Secrets never in code, tests, logs, docs, or commits.
- Verify with real runs, not self-report: a step is done when its tests and
  demo actually ran green in a fresh checkout, not when the code "looks
  right". Acceptance criteria must fail at baseline (before the change) —
  if a check passes on the unmodified code, it proves nothing.
- Work in small slices and commit early: the previous workstations were
  unstable (sessions killed without warning roughly every 20 minutes);
  only what is committed survives. Files-first steering beats long
  exploration: start with the smallest file edit or test run that produces
  evidence, then expand.

## Context that explains oddities

- `--model` semantics: the builtin path takes a config PROFILE name;
  external backends (claude_code etc.) take the RAW model id.
- Memory entries already carry `anchors`, fixed categories, `pinned`,
  `related` — but recall is FTS-only today and anchors are used only for
  staleness, not ranking. That gap is what C-22 closes.
- The worker-death fix (2026-12-03, merge `49666af`) covers the claude_code
  runner only; the same fragile loop remains in Codex/Qoder/Cursor
  backends (known, not part of this chain unless the owner says so).
- Manager skills shipped on main: `agentkit/skills/dispatch-routing` and
  `agentkit/skills/manager-dispatch` — worth reading before dispatching
  sub-workers.

## Release (step 6)

Use the repo's own release machinery (`agentkit release` — see the manual).
Version 0.2.10. After installing as default, verify `agentkit --version`
prints 0.2.10, then STOP and report to the owner. The owner's production
acceptance exam follows; failed items loop back as fix tasks.

— Manager handover, 2026-12-09. Contracts for steps 3–5 are in `docs/chain/`.
