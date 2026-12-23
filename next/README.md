# agentkit (rebuild slice 1) — manager manual

Thin manager wrapper over vendored **mini-SWE-agent** (`next/vendor/minisweagent/`,
commit `eea7bc9f9c5eed05a176203c4eb8734c95d26e1e`, unchanged). The worker is
mini's `DefaultAgent` bash-only loop; the supervisor only records status/events,
enforces the wall limit, kills on cancel, and extracts `git diff`. No brakes, no
stall detection, no retry, no inner acceptance.

Run from `next/` (or `pip install -e next`): `python -m agentkit …` / `agentkit …`.

## Commands (every output is one line of JSON on stdout)

| Command | Exit | JSON |
| --- | --- | --- |
| `run start --repo P --task T [--key K] [--base C] [--wall-minutes N] [--model M] [--target-files a,b] [--runs-dir D]` | 0 / 2 / 3 | `{"run_id","state":"running","next":"agentkit run status <id>"}` |
| `run status <id>` | 0 running/done, 1 failed, 3 env | `{"run_id","state","step","elapsed_s","wall_limit_s","reason","next"}` (≤800 chars) |
| `run result <id>` | 0 done, 1 failed, 3 env | done: `{"run_id","state":"done","patch":"/abs/patch.diff","files":[...],"diffstat":"...","next"}`; failed: status shape with `reason` + retry `next` |
| `run cancel <id>` | 0 | status shape, `state:"failed"`, `reason:"cancelled"` |
| `run list [--runs-dir D]` | 0 | `{"runs":[{"run_id","state","elapsed_s"},…]}` |

Exit codes: **0** ok/done, **1** failed, **2** usage error, **3** environment error
(missing/non-git repo, disk full, unknown run id). Every failure JSON carries
`reason` (one of `step_limit`, `wall_limit`, `model_error`, `crash`,
`empty_submission`, `needs_input`, `cancelled`, `env_error`) and `next`, a
directly executable shell command. `reason`/`next` also appear on usage and env
errors (`reason:"env_error"` for env errors).

- `run start` creates the run dir + detached git worktree from `--base`
  (default `HEAD`) under the runs dir and returns immediately. Same `--key`
  returns the existing run (one worker ever). `--target-files` is appended to
  the task text as a hint, never a constraint. Defaults: wall 60 min, step
  limit 250.
- `run status` self-heals: dead worker pid → `failed/crash`; wall exceeded →
  `failed/wall_limit`. A detached guardian also enforces the wall clock (kills
  the process group) and detects worker death.
- Terminal states only `done` / `failed`. `done` requires a non-empty extracted
  patch (`git diff --cached --binary <base>` of the worktree, marker excluded);
  empty → `failed/empty_submission`. Extraction failure → `failed/crash` with
  detail in the run dir (`extract_error.txt`, `worker.log`).

## Run dir (`~/.agentkit/runs/<run_id>/`, override `--runs-dir` or `AGENTKIT_RUNS_DIR`)

`brief.json`, `status.json` (atomic tmp+rename), `events.jsonl` (append-only
`{seq,ts,kind,reason}`; kinds `started, step, submitted, done, failed,
cancelled`), `trajectory.json`, `patch.diff`, `worker.log`. Worktrees live in
`<runs_dir>/worktrees/<run_id>/`. Both dirs carry a `.agentkit-run` marker.

## Environment

- Model: `--model` or `AGENTKIT_MODEL`; endpoint `AGENTKIT_API_BASE`;
  key `AGENTKIT_API_KEY` (fallback `OPENAI_API_KEY`). Uses vendored mini's
  `LitellmModel` when `litellm` is importable, else a built-in minimal
  OpenAI-compatible client (`AGENTKIT_MODEL_CLIENT=auto|litellm|minimal`).
  `AGENTKIT_CONTEXT_WINDOW` optional (default 200000). No endpoint/key is
  hardcoded.
- Env scrub: before any bash action the worker deletes every env var ending in
  `*_API_KEY`, `*_TOKEN`, `*_SECRET` from its own process so bash children (and
  anything they spawn) never inherit them; the model client keeps its own copy.
- Golden replay / tests: `AGENTKIT_STUB_TRANSCRIPT=<json>` uses mini's
  `DeterministicModel` (list of canned command strings or mini output messages).

## Janitor

Before each start (under the runs-dir lock) the janitor removes only paths
strictly inside the runs dir that carry the `.agentkit-run` marker: orphaned
worktrees (run terminal/missing) and run dirs without readable `status.json`.
Symlinks, unmarked dirs, and anything outside the runs dir are never touched.

## Layout

`next/agentkit/{cli,runner,store}.py`; `next/vendor/` (byte-identical mini +
LICENSE + UPSTREAM); `next/tests/`. No edits to vendored files; the worker
subclasses `DefaultAgent` and overrides only `step()` for status/events.
