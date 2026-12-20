# Five-tier brief routing (upgrade queue item 1, 0.3.79)

A deterministic classifier puts a task brief into one of five tiers. It is **record-only and off
by default**: it never changes dispatch, model, budget, plan or acceptance. Its job is to give the
benchmark (and later the intake chain, queue items 3–4) a measured, repeatable label before any
tier is allowed to change behaviour.

| Tier | Meaning |
|---|---|
| `direct` | concrete, small: just do it |
| `investigate` | the cause or location must be found first |
| `clarify` | ask the owner before any work |
| `plan` | split into slices / tickets |
| `design` | decide an approach before any plan |

## Rules (`agentkit/tiers.py`, `RULES_VERSION = 1`)

First match wins:

1. **R1 clarify** — empty brief, fewer than 4 words, or a vagueness marker ("something like",
   "not sure", "maybe", "TBD", "或者", "看看", ...) with no concrete anchor.
2. **R2 design** — a design marker ("design", "architecture", "redesign", "trade-off", "设计",
   "架构", "方案", ...).
3. **R3 plan** — a plan marker ("migrate", "roll out", "phases", "end-to-end", "迁移", "分片",
   ...), 3+ list items, 4+ distinct path anchors, or more than 1200 characters.
4. **R4 investigate** — an investigation marker ("why", "flaky", "root cause", "intermittent",
   "reproduce", "排查", "为什么", "定位", ...).
5. **R5 direct** — a concrete anchor (repo path such as `src/app.py`, or a code identifier:
   `snake_case`, `CamelCase`, `name()`, a backticked token) and nothing above.
6. **R6 investigate** — fallback: actionable but no anchor, so the code must be located first.

ASCII markers match whole words; CJK markers match as substrings. Any rule change bumps
`RULES_VERSION` so recorded tiers stay comparable. No decision seat is consulted; a seat hook is
deliberately not part of this version.

## Use

- Preview (read-only, works with routing off): `agentkit route "<brief>"` →
  `tier, rule, reason, rules_version, signals, recorded_on_create`.
- Record on `task create`: `.agentkit/config.toml`

  ```toml
  [routing]
  enabled = true   # default false; [routing] profiles (goal model routing) is unaffected
  ```

  With it on, `task.json` gets `route = {tier, rule, reason, rules_version, model_call: false}`,
  the task event log gets one `route` event (component `router`), `task create` output carries
  `route: <tier>`, and `task report` carries `route = {tier, rule, tokens}` where `tokens` is the
  task's counted tokens or `null` when nothing was counted — never an estimated 0. The route step
  itself makes no model call, so it records no token count. With it off nothing is computed and task
  records, events and create/report output are byte-identical to 0.3.78.

All of this is local (task record + `.agentkit/logs`); nothing leaves the machine.

## Benchmark arms (`eval/swebench_lite_bench.py`)

`--arm NAME --arm-token-budget N [--arm-config TOML]` tags a run as one arm:

- **Compute matched:** every arm declares the same `token_budget_per_run`, `--budget-minutes` and
  `--timeout`; each task is created with `--budget-tokens N`; arms use separate work dirs and
  usage tokens (`<prefix>-<arm>-...`) so gateway metering cannot mix them. The summary's
  `compute` block lists runs over the cap and runs whose tokens were not measured; `matched` is
  true only when every run was measured inside the cap.
- **Independent oracle:** `resolved` still comes only from the official SWE-bench evaluator
  (`resolved_by = swebench-evaluator`); the AgentKit acceptance gate and worker verdicts never
  count.
- `python -m eval.swebench_lite_bench compare a.json b.json --out arms.json` refuses reports with
  different selection/trials/compute or a non-official oracle, and is `comparable` only when every
  arm is complete and compute-matched (pilot runs are never comparable).

Without `--arm` the report is unchanged.
