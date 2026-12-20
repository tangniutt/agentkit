# SWE-bench Lite benchmark (40 instances x 3 trials)

This harness answers a narrower question than the old fake-model eval: **what happens when a
real AgentKit worker is given a real SWE-bench Lite issue?** It is the measurement substrate
required before any new default-on context/zone decision.

Code: `eval/swebench_lite_bench.py`. Tests: `tests/test_swebench_lite_bench.py`.

## Pre-registered shape

- `princeton-nlp/SWE-bench_Lite`, `test` split.
- Exactly 40 instances, selected by `sha256(f"{seed}:{instance_id}")`, seed `20261220`.
  The count is fixed inside the 30–50 window; no hand-picking after results.
- Exactly 3 independent trials per instance. Each trial gets its own AgentKit manager home,
  task records and predictions file.
- One backend/model/price/pack configuration for the whole run. Changing it starts a new
  run, not a re-split of the corpus.

## No answer leakage

The worker goal is only `problem_statement`. The harness never sends the worker:

- `patch` (gold fix)
- `test_patch`
- `hints_text`
- `FAIL_TO_PASS` / `PASS_TO_PASS`
- `repo`, `base_commit`, `created_at`, `version` or `environment_setup_commit`

`repo` and `base_commit` are used by the harness to prepare the checkout, not by the worker
prompt. The worker's own verdict is recorded as context only; resolved/unresolved comes from
the official SWE-bench evaluator over the trial's `predictions.jsonl`.

## Token accounting

`--gateway-db` is mandatory for `--real`. The harness accepts gateway records only when
`source == "gateway"` and sums `prompt_tokens + completion_tokens`. `cache_read_tokens` is not
double-counted. A run without a gateway record is `unmeasured`, never `0`; a report with any
unmeasured trial is `incomplete` and cannot support a token claim.

## Preconditions (slice 0)

Run these before any real 40×3 run:

```bash
# 1. pre-clone one mirror per repo and verify every base commit (no model, no quota)
python -m eval.swebench_lite_bench --instances SWE-bench_Lite_test.jsonl \
  --repos-dir /var/cache/swebench-repos --prefetch --out /tmp/sl-prefetch.json
# exit 0 = every selected instance ready; exit 3 = see report.prefetch.instances
```

- A real run prefetches again and never starts a worker on an instance whose cache or base
  commit is not ready; such trials are `infra=true, infra_kind=repo_cache`, not worker failures.
- Token reconciliation: any gateway-metered run with 0 tokens, or measured runs that add up to
  0, fails the report (`summary.status=invalid`, exit code 2). It never reports 0.
- `resolved` comes only from the official evaluator (`resolved_by=swebench-evaluator`). Without
  a working Docker daemon `--evaluate` records each trial's evaluation as skipped and resolution
  stays `unmeasured`. A Docker-capable host (for example an InstaBox Linux VM, which ships Docker)
  is an owner-side setup step.
- `--pilot` results are always `incomplete` and never stand in for the benchmark.

## Prepare the dataset

The dataset is not vendored into this repository. Export the `test` split once, e.g.:

```bash
python -c 'from datasets import load_dataset; import json; ds=load_dataset("princeton-nlp/SWE-bench_Lite", split="test"); open("SWE-bench_Lite_test.jsonl","w").write("".join(json.dumps(r)+"\n" for r in ds))'
```

Record the file's SHA-256: the harness writes it into every report.

## Offline selection audit (no model, no quota)

```bash
python -m eval.swebench_lite_bench \
  --instances SWE-bench_Lite_test.jsonl --out /tmp/swebench-lite-selection.json
```

This only validates the corpus, selection, leakage contract and report shape. It does not run
a model and its summary is deliberately `incomplete`.

## Real run (owner-triggered; spends quota)

Prerequisites: an OpenAI-compatible gateway with per-task usage tokens, a WP0 gateway SQLite
ledger, and a git cache directory reachable by the harness.

```bash
python -m eval.swebench_lite_bench --real \
  --instances SWE-bench_Lite_test.jsonl \
  --repos-dir /var/cache/swebench-repos \
  --work-dir /var/tmp/ak-swelite \
  --backend builtin --model gw --base-url http://127.0.0.1:3000/v1 \
  --model-id MODEL_ID --key-env GW_KEY \
  --gateway-db /var/lib/new-api/one-api.db \
  --budget-minutes 30 --timeout 1800 \
  --out /tmp/swebench-lite-real.json
```

Per trial the harness writes `predictions-t1.jsonl`, `predictions-t2.jsonl`,
`predictions-t3.jsonl` under `--work-dir`. Each file contains one prediction per instance and
no test/gold fields.

### Optional code-zone arm

The task-ranked code zone is wired but off by default. To measure it as a second arm, add
`[pack] code_tokens = 800` (and optionally `code_top_k = 5`) to the worker config; without a
nonzero `code_tokens`, the pack output stays byte-identical and no repository scan happens.
Run the whole 40×3 matrix with the same config; do not turn the zone on by default from
retrieval recall alone.

### No-prose blind ablation arm (offline-ready, not yet run)

`--arm-preset no-prose` sets `[pack] docs_tokens/decisions_tokens/procedures_tokens = 0`: the
prose-only zones lose their filler while must items (kept whole at any budget), code, memory,
resume state and tools are untouched. It is exclusive with `--arm-config`. Add `--blind
--blind-key keys/ARM.json` to hash the arm label: the report and every per-run record carry
only `b<sha256(salt:name)[:12]>`, and the name, salt, preset and config hash live only in the
key file. `compare A.json B.json --keys keys/ARM.json` reveals the names after the rows are
computed (a key that does not hash to its id is refused); without `--keys` the arm stays
blinded in the comparison.

## Official evaluation (requires MIT-licensed `swebench` + Docker)

Add `--evaluate` to call the official evaluator after all three worker trials:

```bash
python -m eval.swebench_lite_bench --real ... --evaluate \
  --run-id ak-swelite-001 --max-workers 4 --cache-level env \
  --out /tmp/swebench-lite-real.json
```

The evaluator writes `logs/evaluation/<run_id>-tN/results.json`. The harness reads those
files and annotates each trial record with `resolved`. If evaluator input is missing, the
summary stays `incomplete`; it never infers success from the worker's verdict.

## Report shape

The report contains `instances_sha256`, `selection_seed`, `count`, `trials`, the selected
instance identities, per-run records, evaluation outputs and a summary with:

- `resolved` / `resolve_rate` over officially evaluated runs;
- `tokens.total`, `prompt_tokens`, `completion_tokens`, `measured_runs`, `unmeasured_runs`;
- `infra_excluded_runs` and explicit `unmeasured_reasons`;
- `status = complete` only when every expected run was evaluated and metered.

## Honest limits

- No real benchmark result is claimed by the change that added this harness. Without a real
  gateway key, gateway ledger and Docker daemon, the only executable proof is the dry-run
  contract test.
- SWE-bench Lite is a public, historical benchmark; do not treat it as proof of unseen-task
  generalization or of current model versions.
- The official evaluator's test patch remains outside the worker prompt. That is deliberate:
  it preserves the benchmark, but AgentKit's own self-verification signal is weaker than in
  a task where acceptance checks are visible.
