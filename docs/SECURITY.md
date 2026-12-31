# Security principles

## Credential handling and holder mode (what is and is not guaranteed)

AgentKit's default model path is a sibling key-holder proxy process. The real
API key never enters the worker: the manager starts the holder before the
worker, and the worker receives only a public dummy key plus the holder's
loopback URL.

- **Holder mode boundary:** the holder is a session oracle only: it keeps the real
  key out of the worker's environment, argv, and files, and on the upstream leg
  strips worker-supplied `Authorization`/proxy headers, injects the real key
  only for the pinned OpenAI-compatible chat-completions path, refuses
  redirects, and enforces request, byte, and wall-clock budgets. This is not a
  hard same-UID security boundary when bubblewrap is unavailable: a same-UID
  process cannot read a reusable credential from the holder only when kernel or
  container isolation blocks ptrace and /proc access; without bubblewrap the
  same-UID residual remains, so use a dedicated UID/container for hostile code.
- **Holder process seal:** the manager reads `key_holder.py` from the install
  tree without importing it and copies those bytes into a sealed memfd; the
  child checks the SHA-256 before execution under `python -I -S -B` with a
  parent-constructed clean environment (no inherited worker proxy/CA values, no
  `PYTHON*` variables, no manager `HOME` inheritance, and a stdlib-only
  `sys.path`: no repo, package root, `vendor/`, cwd, user-site, `.pth` or
  `__pycache__` entry). The install tree must not be worker-writable: if the
  package root lies inside the run worktree/repo, the manager refuses holder key
  handoff fail-closed. A same-UID writable install tree makes the holder source
  plantable by a prior same-UID run: the SHA-256 check and memfd seal are
  self-consistent with whatever bytes were read and the seal does not cover the
  writable tree. The manager warns on stderr naming the writable package root
  or `key_holder.py` and records `holder_source_degraded=true`,
  `holder_source_status="degraded"`, and `holder_source_writable_path` in
  `status.json` instead of failing closed, so editable installs remain usable.
  The holder calls `PR_SET_DUMPABLE=0` (Linux `prctl` via
  stdlib `ctypes`), refuses to continue if `/proc/self/status` reports a
  non-zero `TracerPid`, and only then writes `HOLDER_READY`. The manager sends
  the credential over an initially empty inherited pipe *after* `HOLDER_READY`;
  no pre-filled secret pipe exists before exec/seal, and seal failure is
  fail-closed. The holder itself uses only the
  Python standard library. A holder is never restarted after its worker has
  started.
- **Holder caller auth and request pins:** the worker receives a per-run random
  holder token, never the fixed public dummy key alone and never the real key.
  Requests with no token, a wrong token, or the fixed dummy key receive `403`.
  The holder pins the configured model and refuses `n != 1` or
  `max_tokens`/`max_completion_tokens` above its cap.
- **Do not export `AGENTKIT_API_KEY` in a long-lived shell.** A persistent
  export exposes the credential to every child process, shell history, and
  `/proc/<pid>/environ` of unrelated commands. Pass it only to the single
  `agentkit run start` invocation (one-shot environment or secret fd), then
  unset it. Scrubbing or unsetting an environment variable in a process does
  not erase the kernel's initial `/proc/<pid>/environ` area; the `dumpable=0`
  process seal (`PR_SET_DUMPABLE=0`) is the actual protection against same-UID
  `/proc` reads, and it must be applied before a credential is handled. Keyless
  commands (every command except `run start` and `supervise`, including
  `run status`, `run result`, `run list`, and the mutating `run cancel`) never
  read or need the API key and scrub inherited credential variables before
  spawning children. `run cancel` is keyless, not read-only; key handoff to the
  holder uses a one-time channel.
- **Default policy:** a run whose provider/config cannot be retargeted through
  the holder refuses to start by default, with an error naming the reason,
  before a run directory or worktree is created. That includes a missing or
  invalid `AGENTKIT_API_BASE`, a non-OpenAI provider prefix in
  `--model`/`AGENTKIT_MODEL` that the OpenAI-compatible holder cannot retarget,
  and deterministic stub-transcript runs that still carry a credential.
- **Insecure opt-in taint:** only the explicit
  `--insecure-key-in-worker` flag allows the legacy in-worker key path. That
  mode is noisy (stderr warning) and tainted: `status.json` records
  `key_mode="insecure_in_worker"`, never `"holder"`. No environment variable,
  task brief, or config file value can enable it; the explicit CLI flag is
  the only switch. On that legacy path (and for keyless/fd plumbing), the
  real credential is delivered over a private inherited pipe fd
  (`--api-key-fd`; never argv or child environment) and read only after the
  process sets `PR_SET_DUMPABLE=0`. The in-worker model client keeps its own
  zeroable buffer; authenticated proxy credentials are delivered over a
  separate private `--model-proxy-fd` pipe and remain scoped to model
  requests.
- **ptrace_scope:** AgentKit reads
  `/proc/sys/kernel/yama/ptrace_scope` when present. A value of `0` produces a
  warning on stderr and in `status.json` by default. `--strict-isolation`
  refuses to start when the value is `0`, and also when the sysctl cannot be
  read (because strict isolation cannot verify the holder's ptrace boundary).
- **What is not guaranteed:** no secret exists in the holder process or its
  secret pipe before the seal and `HOLDER_READY` gate, but same-UID ptrace of
  the holder is not guaranteed to be blocked after sealing when
  `kernel.yama.ptrace_scope=0` or when a process has `CAP_SYS_PTRACE`. A
  same-UID worker can also act as a session oracle: it can send requests
  through the holder while the run is live. Oracle abuse is not prevented; it
  is bounded only by holder request, byte, model/token, and wall-clock budgets,
  and the holder is stopped when the worker exits.
- The worker's `AGENTKIT_API_BASE` and proxy URLs are stripped of embedded
  credentials. Proxy and CA variables are allowlisted for the model client,
  but the holder receives proxy configuration only over its private secret
  pipe, never through inherited environment. Worker shell and Docker command
  environments see only sanitized proxy URLs without credentials.
- Worker bash children get a strict whitelist environment. Secret-looking
  names (`*_API_KEY`, `*_TOKEN`, `*_SECRET`, cloud/DB credentials) are dropped.
  The in-worker model client (holder mode or explicit insecure opt-in) keeps
  its copy in a zeroable buffer and temporary environment values are scoped to
  the model query; unauthenticated proxy URLs are unchanged.
- Redaction is a backstop only: it covers plain, URL-encoded, base64/base64url,
  hex, reversed, rot13, and gzip representations of credentials plus URL
  credentials in persisted run files. Free-text substring and encoded-variant
  replacement is limited to credential values at least 8 characters long;
  shorter values (for example `1`, `true`, `test`, or `e`) are not globally
  substituted. Short credentials are still redacted when their position
  identifies them as credential material (secret-named fields, URL
  `user:pass@` userinfo, URL query credentials, Authorization/x-api-key/
  X-Auth-Token/Private-Token headers, and API-key assignment forms).
- Data artifacts are not logs. `patch.diff`, `brief.json`, supervisor
  intent/queue paths, result `next`, and recorded repo/runs paths are never
  substring-rewritten, even when an env secret-named value is a common word
  (`postgres`, `localhost`, `changeme`, `12345678`). Free-text log surfaces
  (status `detail`, events, trajectory, worker/supervisor logs) still redact
  exact known-secret values. If the exact known process API key appears in a
  data artifact it is not silently rewritten: status carries
  `artifact_secret_detected: true`, `artifact_secret_paths`, and an
  `artifact_secret_warning`, and `run status`/`run result` surface that flag.
  The 8-character floor and encoding transforms are false-positive/backstop
  trade-offs, not security boundaries: a short credential outside a credential
  position, or an unenumerated encoding in a log, is not covered. Redaction is
  not a substitute for isolation and does not chase arbitrary encoding variants.
- Worker descendants are adopted through Linux child-subreaper support and
  known descendants/session leftovers are SIGKILLed before terminal status is
  published; a process that deliberately clears its environment or detaches
  in the race between the descendant snapshot and delivery is outside that
  cleanup guarantee.
- Where the unprivileged probe finds working bubblewrap, untrusted worker
  bash commands and manager-sealed checks run inside it: `/` is read-only,
  source/package/site-packages (and repo `.git` hooks/config) are read-only
  even below `/tmp`, and only the worktree, run dir and tmp paths are
  writable. This is filesystem confinement and user/IPC/UTS namespaces, not
  a UID change. AgentKit intentionally does **not** use bwrap's PID namespace
  or mount a fresh procfs: commands must keep host-visible PIDs so timeout,
  cancel, and finalize can identify, signal, and verify the bwrap process and
  all its descendants (including nohup/setsid leftovers). The doctor and
  `sandbox_status()` surface this as the explicit `pid-namespace-unavailable`
  degradation.
- No secrets in code, tests, logs, or docs. Status output carries paths and
  diffstats only. The tool holds no accounts and does no telemetry, account
  rotation, or limit bypass.

## Residual risk and explicit opt-in

The feasibility probe in this environment found unprivileged user namespaces
(`unshare -Ur`), bubblewrap present, nsjail absent, and no `newuidmap`/subuid
helper; an unprivileged bubblewrap namespace preserves the caller's host UID
and cannot mount a fresh `/proc` here. Bubblewrap is still used for worker
command and sealed-check filesystem confinement, but PID/proc namespace
isolation is intentionally not applied (host PIDs stay visible and killable),
and **true cross-UID isolation is not available by default.** The worker runtime process itself
must stay outside the bwrap mount namespace so its supervisor hook can create
follow-up worktrees.

Consequences:

- Any same-UID process can still read files the user can read, and code
  running as the same UID can modify user-writable installation paths. A
  malicious worker with a pre-existing write capability is not fully
  contained by AgentKit alone; use a dedicated UID, container, or host-level
  sandbox for hostile repositories.
- Same-UID ptrace of the holder is limited by `PR_SET_DUMPABLE=0` after the
  seal executes; the holder also refuses if `TracerPid` is already non-zero.
  Because the credential is not sent until after `HOLDER_READY`, no secret is
  present during the pre-seal `exec` window. A host with
  `kernel.yama.ptrace_scope=0` remains a residual risk; use
  `--strict-isolation` to refuse when the host sysctl is `0` or unreadable,
  or use a dedicated UID/container.
- The holder runs with a stdlib-only `sys.path` and loads its code from a
  sealed memfd after a SHA-256 check of bytes read from the install tree; the
  install tree must not be worker-writable, and holder handoff is refused when
  the package root lies inside the run worktree/repo. Repo, package root,
  `vendor/`, cwd, user-site, `.pth` and `__pycache__` entries are never
  consulted. The supervisor and other key-holding Python subprocesses are
  started with `-I -S`, no `PYTHONPATH`, and a cwd outside the worktree, keeping
  the stdlib ahead of package root, `vendor/` and site-packages so a planted
  module cannot shadow stdlib in the next key-holding process. Before adding
  package root/`vendor` or importing package code, the isolated bootstrap
  pre-seeds `sys.modules[name] = None` for the absent-on-Linux stdlib names
  `winreg`, `_winapi`, `_wmi`, `msvcrt`, `_scproxy`, and `nt`, so planting
  those modules under package root or `vendor/` cannot shadow them in the
  key-holding supervisor. Without
  bubblewrap, the same-UID residual remains: same-UID code can still inspect
  user-writable paths and, where kernel policy permits, key-holding processes.
- Handing the API key to a supervisor (automatic retry/queue chaining) is
  **refused by default** when no true UID isolation is available. The
  supervisor still drains events and runs sealed checks, but it cannot pass a
  credential to follow-up runs. Operators who accept the same-UID residual
  risk can explicitly opt in with `AGENTKIT_ALLOW_UNISOLATED_KEY=1` (or
  `agentkit supervise --once --allow-unisolated-key`). This opt-in is never
  enabled implicitly and does not enable `--insecure-key-in-worker`. Runs
  launched by such a key-bearing supervisor record
  `key_mode="holder_via_supervisor"` (not plain `"holder"`), and the supervisor
  summary records `key_mode="supervisor_handoff"`.
- `agentkit doctor` reports the measured probe result and the residual-risk
  warning. It does not print credential values.

## Isolation

- Each run works in its own git worktree (or docker container); the
  source repo is never modified by a run.
- The janitor only deletes its own run dirs/worktrees (marker-checked,
  symlink-refusing whitelist). Nothing else on disk is touched.
- Docker runs are killed with their container; no orphan containers.
- Local worker commands run in a per-command session; agentkit reaps that
  verified session after each command and on cancel/wall-kill, so normal
  `nohup`/`&` background processes do not survive run end. Worker subreaper
  cleanup kills adopted descendants before terminal status is published;
  process-group cleanup always verifies member identity before signalling.

## Acceptance trust is exit-code-only

Outer acceptance applies the patch to a clean checkout, restores protected
paths to baseline, and audits the diff for test cheating. It then runs the
acceptance check and trusts the check process's **exit code only**: exit `0`
means accepted, non-zero means rejected. Acceptance does not parse check
output or independently prove semantic correctness beyond that exit code;
exit-code-only trust is the contract, and the cheat audit plus protected-path
restore are the compensating controls.

## Supply chain

- Only MIT / Apache-2.0 / BSD code is copied, with attribution in
  NOTICE. No-license code is never taken by default.
- Vendored mini-SWE-agent is byte-identical to upstream, so its
  provenance is auditable by diff.
- Prior-art checks before building are read-only: strangers' code is
  never run outside an isolated environment without credentials.

## Reporting

Security issues: open a GitHub issue without exploit details, or
contact the maintainer through the repository. There is no bounty;
this is a free open-source tool.
