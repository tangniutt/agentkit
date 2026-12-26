# Design

## Shape

Vendored mini-SWE-agent (byte-identical, MIT, `vendor/`) as the worker
loop, plus a thin manager wrapper (`agentkit/`, `agentkit_accept/`).
Own code is ~3.3k lines. Upgrade of the worker = re-vendor + golden
replay test; subclass and override, never edit `vendor/`.

## Manager interface contract

- Commands: `run start|status|result|cancel|list`, `supervise --once`,
  `inbox list|ack|shadow`, all single-line JSON on stdout.
- Exit codes: 0 done, 1 failed, 2 usage, 3 environment.
- Every failure carries a reason code (`step_limit`, `wall_limit`,
  `model_error`, `crash`, `empty_submission`, `needs_input`,
  `cancelled`, `env_error`) and a directly executable `next` command.
- `status` ≤ ~200 tokens: state, step, paths, diffstat — never worker
  free text. A manager polls cheaply or not at all.
- Terminal states are only `done` / `failed`. No stall detector:
  wall-clock kill (default 60 min) and a step budget in the hundreds.
  `needs_input` is a failed reason code in v1, not a pause state.

## State

The run directory is all the state: `brief.json`, `status.json`
(atomic writes), `events.jsonl` (append-only), `trajectory.json`,
`patch.diff`, `verdict.json`, `sealed-check.log`, `worker.log`, `supervisor-state.json`.
Best-of-N winner pointers live at `<runs_dir>/groups/<group_id>.json`; grouped
runs settle in `supervise --once` with `group_winner` / `group_loser` /
`group_failed` cards (immutable winner, losers superseded, no double cards).
Escalation cards live under `<runs_dir>/inbox/<run_id>.json` and carry
template-built codes and paths only. Idempotent run keys; isolated git
worktree per run; docker environment supported via `--environment`.

## Parallelism

No in-tool subagent tree. The manager launches N independent workers,
splits and merges. Highest-value parallel use is best-of-N with the
hidden acceptance layer picking the winner (`examples/bestof.py`) —
which requires deliberate diversity (temperature, brief angle, model);
same-prompt resampling measured near-deterministic. Merge losers are
re-dispatched on the new base, never LLM-merged.

## Acceptance

Two layers: a worker-visible self-check in the brief, and manager-held
hidden checks run on a clean checkout with protected files restored to
baseline (the SWE-bench official method — restoration, not detection).
Verdicts are structured JSON with log paths, no inline log text.

## Deferred until real pain

Notification wait/hook, resume, failure-capsule retry, memory,
scheduler. Each returns only with measured evidence against the bare
loop, after real v1 use.

## Design-spec five boundaries (manager discipline)

Requirement clarification and design stay with the manager/designer seat.
Before any worker is dispatched on a new feature or big slice, the design
spec must pin all five boundaries; missing any one means do not dispatch:

1. **Business boundary** — what it does, what it does not do, who uses it,
   what the user sees on failure.
2. **Data structures** — core entities, fields, state machines, persisted
   shapes (file/table/JSON shapes pinned exactly).
3. **Interface contracts** — command/API signatures, input/output shapes,
   exit codes and error semantics, idempotency and concurrency semantics.
4. **Impact scope** — which modules change, the blacklist (what must not be
   touched), compatibility/migration, rollback.
5. **Acceptance criteria** — runnable checks (tests/commands with expected
   output) that fail at baseline; worker self-check plus manager-held
   hidden checks.

Rationale: a fast coding model with every boundary pinned has no room to
stop, deliberate, and decide on its own — it just outputs code, quickly and
on-rails. Ambiguity left in the spec becomes wrong turns in the code.
