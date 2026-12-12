# C-26 WP5 — tools-zone eval gate (A/B/C)

This harness answers one question with data: **may the tools zone (`--mcp-auto`, C-26 WP1)
become default-on?** It runs a frozen set of ten landed slices under three arms and applies a
non-inferiority rule that was fixed before the first run. It does not change any default. The
owner decides after reading the report.

Code: `eval/c26_eval.py`, corpus `eval/corpus_c26.json`, tests `tests/test_c26_eval.py`.

- Arm **A** — native tools only, no MCP grants (floor).
- Arm **B** — native + every registered MCP server, whole-server grants (today's baseline).
- Arm **C** — native + the tools zone auto-selects tools (`--mcp-auto`).

Arm construction is a pure function (`arm_args` / `create_command`): the entry, backend and
model are identical across arms; only the MCP fields differ. `tests/test_c26_eval.py` pins that.

## The frozen corpus

Ten slices that already landed in this repo, with their results known and acceptance tests
written, split in half:

| split | entries |
|---|---|
| tuning | c23-fix, curator-fix, c26-wp2, c26-wp3, c25-duty-officer |
| heldout | c26-wp1, c26-wp4, c26-wp0, curator-window, sedimentation |

Each entry carries `id`, `split`, `brief_ref` (the manager's `brief-box-<id>.md`, kept
outside this repo), a one-line `goal`, `checks` (the slice's test files, i.e. the real
acceptance), and `base_ref`/`landed_ref`. `base_ref` is the commit **before** the slice
landed; `landed_ref` is where its acceptance tests can be read. Where the tree gave no
grounding the field is `null` and `base_note` says why — nothing is invented. The frozen
list is pinned by `test_corpus_is_frozen_exactly_these_ids_and_splits`; edits fail the
suite. **Tuning entries are reported but never enter the gate** (the pre-C-26 retrieval eval
had this contamination; this corpus does not).

`curator-window` currently has no `base_ref`. Until the owner supplies the pre-slice
checkout, a real run records that entry as `skipped` (never as a pass or a fail). A skipped
heldout entry makes the token verdict `unknown`, so the gate cannot pass while it is
ungrounded; skipped runs are counted separately in each arm's pass rate.

## Gate (pre-registered, not configurable)

`EPSILON = 0.05` is a module constant in `eval/c26_eval.py`, fixed before the harness was
written. It is not a CLI flag and not an environment variable
(`test_epsilon_is_a_constant_not_configurable_via_cli_or_env`).

- **Pass rate.** Paired bootstrap over **heldout entries only**: entries are resampled with
  replacement (seeded RNG, the seed is recorded in the report and settable only through
  `--seed` for auditability — never ε), the per-resample difference
  `pass_rate(C) − pass_rate(B)` is computed, and its 95% lower bound must be `>= −ε`.
- **Tokens.** Total tokens (WP0 gateway `prompt + completion`) of C must be **strictly less**
  than B. Token comparison covers only heldout entries where both arms were measured; if
  either side is `unmeasured` the token verdict is `unknown` and the gate cannot pass on
  tokens. `unmeasured` is never treated as `0`; `cache_read_tokens` is reported but not
  double-counted into the total (the gateway prompt count already includes it).
- **Verdict** is `pass` only when both hold, `fail` when either is violated, and `unknown`
  when the inputs cannot decide (missing paired runs, unmeasured usage). A `pass` is a
  precondition for changing a default, not the decision itself.

Results: arm pass rates per split, token totals, cache reads, wall time and rounds, the
bootstrap bounds + seed, and the verdict with reasons. Same inputs + same seed → identical
report (`test_gate_report_shape_and_determinism`).

## Offline proof (no quota, no network)

```
python -m eval.c26_eval --offline --entries c26-wp4,c26-wp0 --out /tmp/c26.json
python -m eval.c26_eval --offline --out /tmp/c26-full.json      # all 10 x 3
```

Offline, every entry runs against a small synthetic stand-in project; the fake model performs
a scripted fix. This proves the matrix plumbing, record shape and gate math — it is **not**
evidence about the tools zone and its pass/fail is not a gate input for a real decision.
Offline `[usage]` is off, so every record's usage is honestly `unmeasured` and the gate is
`unknown` on tokens.

## Real run (owner-triggered — spends quota)

One backend, one model, all three arms. The gateway is the metering point (WP0).

1. **Checkout with history.** `--repo` must be a real git checkout containing the corpus
   `base_ref` and `landed_ref` commits (a plain file copy will not do). For each entry the
   harness builds a fresh repo at `base_ref`, overlays the acceptance test files from
   `landed_ref`, and commits once — so the worker starts from the pre-slice tree with the
   slice's real tests already in place.
   **Preflight** then runs those tests in that copy (locally, no model, no quota): they must
   fail — a slice that already passes at its base is mis-grounded and is recorded `skipped`
   instead of spending quota on a run that would measure nothing. `--no-preflight` skips
   this if the tests are expensive (do it only when you have proven the base yourself).
   The task is created with `--allow-baseline-pass` because the usual "baseline must fail"
   check has already been done by the preflight and the acceptance files are part of the
   harness base commit.
2. **Briefs.** Put the manager's `brief-box-<id>.md` / `brief-curator-window.md` in one
   directory and pass `--briefs-dir`. The slice then runs twice over it: `goal` first, then
   the full brief (`brief: true` in the record). Without a briefs dir only the one-line goal
   runs — cheaper, but not the slice as it was written.
3. **Usage attribution.** WP0 reads the gateway log per task. Give each run its own gateway
   token whose *name* is `c26-<entry>-<arm>` (`--usage-prefix`) and point
   `--gateway-db` at the new-api SQLite file (opened read-only). The harness passes that
   token name as `--usage-token`; no key is ever written. External backends that cannot be
   attributed stay `unmeasured`, and then the gate cannot pass on tokens — by design.
4. **Same conditions.** Same backend/model/price config for every arm; only the MCP fields
   change. Use `--sandbox-mode policy` on a box without bubblewrap.
5. **Run.**

```
python -m eval.c26_eval --repo /path/to/agentkit --briefs-dir /path/to/briefs \
  --backend builtin --model gw --base-url http://127.0.0.1:3000/v1 --model-id MODEL_ID \
  --key-env GW_KEY --gateway-db ~/new-api-local/one-api.db --usage-prefix c26 \
  --out /tmp/c26-real.json
```

6. **Held-out discipline.** Never tune anything on the heldout entries. If the gate fails,
   the answer is to change C, not the corpus: the corpus is frozen and re-splitting it after
   seeing results invalidates the pre-registration.
7. **Changing the default** needs a gate `pass` **and** the owner's decision. Record the
   report path, corpus hash, seed and ε in the change that flips the default.

## Honest limits

- Offline pass/fail is a stand-in, not a slice re-implementation.
- The bootstrap over five heldout entries is coarse; it reports `degenerate` when fewer than
  two paired heldout entries exist, and a `pass` on a tiny n is weak evidence, not proof.
- `curator-window` has no grounded `base_ref`; see above.
- A real run is expensive and was **not** run for this WP. The report of record must come
  from `--repo` with per-task gateway tokens.
