# C-24 decision-model eval — with vs without a real local model

Generated 2026-12-09T06:27:40Z by `python eval/run-decision-model-eval.py`. Set: `eval/decision-model-eval-set.json` (frozen 2026-12-09). Endpoint `http://127.0.0.1:8089/v1`, model `qwen2.5-1.5b`, timeout 2.0s, min_confidence 0.7.

The set was written before the first run against a model and was not tuned afterwards. Every seat is driven through its production entry point; engagement/fallback come from the `decision` events in the run log (what `agentkit logs RUN` replays).

## Box and model

- host `instabox-backup-1`, 4 vCPU, Python 3.13.5
- RAM at start: 6375 MiB available of 7964 MiB; at end: 5820 MiB available
- llama.cpp server pid 93061, model peak RSS 2464 MiB
- eval process peak RSS 62 MiB

- cold start via `scripts/decision-model.sh` (stop + start, measured after the calls): **778 ms**; the server loads the 1.1 GiB GGUF and answers `/health` inside that time.

## Seat a — curator pre-triage

- cases: 21 (20 reached the seat; 3 skipped the call because the normalized action list was under 2; 1 control)
- **engagement**: 14 engaged, 3 fallback ({'timeout': 2, 'low_confidence': 1})
- **correctness vs fixed labels**: rank1 agreement **5/20** (25%)
- dropped any action: **False**; single-action control skipped the call: **True**
- latency WITH model: median 1.074s / p95 2.009s / min 0.001s / max 2.012s (n=21)
- latency WITHOUT model: median 0.001s / p95 0.003s / min 0.001s / max 0.01s (n=21)


### curator per-case

| case | engaged | rank1_expected | rank1_got | agree | dropped | same_as_off | latency_on | confidence |
|---|---|---|---|---|---|---|---|---|
| cur-01 | False | old-style | sandbox-warmup | False | False | True | 2.012 |  |
| cur-02 | False | old-style | old-style | False | False | True | 2.009 |  |
| cur-03 | True | sandbox-warmup | sandbox-warmup | True | False | True | 1.285 | 0.8 |
| cur-04 | True | keys-env-only | grok | False | False | True | 1.039 | 0.8 |
| cur-05 | False | flake-triage | flake-triage | False | False | True | 0.001 |  |
| cur-06 | True | release-checklist | sandbox-warmup | False | False | True | 0.862 | 0.8 |
| cur-07 | False | a | a | False | False | True | 1.737 | 0.5 |
| cur-08 | True | second | first | False | False | True | 1.786 | 0.8 |
| cur-09 | True | proc-release | proc-release | True | False | True | 1.347 | 0.8 |
| cur-10 | True | manual-cap | used-helped | False | False | True | 1.074 | 0.8 |
| cur-11 | False | checkout-cache-warm | checkout-cache-warm | False | False | True | 0.001 |  |
| cur-12 | True | no-requests-dependency | no-requests-dependency | True | False | True | 0.932 | 0.9 |
| cur-13 | True | old-style | old-style | True | False | True | 1.835 | 0.9 |
| cur-14 | False | manual-regen | manual-regen-after-spec-changes | False | False | True | 0.001 |  |
| cur-15 | True | release-checklist | watchdog-lessons | False | False | True | 0.892 | 0.9 |
| cur-16 | True | sandbox-warmup | watchdog-lessons | False | False | True | 0.609 | 0.9 |
| cur-17 | True | no-requests-dependency | pack-disabled-identical | False | False | True | 1.008 | 0.9 |
| cur-18 | True | release-checklist | repo-has-4-vcpu | False | False | True | 1.506 | 0.85 |
| cur-19 | True | flake-triage | grok-access | False | False | True | 1.61 | 0.8 |
| cur-20 | False |  |  |  | False | True |  |  |
| cur-21 | True | checkout-cache-warm | checkout-cache-warm | True | False | False | 1.426 | 0.8 |

## Seat b — pack memory pre-filter

- cases: 20; **engagement**: 0 engaged, 20 fallback ({'timeout': 20})
- **selection identical to RRF-only**: **20/20**
- frozen baselines matching current code: 20/20
- reference-relevant entries kept: without 22, with 22
- latency WITH model: median 2.026s / p95 2.036s / min 2.012s / max 2.107s (n=20)
- latency WITHOUT model: median 0.007s / p95 0.007s / min 0.002s / max 0.007s (n=20)


### pack per-case

| case | engaged | same_as_rrf | n_off | n_on | relevant_kept | relevant_off | latency_on |
|---|---|---|---|---|---|---|---|
| pack-01 | False | True | 5 | 5 | 2 | 2 | 2.012 |
| pack-02 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-03 | False | True | 5 | 5 | 2 | 2 | 2.024 |
| pack-04 | False | True | 5 | 5 | 1 | 1 | 2.027 |
| pack-05 | False | True | 5 | 5 | 2 | 2 | 2.031 |
| pack-06 | False | True | 5 | 5 | 1 | 1 | 2.03 |
| pack-07 | False | True | 5 | 5 | 1 | 1 | 2.032 |
| pack-08 | False | True | 5 | 5 | 1 | 1 | 2.027 |
| pack-09 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-10 | False | True | 5 | 5 | 1 | 1 | 2.022 |
| pack-11 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-12 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-13 | False | True | 5 | 5 | 1 | 1 | 2.031 |
| pack-14 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-15 | False | True | 5 | 5 | 1 | 1 | 2.016 |
| pack-16 | False | True | 5 | 5 | 0 | 0 | 2.027 |
| pack-17 | False | True | 5 | 5 | 1 | 1 | 2.031 |
| pack-18 | False | True | 5 | 5 | 1 | 1 | 2.027 |
| pack-19 | False | True | 5 | 5 | 1 | 1 | 2.107 |
| pack-20 | False | True | 5 | 5 | 1 | 1 | 2.018 |

## Seat c — dispatch-lint hints

- cases: 10; **engagement**: 7 engaged, 3 fallback ({'timeout': 3})
- **verdicts unchanged vs the deterministic linter**: **10/10**
- hints emitted: 14; frozen baselines matching current code: 10/10
- latency WITH model: median 1.147s / p95 2.023s / min 0.458s / max 2.027s (n=10)
- latency WITHOUT model: median 0.0s / p95 0.001s / min 0.0s / max 0.002s (n=10)


### lint per-case

| case | engaged | verdicts_unchanged | verdicts | hints | latency_on |
|---|---|---|---|---|---|
| lint-01 | True | True | [] | ["HINT: Scope issue: The function 'fix' is not defined in the current scope.", "HINT: Ambiguity: The keyword 'add' is used but could refer to multiple functions or methods in the codebase."] | 1.024 |
| lint-02 | True | True | ['LINT-CHECK', 'LINT-BUDGET', 'LINT-BOUNDARIES'] | ['HINT: LINT-CHECK: no --check; the verifier has nothing to run', 'HINT: LINT-BUDGET: no explicit --budget-tokens/--budget-usd/--budget-minutes (the default applies)'] | 1.27 |
| lint-03 | True | True | ['LINT-CHECK'] | ["HINT: Scope warning: The function 'fix' is not defined in the current scope.", "HINT: Ambiguity warning: The function 'fix' could be used in multiple places, leading to potential errors in the future."] | 0.827 |
| lint-04 | True | True | ['LINT-BOUNDARIES'] | ['HINT: Scope issue', 'HINT: Ambiguity'] | 0.458 |
| lint-05 | True | True | ['LINT-BUDGET'] | ['HINT: LINT-BUDGET: Explicitly set --budget-tokens, --budget-usd, and --budget-minutes to control the budget.', 'HINT: LINT-SCOPE: Ensure the scope is correctly defined for the fix command.'] | 1.006 |
| lint-06 | False | True | ['LINT-STEPS'] | [] | 2.012 |
| lint-07 | True | True | [] | ['HINT: Scope: Ensure that each stage is self-contained and does not depend on the results of other stages.', 'HINT: Hidden dependency: Avoid using variables or functions from previous stages in the current stage to prevent unintended side effects.'] | 1.825 |
| lint-08 | True | True | [] | ['HINT: Use a conditional statement to check if the file is calc.py before modifying it.', 'HINT: Consider using a more descriptive variable name for the file to avoid ambiguity.'] | 0.755 |
| lint-09 | False | True | [] | [] | 2.017 |
| lint-10 | False | True | ['LINT-STEPS', 'LINT-WIDE'] | [] | 2.027 |

## Recommendation

Recommendation: **stay OFF (enabled = false)**.

Inputs to the gate (contract §5: a REAL gain — faster and no worse verified-pass rate):

- per-seat p95 latency vs the 2.0 s per-call budget: curator_triage 2.009s (OVER); pack_prefilter 2.036s (OVER); dispatch_lint 2.023s (OVER)

- engagement: **21/51** seat calls

- no-regression components: curator never drops an action **True**; pack selection identical to RRF-only **20/20**; lint verdicts unchanged **10/10**

- overall no regression: **True**

- a seat is useful only if it engages and is correct by the labels: curator_triage no; pack_prefilter no; dispatch_lint yes

- curator rank1 agreement with the frozen labels: **0.25**


No seat clears both the latency budget and the correctness gate, so the feature stays off by default. The server and the flags are staged (`scripts/decision-model.sh`), so a later, faster runtime can be re-measured with the same frozen set without code changes.


_This is a recommendation only. The default stays `enabled = false` until the manager decides._
