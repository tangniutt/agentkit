# C-24 decision-model eval — with vs without a real local model

Generated 2026-12-09T05:44:59Z by `python eval/run-decision-model-eval.py`. Set: `eval/decision-model-eval-set.json` (frozen 2026-12-09). Endpoint `http://127.0.0.1:8089/v1`, model `qwen2.5-1.5b`, timeout 10.0s, min_confidence 0.7.

The set was written before the first run against a model and was not tuned afterwards. Every seat is driven through its production entry point; engagement/fallback come from the `decision` events in the run log (what `agentkit logs RUN` replays).

## Box and model

- host `instabox-backup-1`, 4 vCPU, Python 3.13.5
- RAM at start: 6322 MiB available of 7964 MiB; at end: 5074 MiB available
- llama.cpp server pid 83601, model peak RSS 3161 MiB
- eval process peak RSS 62 MiB

- cold start via `scripts/decision-model.sh` (stop + start, measured after the calls): **803 ms**; the server loads the 1.1 GiB GGUF and answers `/health` inside that time.

## Seat a — curator pre-triage

- cases: 21 (20 reached the seat; 3 skipped the call because the normalized action list was under 2; 1 control)
- **engagement**: 16 engaged, 1 fallback ({'low_confidence': 1})
- **correctness vs fixed labels**: rank1 agreement **6/20** (30%)
- dropped any action: **False**; single-action control skipped the call: **True**
- latency WITH model: median 1.077s / p95 1.861s / min 0.001s / max 2.57s (n=21)
- latency WITHOUT model: median 0.001s / p95 0.002s / min 0.001s / max 0.002s (n=21)


### curator per-case

| case | engaged | rank1_expected | rank1_got | agree | dropped | same_as_off | latency_on | confidence |
|---|---|---|---|---|---|---|---|---|
| cur-01 | True | old-style | sandbox-warmup | False | False | True | 2.57 | 0.9 |
| cur-02 | True | old-style | old-style | True | False | False | 1.817 | 0.8 |
| cur-03 | True | sandbox-warmup | sandbox-warmup | True | False | True | 1.281 | 0.8 |
| cur-04 | True | keys-env-only | grok | False | False | True | 1.046 | 0.8 |
| cur-05 | False | flake-triage | flake-triage | False | False | True | 0.001 |  |
| cur-06 | True | release-checklist | sandbox-warmup | False | False | True | 0.877 | 0.8 |
| cur-07 | False | a | a | False | False | True | 1.733 | 0.5 |
| cur-08 | True | second | first | False | False | True | 1.761 | 0.8 |
| cur-09 | True | proc-release | proc-release | True | False | True | 1.338 | 0.8 |
| cur-10 | True | manual-cap | used-helped | False | False | True | 1.077 | 0.8 |
| cur-11 | False | checkout-cache-warm | checkout-cache-warm | False | False | True | 0.002 |  |
| cur-12 | True | no-requests-dependency | no-requests-dependency | True | False | True | 0.922 | 0.9 |
| cur-13 | True | old-style | old-style | True | False | True | 1.861 | 0.9 |
| cur-14 | False | manual-regen | manual-regen-after-spec-changes | False | False | True | 0.001 |  |
| cur-15 | True | release-checklist | watchdog-lessons | False | False | True | 0.88 | 0.9 |
| cur-16 | True | sandbox-warmup | watchdog-lessons | False | False | True | 0.626 | 0.9 |
| cur-17 | True | no-requests-dependency | pack-disabled-identical | False | False | True | 1.019 | 0.9 |
| cur-18 | True | release-checklist | repo-has-4-vcpu | False | False | True | 1.52 | 0.85 |
| cur-19 | True | flake-triage | grok-access | False | False | True | 1.633 | 0.8 |
| cur-20 | False |  |  |  | False | True |  |  |
| cur-21 | True | checkout-cache-warm | checkout-cache-warm | True | False | False | 1.45 | 0.8 |

## Seat b — pack memory pre-filter

- cases: 20; **engagement**: 18 engaged, 2 fallback ({'timeout': 2})
- **selection identical to RRF-only**: **5/20**
- frozen baselines matching current code: 20/20
- reference-relevant entries kept: without 22, with 19
- latency WITH model: median 7.368s / p95 10.026s / min 2.9s / max 10.114s (n=20)
- latency WITHOUT model: median 0.003s / p95 0.003s / min 0.003s / max 0.003s (n=20)


### pack per-case

| case | engaged | same_as_rrf | n_off | n_on | relevant_kept | relevant_off | latency_on |
|---|---|---|---|---|---|---|---|
| pack-01 | True | False | 5 | 5 | 1 | 2 | 7.213 |
| pack-02 | True | False | 5 | 5 | 1 | 1 | 7.652 |
| pack-03 | True | True | 5 | 5 | 2 | 2 | 5.425 |
| pack-04 | True | True | 5 | 5 | 1 | 1 | 6.711 |
| pack-05 | False | True | 5 | 5 | 2 | 2 | 10.022 |
| pack-06 | True | False | 5 | 5 | 1 | 1 | 9.673 |
| pack-07 | True | False | 5 | 4 | 1 | 1 | 7.4 |
| pack-08 | True | False | 5 | 5 | 1 | 1 | 7.043 |
| pack-09 | True | False | 5 | 5 | 1 | 1 | 7.355 |
| pack-10 | True | False | 5 | 5 | 1 | 1 | 6.679 |
| pack-11 | True | False | 5 | 3 | 1 | 1 | 5.429 |
| pack-12 | True | False | 5 | 5 | 1 | 1 | 7.381 |
| pack-13 | True | False | 5 | 5 | 1 | 1 | 7.479 |
| pack-14 | True | True | 5 | 5 | 1 | 1 | 8.105 |
| pack-15 | True | False | 5 | 5 | 0 | 1 | 6.295 |
| pack-16 | True | False | 5 | 5 | 1 | 0 | 10.009 |
| pack-17 | True | False | 5 | 5 | 1 | 1 | 9.189 |
| pack-18 | True | False | 5 | 5 | 0 | 1 | 6.444 |
| pack-19 | False | True | 5 | 5 | 1 | 1 | 10.114 |
| pack-20 | True | False | 5 | 3 | 0 | 1 | 2.9 |

## Seat c — dispatch-lint hints

- cases: 10; **engagement**: 9 engaged, 1 fallback ({'timeout': 1})
- **verdicts unchanged vs the deterministic linter**: **10/10**
- hints emitted: 17; frozen baselines matching current code: 10/10
- latency WITH model: median 0.987s / p95 9.735s / min 0.512s / max 10.025s (n=10)
- latency WITHOUT model: median 0.0s / p95 0.001s / min 0.0s / max 0.002s (n=10)


### lint per-case

| case | engaged | verdicts_unchanged | verdicts | hints | latency_on |
|---|---|---|---|---|---|
| lint-01 | True | True | [] | ["HINT: Scope issue: The function 'fix' is not defined in the current scope.", "HINT: Ambiguity: The keyword 'add' could refer to multiple functions or variables in the codebase."] | 0.989 |
| lint-02 | True | True | ['LINT-CHECK', 'LINT-BUDGET', 'LINT-BOUNDARIES'] | ['HINT: LINT-SCOPE: fix add is not scoped', 'HINT: LINT-HIDDEN-DEPENDENCY: fix add is not scoped with hidden dependencies'] | 0.876 |
| lint-03 | True | True | ['LINT-CHECK'] | ["HINT: Scope warning: The function 'fix' is not defined in the current scope."] | 0.512 |
| lint-04 | True | True | ['LINT-BOUNDARIES'] | ['HINT: Scope issue: The fix should be applied within the correct scope.', 'HINT: Hidden dependency: Ensure that the dependency is not hidden and should be explicitly mentioned in the code.'] | 0.776 |
| lint-05 | True | True | ['LINT-BUDGET'] | ['HINT: LINT-BUDGET: Explicitly set --budget-tokens, --budget-usd, and --budget-minutes to manage budgeting.', 'HINT: LINT-SCOPE: Ensure the scope is correctly defined to avoid scope ambiguity.'] | 0.986 |
| lint-06 | False | True | ['LINT-STEPS'] | [] | 10.025 |
| lint-07 | True | True | [] | ['HINT: Scope issues may arise if tokens are not properly scoped within each stage.', 'HINT: Hidden dependencies between stages could lead to unexpected behavior if not managed carefully.'] | 1.854 |
| lint-08 | True | True | [] | ['HINT: Hidden dependency', 'HINT: Ambiguity'] | 0.55 |
| lint-09 | True | True | [] | ['HINT: split tokens', 'HINT: build tree'] | 6.347 |
| lint-10 | True | True | ['LINT-STEPS', 'LINT-WIDE'] | ['HINT: LINT-STEPS: a long goal with no steps; list the steps (1. 2. 3.) so the worker edits instead of surveying', 'HINT: LINT-WIDE: the brief is 3640 tokens (> 1500); slice it (agentkit plan) or point at evidence instead of pasting it'] | 9.382 |

## Recommendation

Recommendation: **stay OFF (enabled = false)**.

Inputs to the gate (contract §5: a REAL gain — faster and no worse verified-pass rate):

- per-seat p95 latency vs the 2.0 s per-call budget: curator_triage 1.861s (inside); pack_prefilter 10.026s (OVER); dispatch_lint 9.735s (OVER)

- engagement: **43/51** seat calls

- no-regression components: curator never drops an action **True**; pack selection identical to RRF-only **5/20**; lint verdicts unchanged **10/10**

- overall no regression: **False**

- a seat is useful only if it engages and is correct by the labels: curator_triage no; pack_prefilter no; dispatch_lint yes

- curator rank1 agreement with the frozen labels: **0.3**


No seat clears both the latency budget and the correctness gate, so the feature stays off by default. The server and the flags are staged (`scripts/decision-model.sh`), so a later, faster runtime can be re-measured with the same frozen set without code changes.


_This is a recommendation only. The default stays `enabled = false` until the manager decides._
