# C-24 decision-model eval — with vs without a real local model

Generated 2026-12-09T06:16:22Z by `python eval/run-decision-model-eval.py`. Set: `eval/decision-model-eval-set.json` (frozen 2026-12-09). Endpoint `http://127.0.0.1:8089/v1`, model `qwen2.5-1.5b`, timeout 2.0s, min_confidence 0.7.

The set was written before the first run against a model and was not tuned afterwards. Every seat is driven through its production entry point; engagement/fallback come from the `decision` events in the run log (what `agentkit logs RUN` replays).

## Box and model

- host `instabox-backup-1`, 4 vCPU, Python 3.13.5
- RAM at start: 6129 MiB available of 7964 MiB; at end: 5545 MiB available
- llama.cpp server pid 92640, model peak RSS 2499 MiB
- eval process peak RSS 62 MiB

- cold start via `scripts/decision-model.sh` (stop + start, measured after the calls): **775 ms**; the server loads the 1.1 GiB GGUF and answers `/health` inside that time.

## Seat a — curator pre-triage

- cases: 21 (20 reached the seat; 3 skipped the call because the normalized action list was under 2; 1 control)
- **engagement**: 14 engaged, 3 fallback ({'timeout': 2, 'low_confidence': 1})
- **correctness vs fixed labels**: rank1 agreement **5/20** (25%)
- dropped any action: **False**; single-action control skipped the call: **True**
- latency WITH model: median 1.04s / p95 2.013s / min 0.001s / max 2.022s (n=21)
- latency WITHOUT model: median 0.001s / p95 0.002s / min 0.001s / max 0.006s (n=21)


### curator per-case

| case | engaged | rank1_expected | rank1_got | agree | dropped | same_as_off | latency_on | confidence |
|---|---|---|---|---|---|---|---|---|
| cur-01 | False | old-style | sandbox-warmup | False | False | True | 2.013 |  |
| cur-02 | False | old-style | old-style | False | False | True | 2.022 |  |
| cur-03 | True | sandbox-warmup | sandbox-warmup | True | False | True | 1.273 | 0.8 |
| cur-04 | True | keys-env-only | grok | False | False | True | 1.04 | 0.8 |
| cur-05 | False | flake-triage | flake-triage | False | False | True | 0.001 |  |
| cur-06 | True | release-checklist | sandbox-warmup | False | False | True | 0.836 | 0.8 |
| cur-07 | False | a | a | False | False | True | 1.68 | 0.5 |
| cur-08 | True | second | first | False | False | True | 1.697 | 0.8 |
| cur-09 | True | proc-release | proc-release | True | False | True | 1.287 | 0.8 |
| cur-10 | True | manual-cap | used-helped | False | False | True | 1.038 | 0.8 |
| cur-11 | False | checkout-cache-warm | checkout-cache-warm | False | False | True | 0.001 |  |
| cur-12 | True | no-requests-dependency | no-requests-dependency | True | False | True | 0.888 | 0.9 |
| cur-13 | True | old-style | old-style | True | False | True | 1.779 | 0.9 |
| cur-14 | False | manual-regen | manual-regen-after-spec-changes | False | False | True | 0.001 |  |
| cur-15 | True | release-checklist | watchdog-lessons | False | False | True | 0.839 | 0.9 |
| cur-16 | True | sandbox-warmup | watchdog-lessons | False | False | True | 0.585 | 0.9 |
| cur-17 | True | no-requests-dependency | pack-disabled-identical | False | False | True | 0.967 | 0.9 |
| cur-18 | True | release-checklist | repo-has-4-vcpu | False | False | True | 1.447 | 0.85 |
| cur-19 | True | flake-triage | grok-access | False | False | True | 1.561 | 0.8 |
| cur-20 | False |  |  |  | False | True |  |  |
| cur-21 | True | checkout-cache-warm | checkout-cache-warm | True | False | False | 1.378 | 0.8 |

## Seat b — pack memory pre-filter

- cases: 20; **engagement**: 0 engaged, 20 fallback ({'timeout': 20})
- **selection identical to RRF-only**: **20/20**
- frozen baselines matching current code: 20/20
- reference-relevant entries kept: without 22, with 22
- latency WITH model: median 2.026s / p95 2.032s / min 2.012s / max 2.117s (n=20)
- latency WITHOUT model: median 0.007s / p95 0.007s / min 0.003s / max 0.013s (n=20)


### pack per-case

| case | engaged | same_as_rrf | n_off | n_on | relevant_kept | relevant_off | latency_on |
|---|---|---|---|---|---|---|---|
| pack-01 | False | True | 5 | 5 | 2 | 2 | 2.012 |
| pack-02 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-03 | False | True | 5 | 5 | 2 | 2 | 2.024 |
| pack-04 | False | True | 5 | 5 | 1 | 1 | 2.02 |
| pack-05 | False | True | 5 | 5 | 2 | 2 | 2.027 |
| pack-06 | False | True | 5 | 5 | 1 | 1 | 2.014 |
| pack-07 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-08 | False | True | 5 | 5 | 1 | 1 | 2.028 |
| pack-09 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-10 | False | True | 5 | 5 | 1 | 1 | 2.025 |
| pack-11 | False | True | 5 | 5 | 1 | 1 | 2.025 |
| pack-12 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-13 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-14 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-15 | False | True | 5 | 5 | 1 | 1 | 2.025 |
| pack-16 | False | True | 5 | 5 | 0 | 0 | 2.026 |
| pack-17 | False | True | 5 | 5 | 1 | 1 | 2.026 |
| pack-18 | False | True | 5 | 5 | 1 | 1 | 2.025 |
| pack-19 | False | True | 5 | 5 | 1 | 1 | 2.117 |
| pack-20 | False | True | 5 | 5 | 1 | 1 | 2.024 |

## Seat c — dispatch-lint hints

- cases: 10; **engagement**: 6 engaged, 4 fallback ({'timeout': 4})
- **verdicts unchanged vs the deterministic linter**: **10/10**
- hints emitted: 12; frozen baselines matching current code: 10/10
- latency WITH model: median 1.167s / p95 2.024s / min 0.443s / max 2.032s (n=10)
- latency WITHOUT model: median 0.0s / p95 0.001s / min 0.0s / max 0.002s (n=10)


### lint per-case

| case | engaged | verdicts_unchanged | verdicts | hints | latency_on |
|---|---|---|---|---|---|
| lint-01 | True | True | [] | ["HINT: Scope issue: The function 'fix' is not defined in the current scope.", "HINT: Ambiguity: The keyword 'add' is used but could refer to multiple functions or methods in the codebase."] | 1.024 |
| lint-02 | True | True | ['LINT-CHECK', 'LINT-BUDGET', 'LINT-BOUNDARIES'] | ['HINT: LINT-CHECK: no --check; the verifier has nothing to run', 'HINT: LINT-BUDGET: no explicit --budget-tokens/--budget-usd/--budget-minutes (the default applies)'] | 1.309 |
| lint-03 | True | True | ['LINT-CHECK'] | ["HINT: Scope warning: The function 'fix' is not defined in the current scope.", "HINT: Ambiguity warning: The function 'fix' could be used in multiple places, leading to potential errors in the future."] | 0.848 |
| lint-04 | True | True | ['LINT-BOUNDARIES'] | ['HINT: Scope issue', 'HINT: Ambiguity'] | 0.443 |
| lint-05 | True | True | ['LINT-BUDGET'] | ['HINT: LINT-BUDGET: Explicitly set --budget-tokens, --budget-usd, and --budget-minutes to control the budget.', 'HINT: LINT-SCOPE: Ensure the scope is correctly defined for the fix command.'] | 0.978 |
| lint-06 | False | True | ['LINT-STEPS'] | [] | 2.011 |
| lint-07 | False | True | [] | [] | 2.014 |
| lint-08 | True | True | [] | ['HINT: Use a conditional statement to check if the file is calc.py before modifying it.', 'HINT: Consider using a more descriptive variable name for the file to avoid ambiguity.'] | 0.715 |
| lint-09 | False | True | [] | [] | 2.013 |
| lint-10 | False | True | ['LINT-STEPS', 'LINT-WIDE'] | [] | 2.032 |

## Recommendation

Recommendation: **stay OFF (enabled = false)**.

Inputs to the gate (contract §5: a REAL gain — faster and no worse verified-pass rate):

- per-seat p95 latency vs the 2.0 s per-call budget: curator_triage 2.013s (OVER); pack_prefilter 2.032s (OVER); dispatch_lint 2.024s (OVER)

- engagement: **20/51** seat calls

- no-regression components: curator never drops an action **True**; pack selection identical to RRF-only **20/20**; lint verdicts unchanged **10/10**

- overall no regression: **True**

- a seat is useful only if it engages and is correct by the labels: curator_triage no; pack_prefilter no; dispatch_lint yes

- curator rank1 agreement with the frozen labels: **0.25**


No seat clears both the latency budget and the correctness gate, so the feature stays off by default. The server and the flags are staged (`scripts/decision-model.sh`), so a later, faster runtime can be re-measured with the same frozen set without code changes.


_This is a recommendation only. The default stays `enabled = false` until the manager decides._


---

## Analysis

Numbers below are read off the tables above and off the two diagnostic runs kept beside this file
(`eval/decision-model-eval-results-timeout10s.md`, `eval/decision-model-eval-results-0.5b.md`).
The manager should re-derive them from a fresh run; nothing here is a substitute for the table.

### Why every seat sits at p95 ≈ 2.0 s

The 2.0 s figure is the configured per-call timeout, not a measured model speed: a call that misses
its budget is cut at 2.0 s and logged as `fallback/timeout`. So a p95 of 2.01–2.04 s means "the
slowest calls timed out", not "the model takes 2 s". The diagnostic run at `--timeout 10` shows the
true distribution on this box (1.5B Q4_K_M, 4 threads):

| seat | prompt size | true median | true p95 | dominant cost |
|---|---|---|---|---|
| curator_triage | 0.9–1.5k prompt tokens | ~1.1 s | 1.9 s | prefill (about 3 ms/token) |
| dispatch_lint | 0.9–4.1k prompt tokens | ~1.0 s | 9.7 s | prefill; the 4k-token briefs alone exceed the budget |
| pack_prefilter | 1.0–2.0k prompt tokens + 20–256 output tokens | ~7.4 s | 10.1 s | prefill (3.4–4.0 ms/token) **plus** decoding (about 10 ms/token) |

The pack seat's structured ask ("name the ids that could help") makes the model enumerate most of
the candidate list: at the 256-token cap it emits 136–256 tokens. That is the whole gap between it
and the other two seats. The 0.5B model does not fix this: same prompt sizes, `median 2.03 s`,
`20/20 timeout` at the pack seat, because its decode is only ~30 % faster while its answers hit
the same token cap. So a smaller model is not the lever; the seat's output shape and the box's
prefill speed are.

### What engaged, and whether it was any good

- **Curator (seat a)** engaged on 10–16 of 20 calls across four runs (the low end is the 0.5B; the 1.5B spread comes from
  temperature-0 nondeterminism in llama.cpp's batching, not from the harness). It never
  dropped or rewrote an action, and the `triage` block was written correctly every time. On the
  frozen labels its rank-1 agreement is **5–6/20 (25–30 %)**, against a 1-in-k chance for k-action
  cases. The failures are substantive, not edge cases: it ranks the untouched `watchdog-lessons`
  noop above a `delete` (cur-15) and above a valid `add` (cur-16), puts the add `sandbox-warmup` above `delete old-style`
  (cur-06), ranks a key-bearing proposal above the rule forbidding it (cur-04, cur-19), and ranks a
  hardware fact above a real correction (cur-18). The seat is safe and useless.
- **Pack (seat b)** engaged **0/20** in every 2 s run — all timeouts, all fallbacks, selection
  byte-identical to RRF-only. At `--timeout 10` it engaged 18/20 and the selection matched RRF in
  only **5/20** cases: it narrowed 5 candidates to 3–4 in three cases (pack-07, pack-11, pack-20), and
  in three cases (pack-15, pack-18, pack-20) a reference-relevant entry the RRF-only top-5 kept
  disappeared. Narrowing before RRF is not free: the RRF arms lose
  candidates that the recency/anchor arms would have promoted. At the real budget it is inert; at
  a workable budget it is a regression. Neither outcome earns default-on.
- **Lint (seat c)** is the only seat inside the budget in practice: 9/10 engaged at `--timeout 10`,
  and its median call is ~1.0 s (p95 is dragged to 9.7 s by the two 4k-token briefs). Hints were appended without ever changing a `LINT-*`
  verdict (10/10 in every run). But the hints themselves are mostly paraphrase: lint-05's hints
  restate the linter's own `LINT-BUDGET` line (the prompt says not to), and
  several are generic ("Scope issue", "Ambiguity"). It is harmless and cheap; whether it is
  *useful* needs a human read of a few hints, which the numbers cannot settle.

### RAM and cold start

The 1.5B Q4_K_M server sits at **~2.45 GiB RSS** (peaked 2.5 GiB under load), leaving ~5.8 GiB
available with the worker and gateway running; the 0.5B sits at ~0.95 GiB. Cold start through
`scripts/decision-model.sh` (stop, then start to `/health` 200) measured **0.8–1.8 s** for the
1.5B and **0.5 s** for the 0.5B. Both are fine for an on-demand server: the auto-pausing box pays
under two seconds once, not per call.

### What would have to change for the gate to flip

The contract's bar is a real gain: faster and no worse verified pass. Nothing here is faster —
an advisory call can only add latency — so the only path to default-on is advice whose value
outweighs its cost. Concretely, in priority order:

1. **Pack seat output shape.** Ask for a small, ordered shortlist (e.g. "the 5 ids that help
   most, best first") instead of a keep/drop set. That cuts the 136–256 output tokens to ~30,
   removes the prefilter's perverse narrowing semantics, and fits the budget at ~1.5 s.
2. **Prefill, not the model.** The 1.5B's 3.4 ms/token prefill is the floor on 4 vCPU. A smaller
   candidate list (the pack seat already sends 20–38 entries) or a shorter prompt template buys
   more than swapping models; the 0.5B measured no better at the pack seat.
3. **Curator labels or prompt.** 25 % rank-1 agreement is not a latency problem. Either the
   frozen labels are too strict (they encode a human maintenance policy the prompt only partly
   states), or the prompt needs the policy spelled out action-by-action. This eval cannot tell
   which; a human read of the 15 disagreements can.
4. **Lint hints** need a quality check before they count as a gain: the current ones range from
   useful ("the goal never says what 'done' looks like") to restating the linter.

None of these is a code change this slice was allowed to make (slice 2 is the eval, not a redesign),
so the recommendation stands: **stay off**, keep `scripts/decision-model.sh` and the frozen set,
and re-run `python eval/run-decision-model-eval.py` after any of the four changes.
