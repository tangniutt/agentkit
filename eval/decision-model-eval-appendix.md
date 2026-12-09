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
