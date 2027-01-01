# agentkit

A coding tool **for agents, not for humans**. A manager agent (your personal
agent, an orchestrator, a script) dispatches a worker, polls one line of JSON,
and gets a patch path back — no human in the loop, no free-text status to parse.

The worker is [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent)'s
bash-only loop, vendored unchanged (`vendor/`, MIT, see `vendor/UPSTREAM.md`).
agentkit adds only the manager-facing shell around it: run-dir state,
single-line JSON status/result, exit codes, failure reasons with an executable
`next` command, a wall-clock guardian, env scrubbing, and an outer acceptance
runner that treats the patch as untrusted. No brakes, no stall detection, no
retry, no inner acceptance, no memory, no prompt scheduler — every control
layer has to earn its place by measurement (see below).

## Why it looks like this (measured, 2026-12-24)

The previous architecture (v0.3.x, ~40k lines: brakes, budgets, context pack,
memory, scheduler) was benchmarked head-to-head on the same 40 SWE-bench Lite
instances, same model (DeepSeek-V4.1-Flash), official evaluator:

| arm | resolved | empty patches |
| --- | --- | --- |
| agentkit v0.3.85 (old layers) | 16/40 | 13 |
| mini-SWE-agent bare loop | 33/40 | 1 (infra) |
| agentkit 0.4 (this rebuild) | **35/40** | **0** |

Census of the 13 empty patches: 7 killed by the zero-edit brake, 5 exhausted a
shared wall budget, 1 timeout — zero edit attempts, zero sandbox denials. The
control layers were net-negative: slow is not stuck. The rebuild keeps help on
the manager side (brief, status, outer acceptance) and leaves the worker loop
alone. n=40, so 35 vs 33 is within noise; the claim is *no regression vs the
bare loop, empty patches cured*, plus a manager interface the bare loop lacks.

Best-of-3 follow-up on the 5 unresolved instances (2 extra attempts each,
oracle selection): 36/40. Same-prompt resampling had near-zero diversity —
2 instances produced byte-identical patches all 3 attempts — so best-of-N
needs deliberate diversity (temperature, brief angle, or model), not just
more attempts.

## Migration note (v0.3.x → 0.4)

0.4 is a ground-up rebuild in the same repo. The old CLI, task format, memory
system, and manual are gone (history and tag `v0.3.85` preserve them). If you
used v0.3.x: there is no upgrade path for state; start runs fresh with
`agentkit run start`. Issues #50–#55 (old-architecture audit) were closed as
superseded; #56's cheating samples became the acceptance gate.

## Install

```bash
pip install -e .            # add [litellm] for litellm model routing
agentkit run start --repo /path/to/repo --task "fix the failing test" --key my-task-1
agentkit run status <run_id>   # one line of JSON (contract fields never truncated)
agentkit run result <run_id>   # patch path + diffstat when done
```

Model via `--model` / `AGENTKIT_MODEL`, endpoint `AGENTKIT_API_BASE`, key
`AGENTKIT_API_KEY`. No endpoint or key is hardcoded.

## Commands (every output is one line of JSON on stdout)

| Command | Exit | JSON |
| --- | --- | --- |
| `run start --repo P (--task T | --task-brief F) [--key K] [--base C] [--wall-minutes N] [--model M] [--target-files a,b] [--environment JSON] [--group G] [--insecure-key-in-worker] [--strict-isolation] [--runs-dir D]` | 0 / 2 / 3 | `{"run_id","state":"running","next":"agentkit run status <id>"}` |
| `run status <id>` | 0 running/done, 1 failed, 3 env | `{"run_id","state","step","elapsed_s","wall_limit_s","reason","next"}` (soft ≤800 target: free text may be trimmed, but `reason` and the complete `next` are never truncated and may exceed 800) |
| `run result <id>` | 0 done, 1 failed, 3 env | done: `{"run_id","state":"done","patch":"/abs/patch.diff","files":[...],"diffstat":"...","next"}`; failed: status shape with `reason` + retry `next` |
| `run cancel <id>` | 0 / 1 / 2 / 3 | running: 0 with `state:"failed"`, `reason:"cancelled"`; already terminal: 0 returning that terminal state unchanged (never rewritten); corrupt status with no live worker: 1 (status left untouched); usage/env: 2 / 3 |
| `run list [--runs-dir D]` | 0 | `{"runs":[{"run_id","state","elapsed_s"},…]}` |
| `supervise --once [--runs-dir D] [--inbox DIR]` | 0 / 1 / 3 | duty summary (`drained`, `actions`, `cards`, `restarts`, `launches`, `reconciled`, `errors`) |
| `inbox list [--runs-dir D] [--inbox DIR]` | 0 | `{"cards":[{"run_id","kind","reason","paths","recommended_next"},…],"count":N}` |
| `inbox ack [--runs-dir D] <run_id> [--inbox DIR]` | 0 | `{"acked":bool,"run_id",…}` (idempotent; missing card = `acked:false`) |
| `inbox shadow [--runs-dir D] [--inbox DIR] --patrol-file F` | 0 empty / 1 missing | `{"missing":[run_ids,…]}` |
| `dashboard --runs-dir D --out FILE` | 0 / 3 | `{"out","runs","cards"}`; writes one self-contained read-only HTML snapshot |
| `dashboard --runs-dir D --serve [--port 8765] [--host 127.0.0.1] [--allow-host H]` | 0 | foreground stdlib server; `GET /` page, `GET /api/state` the same snapshot as JSON |

Exit codes: **0** ok/done, **1** failed, **2** usage error, **3** environment
error (missing/non-git repo, disk full, unknown run id, docker failure). Every
failure JSON carries `reason` and `next`, a directly executable shell command.
`reason` is always one of the documented contract enums: `step_limit`,
`wall_limit`, `model_error`, `crash`, `empty_submission`, `needs_input`,
`cancelled`, `env_error` (case-insensitive, surrounding spaces trimmed). Any
other reason value is normalized to `crash` and the original value is retained
safely in `detail` (control characters, line separators, bidi controls, and
lone surrogates are escaped so every output stays one line of JSON).

- `run start` creates the run dir + detached git worktree from `--base`
  (default `HEAD`) and returns immediately. Same `--key` returns the existing
  run (one worker ever — idempotent dispatch). `--target-files` is a hint in
  the task text, never a constraint. Defaults: wall 60 min, step limit 250.
- Terminal states only `done` / `failed`. `done` requires a non-empty extracted
  patch; empty → `failed/empty_submission`. A guardian enforces the wall clock
  (kills the process group, removes the container) and detects worker death;
  `run status` also self-heals on read. The guardian is spawned before the
  worker and the idempotency key is recorded before either child starts, so a
  manager killed immediately after worker spawn cannot leave an unsupervised
  worker or make a same-key rerun launch a second one. The wall limit and
  wall/grace clock origin are carried by the manager-spawned guardian in its
  own argv (with manager-written brief/event fallbacks for direct recovery),
  never read from worker-writable `status.json`; they start at manager launch,
  not during worktree preparation. After a
  worker dies, children still in its process group (docker exec, git, shell
  helpers) are reaped only after member identity is verified (inherited
  run-id marker or recorded kernel start time); a recycled pgid whose identity
  cannot be verified is left untouched.
- Local worker bash commands run in a per-command session (vendored
  LocalEnvironment behavior). agentkit reaps that command session when the
  command returns and kills it on cancel/wall-kill, so **`nohup`/`&` background
  processes are killed and do not survive command completion, cancel, or run
  end**. Do not rely on detached background daemons persisting across commands.
- `dashboard --serve --host 0.0.0.0` (or another non-loopback bind) accepts the
  machine's actual interface IPs and hostname in the Host header; additional
  names can be opted in with repeatable `--allow-host`. A loopback bind stays
  strict and accepts only loopback Host headers, preserving DNS-rebinding
  protection.
- The failed-result retry `next` passes the original run's `brief.json` to
  `run start --task-brief`, so the task text (including trailing newlines) is
  preserved exactly without a `jq` dependency. The retry command remains one
  copy-paste executable shell line and still carries `--runs-dir`.
- `run status` keeps its one-line JSON within a soft ~800-char target by
  truncating or dropping non-contract free-text fields (`detail`, etc.) when
  necessary. `reason` and `next` are contract fields and are never dropped or
  shortened: the executable `next` is always complete, `reason` is always a
  valid contract value (unknown values normalize to `crash` with the original
  in `detail`), and the line may exceed 800 characters when the contract fields
  themselves are longer.
- Parallelism is the manager's job: start N runs (own worktrees), split and
  merge yourself. Best-of-N + outer acceptance to pick the winner is the
  intended pattern; there is no in-tool subagent tree.

### Duty supervisor and inbox

A terminal transition writes one `kind:"terminal"` event to the run's
`events.jsonl` and best-effort calls `agentkit supervise --once` (never a
daemon). The supervisor takes an exclusive flock and applies one deterministic
duty action per unacked terminal event: an infra failure (`env_error`,
`model_error`) restarts once as `<key>-retry1`; `done` launches the
lexicographically first `<runs_dir>/queue/*.json` brief once; anything else
writes an escalation card `<inbox>/<run_id>.json` (template-built codes and
paths only, no worker free text). Per-run duty state lives in
`supervisor-state.json`.

The terminal hook never holds the per-run flock while invoking the supervisor
(the supervisor is detached and never blocked on a run lock a worker holds),
and it does not kill the supervisor on a timeout: work that outlives the short
synchronous grace (e.g. a sealed check longer than 30 s) keeps running in its
own session and settles asynchronously, writing its card when done. A restarted
run (`restart_used`) that finishes `done` behaves like any done run: it chains
the queue and records a card. A queue item that cannot be launched (malformed
or unlaunchable) is skipped so the next candidate is tried and the sealed
verdict of the draining run is still written. The janitor keeps the worktree of
a terminal run only while a real `cwd:"worktree"` sealed check is still
pending; once duty is acked (or no such check exists) it is reclaimed, so
never-acked runs and stranded sealed items do not pin worktrees forever.

`supervise --once` also reconciles missed terminal events: if `status.json` is
terminal but `events.jsonl` is missing, corrupt, or truncated, a terminal event
is synthesized from `status.json` (status is truth) and drained by the same
rules — never double-restarting or double-carding. `inbox list` shows pending
cards, `inbox ack <run_id>` removes one idempotently, and `inbox shadow
--patrol-file F` exits 1 naming any patrol run id absent from the inbox/drain
set.

A queue item may carry optional manager-sealed acceptance checks:
`{"cmd":[...],"cwd":"worktree"|"/abs/path","timeout_s":N}`. When a done run
matches its queue item (`run_id` or key), the supervisor runs the check with
the timer and writes only the captured tail (<=2000 chars) to
`<run_dir>/sealed-check.log`. Exit 0 records a `sealed_pass` card and chains
the next queue brief; nonzero or timeout records a `sealed_fail` card with
`sealed_check_failed` / `sealed_check_timeout` and does not chain. Cards carry
codes and paths only, and a re-run is a no-op once the event is acked. A full
queue brief (`key`,`repo`,`task`) may also include `sealed_checks`: it is
launched normally, the spec travels on the launched run's brief, and that
run's completion is gated on the check. Queue deletion and chaining are
intent-first: the launch/verdict intent is written to `supervisor-state.json`
before a queue item is unlinked, so a SIGKILL at any point resumes without
launching a following item.

Best-of-N grouping: a queue item (and `run start --group <id>`) may carry an
optional `group`; runs launched from it carry `group` in `status.json`. In
`supervise --once`, grouped `done` runs are settled together after their
sealed checks: the first grouped run whose check passes becomes the immutable
winner — `<runs_dir>/groups/<group_id>.json`
(`{"group","winner_run_id","sealed":"pass","ts"}`) plus a `group_winner` card.
Every other grouped run (pass or fail) gets a `group_loser` card with reason
`superseded` and never replaces the winner or chains the queue. If every
grouped run is terminal and none passed (as of the pass's start snapshot), one
`group_failed` card is emitted and no winner file is written; a peer that
finishes mid-pass is left for the next pass so it can still win. A re-run under
the supervisor flock never changes the winner or double-cards; ungrouped runs
keep the S1-S3 behavior.

## Docker environment

`--environment '{"class":"docker","image":"...","cwd":"/testbed"}'` runs the
worker inside a container (mini's `DockerEnvironment`, swebench config). The
worker's submission text becomes `patch.diff`; the container id is recorded in
status and the container is removed on completion, cancel, and wall-kill.
`pull_timeout` defaults to 1800s (multi-GB eval images); override in the spec.

## Outer acceptance (`agentkit_accept`)

Treats the patch as untrusted: isolated clone at base, apply patch, **restore
protected paths (tests, CI config) to baseline** — the SWE-bench official
method, not tamper detection — then run your checks with a scrubbed env and
per-check timeouts. Verdict is structured JSON with log paths, never inline
log text. Keep 1–2 checks hidden from the worker; select best-of-N on those.

Cheating-sample gate (issue #56): `verify` also attaches `flags` from
`agentkit_accept.cheat` and rejects with reason `cheat_detected` when a patch
games the tests — edits a test file that existed at baseline, deletes or
weakens assertions, hardcodes expected outputs from the brief, or touches
protected files. Run it standalone before spending a check budget:

```bash
python -m agentkit_accept.cheat --baseline DIR --patch FILE \
  --brief-text "expected output: 5"    # one line: {"ok":bool,"flags":[...]}
# or through the manager CLI:
agentkit accept-gate --baseline DIR --patch FILE [--brief FILE]
```

Exit 0 clean, 1 flagged (flag names: `test_file_modified`,
`assertion_deleted`, `assertion_weakened`, `hardcoded_expected_output`,
`constant_return`, `protected_path_touched`, `test_evasion`).

## Best-of-N (`examples/bestof.py`)

`examples/bestof.py` is the manager-side driver for the intended parallel
pattern: it starts N independent runs of the same task, polls `run status`
until each is terminal, judges every `done` patch with
`agentkit_accept.accept.verify` (protected paths restored first), and returns
the lowest-index attempt whose verdict is `pass`. Failed/empty attempts are
recorded without being judged, and the environment spec is passed through to
`run start` so Docker mode works unchanged.

```bash
python examples/bestof.py --repo /path/to/repo --task "fix the failing test" \
  --n 3 --check "python -m pytest -q tests" --protected "tests/**" \
  --runs-dir ~/.agentkit/runs --poll-seconds 2
```

It prints one line of JSON:
`{"winner_run_id":str|null,"patch":str|null,"attempts":[{"run_id","state","reason","verdict"}],"next":str}`.
Exit codes match the main CLI: 0 winner selected, 1 none passed, 2 usage
error, 3 environment error (including all `run start` calls failing). Attempts
use idempotency keys `<key-prefix>-<i>`; omit `--key-prefix` to derive a
stable prefix from the task hash.

## Run dir (`~/.agentkit/runs/<run_id>/`, override `--runs-dir` or `AGENTKIT_RUNS_DIR`)

`brief.json`, `status.json` (atomic tmp+rename), `events.jsonl` (append-only),
`trajectory.json`, `patch.diff`, `worker.log`, `sealed-check.log`,
`supervisor-state.json`, and a transient `active-command.json` while a local
command session is running. Worktrees under `<runs_dir>/worktrees/<run_id>/`,
queue items under `<runs_dir>/queue/`, cards under `<runs_dir>/inbox/`, and
best-of-N winner pointers under `<runs_dir>/groups/<group_id>.json`. A janitor
removes only marker-carrying paths strictly inside the runs dir; symlinks and
anything outside are never touched.

## Environment & secrets

- Key holder (default): the real API key never enters the worker. A sibling
  key-holder process holds it, accepts only the pinned OpenAI-compatible
  chat-completions path on loopback, requires a per-run caller token, strips
  worker auth headers, injects the real key only on the upstream leg, pins the
  model, caps `n`/`max_tokens`, and enforces request/byte/wall-clock budgets.
  The manager reads the holder source from the install tree without importing
  it, copies those bytes into a sealed memfd whose SHA-256 the child checks
  before execution under `python -I -S -B` with a stdlib-only `sys.path` (no
  repo, package root, `vendor/`, cwd, user-site, `.pth` or `__pycache__`) and a
  parent-constructed clean environment. It seals itself with
  `PR_SET_DUMPABLE=0`, refuses to start if `/proc/self/status` shows a tracer,
  and signals `HOLDER_READY`; only then does the manager send the credential
  over an initially empty inherited pipe. This trust boundary assumes the
  install tree is not worker-writable: if the package root lies inside the run
  worktree/repo, holder key handoff is refused fail-closed. A same-UID writable install tree
  means the holder source is plantable by a prior same-UID run: the manager's
  SHA-256 and memfd seal are self-consistent with
  the bytes read and the seal does not cover the writable tree. The manager
  therefore warns on stderr naming the writable package root or
  `key_holder.py` and records `holder_source_degraded=true`,
  `holder_source_status="degraded"`, and `holder_source_writable_path` in
  `status.json`; editable installs still run rather than being refused.
  The isolated supervisor bootstrap also pre-seeds `sys.modules[name] = None`
  for absent-on-Linux stdlib names `winreg`, `_winapi`, `_wmi`, `msvcrt`,
  `_scproxy`, and `nt` before adding package root/`vendor` to `sys.path` or
  importing package code, so worker-planted modules with those names cannot
  shadow them in the key-holding supervisor. Without bubblewrap,
  a same-UID residual remains (same-UID ptrace and session-oracle risk);
  `PR_SET_DUMPABLE=0`, the tracer check, and holder budgets narrow but do not
  eliminate it. The worker receives only a per-run holder token and the holder
  URL in its environment (no fixed public dummy and no real key), and can issue
  model calls while the run is live, bounded by holder budgets.
- Do not export `AGENTKIT_API_KEY` in a long-lived shell. A persistent export
  leaks the credential into every child process, terminal history, and
  `/proc/<pid>/environ` of unrelated commands. Supply it only to the one
  `agentkit run start` invocation (for example with a one-shot environment or a
  secret fd), then unset it. Scrubbing or unsetting an environment variable in
  a process does not erase the kernel's initial `/proc/<pid>/environ` area;
  `PR_SET_DUMPABLE=0` (the process seal) is the actual protection against
  same-UID `/proc` reads, and it must be applied before a credential is
  handled. Keyless commands (every command except `run start` and `supervise`,
  including `run status`, `run result`, `run list`, and the mutating
  `run cancel`) never read or need the API key and scrub inherited credential
  variables before spawning children. `run cancel` is keyless, not read-only.
- Default refusal: if the configured provider cannot be retargeted through
  the holder (missing/invalid `AGENTKIT_API_BASE`, a non-OpenAI provider
  prefix in `--model`/`AGENTKIT_MODEL`, or a stub run carrying a key), `run
  start` refuses by default with an error naming the reason. Only the explicit
  `--insecure-key-in-worker` flag allows the legacy in-worker key path; it is
  noisy on stderr and records tainted `key_mode="insecure_in_worker"` in
  `status.json` (never `"holder"`). No environment variable or config file can
  enable it.
- Supervisor handoff status: when an explicitly opted-in key-bearing
  supervisor launches a retry or queued run, that run records
  `key_mode="holder_via_supervisor"` in `status.json` (not plain `"holder"`),
  and the supervisor summary records `key_mode="supervisor_handoff"`.
- `ptrace_scope`: AgentKit reads `/proc/sys/kernel/yama/ptrace_scope`. A value
  of `0` warns on stderr and in `status.json`; `--strict-isolation` refuses to
  start when it is `0` or unreadable. Same-UID ptrace of the holder during the
  pre-seal window is not guaranteed to be blocked, and oracle abuse is bounded
  by holder budgets rather than eliminated.
- Env scrub: before any bash action the worker deletes every `*_API_KEY`,
  `*_TOKEN`, `*_SECRET` var from its own process so bash children never inherit
  them. Proxy/CA variables needed by the model client are allowlisted, with
  embedded URL credentials stripped from proxy URLs and `AGENTKIT_API_BASE`.
  Docker `forward_env` is opt-in and still filters secret-looking names. See
- Redaction: data artifacts are not logs. `patch.diff`, `brief.json`,
  supervisor intent/queue paths, result `next`, and recorded repo/runs paths are
  never substring-rewritten, even when a secret-named environment value is a
  common word such as `postgres`, `localhost`, `changeme`, or `12345678`.
  Log/free-text surfaces (status `detail`, events, trajectory, worker/supervisor
  logs) still redact exact known-secret values. If the exact known process API
  key itself appears in a data artifact, it is not silently rewritten: the run
  status is marked with `artifact_secret_detected: true`, the affected
  `artifact_secret_paths`, and an `artifact_secret_warning` (also surfaced by
  `run status`/`run result`). Positional rules still redact unmistakable
  credentials in logs (`Authorization: Bearer ...`, `X-Auth-Token`,
  `Private-Token`, API-key assignments) without corrupting template code,
  `ssh://git@...` remotes, or prose. Encoded-variant coverage beyond exact and
  known transforms is a best-effort backstop, not an isolation substitute. See
  [docs/SECURITY.md](docs/SECURITY.md) for the full honest contract, residual
  same-UID risk, and the explicit opt-in required before a supervisor receives
  the key without true UID isolation.
- Model client: vendored mini's `LitellmModel` when `litellm` is importable,
  else a built-in minimal OpenAI-compatible client
  (`AGENTKIT_MODEL_CLIENT=auto|litellm|minimal`).
  `AGENTKIT_CONTEXT_WINDOW` optional (default 200000).

## Layout

`agentkit/{cli,runner,store}.py` (wrapper), `agentkit_accept/` (outer
acceptance), `vendor/` (byte-identical mini + LICENSE + UPSTREAM — no edits to
vendored files; upgrade = re-vendor + golden replay), `tests/` (39 tests,
incl. golden replay, kill-worker terminal state, docker fake + env scrub).

Docs: [philosophy](docs/PHILOSOPHY.md), [design](docs/DESIGN.md),
[security principles](docs/SECURITY.md).

License: Apache-2.0 (vendored mini-SWE-agent is MIT, see `vendor/LICENSE.md`).
