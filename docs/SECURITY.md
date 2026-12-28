# Security principles

## Credential handling (what is and is not guaranteed)

AgentKit's model client runs inside the worker process, so the worker
process necessarily holds the API key in memory while the agent loop is
running. The guarantee is narrower than "the worker never sees the key":
**worker bash commands and managed artifacts do not receive the key, and the
key is not readable through same-UID `/proc` after finalization.**

- The key is captured before launch, delivered only over an inherited pipe
  fd (never argv or child environment), held in a mutable `bytearray`, and
  overwritten with zeroes when the run finishes. The pipe fd is closed once
  used; the worker never restores `PR_SET_DUMPABLE=1`.
- Worker bash children get a strict whitelist environment. Secret-looking
  names (`*_API_KEY`, `*_TOKEN`, `*_SECRET`, cloud/DB credentials) are
  dropped; `AGENTKIT_API_BASE` and proxy URLs are stripped of userinfo and
  credential query parameters before entering the worker.
- Proxy and CA variables (`HTTP(S)_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`,
  `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, and lowercase
  proxy spellings) are allowlisted so proxied model endpoints work; embedded
  proxy credentials are stripped.
- Redaction is a backstop only: it covers plain, URL-encoded, base64/base64url,
  hex, reversed, rot13, and gzip representations of credentials plus URL
  credentials in persisted run files. Free-text substring and encoded-variant
  replacement is limited to credential values at least 8 characters long;
  shorter values (for example `1`, `true`, `test`, or `e`) are not globally
  substituted because doing so would corrupt diffs, paths, status text, events,
  and dashboards. Short credentials are still redacted when their position
  identifies them as credential material (secret-named fields, URL userinfo or
  query credentials, Authorization/x-api-key headers, and Bearer tokens). The
  8-character floor is a false-positive trade-off, not a security boundary: a
  short credential outside a credential position is not covered. Redaction is
  not a substitute for isolation and does not attempt every possible encoding.
- Worker descendants are adopted through Linux child-subreaper support and
  known descendants/session leftovers are SIGKILLed before terminal status is
  published; a process that deliberately clears its environment or detaches
  in the race between the descendant snapshot and delivery is outside that
  cleanup guarantee. The worker's `/proc/<pid>/mem` and `/proc/<pid>/environ`
  remain non-dumpable for its entire lifetime.
- Where the unprivileged probe finds working bubblewrap, untrusted worker
  bash commands and manager-sealed checks run inside it: `/` is read-only,
  source/package/site-packages (and repo `.git` hooks/config) are read-only
  even below `/tmp`, and only the worktree, run dir and tmp paths are
  writable. This is filesystem confinement and user/IPC/UTS namespaces, not
  a UID change.
- No secrets in code, tests, logs, or docs. Status output carries paths and
  diffstats only. The tool holds no accounts and does no telemetry, account
  rotation, or limit bypass.

## Residual risk and explicit opt-in

The feasibility probe in this environment found unprivileged user namespaces
(`unshare -Ur`), bubblewrap present, nsjail absent, and no `newuidmap`/subuid
helper; an unprivileged bubblewrap namespace preserves the caller's host UID
and cannot mount a fresh `/proc` here. Bubblewrap is still used for worker
command and sealed-check filesystem confinement, but **true cross-UID
isolation is not available by default.** The worker runtime process itself
must stay outside the bwrap mount namespace so its supervisor hook can create
follow-up worktrees. Consequences:

- Any same-UID process can still read files the user can read, and code
  running as the same UID can modify user-writable installation paths. A
  malicious worker with a pre-existing write capability is not fully
  contained by AgentKit alone; use a dedicated UID, container, or host-level
  sandbox for hostile repositories.
- The manager/CLI process has a brief interpreter-startup window after
  `exec` before Python code can set `PR_SET_DUMPABLE=0`. An already-running
  same-UID attacker can read the inherited environment during that window.
  Likewise, an externally invoked key-bearing `agentkit` CLI started with a
  poisoned `PYTHONPATH`/cwd can execute `sitecustomize` before the package
  is imported; agentkit cannot retroactively control the parent user's
  interpreter flags. Do not export `AGENTKIT_API_KEY` in a long-lived shell
  shared with untrusted processes and do not launch the CLI with an
  attacker-writable `PYTHONPATH`; prefer a dedicated environment or secret
  fd. Agentkit-spawned key-holding processes use `python -I -S` with an
  explicit sys.path and clear cwd/PYTHONPATH.
- Supervisor and key-holding Python subprocesses are started with `-I -S`,
  an explicit trusted `sys.path`, no `PYTHONPATH` and a cwd outside the
  worktree, so `sitecustomize.py`, `usercustomize.py`, `.pth` files and cwd
  import poisoning from worker-writable paths are not imported.
- Handing the API key to a supervisor (automatic retry/queue chaining) is
  **refused by default** when no true UID isolation is available. The
  supervisor still drains events and runs sealed checks, but it cannot pass a
  credential to follow-up runs. Operators who accept the same-UID residual
  risk can explicitly opt in with `AGENTKIT_ALLOW_UNISOLATED_KEY=1` (or
  `agentkit supervise --once --allow-unisolated-key`). This opt-in is never
  enabled implicitly.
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

## Acceptance cannot be gamed by editing tests

Outer acceptance applies the patch to a clean checkout, then restores
protected paths to baseline before running checks. A worker that edits
tests to pass gains nothing — the edits are reverted, not detected and
argued about. The audit cheating samples (issue #56) are the gate for
this behavior.

In addition, `agentkit_accept.cheat` audits the diff against the baseline
and flags test-file edits, assertion deletions/weakenings, brief values
hardcoded as answers, and protected-path touches. `verify` attaches those
`flags` and rejects a gamed patch with reason `cheat_detected` even when
the check itself passes. Managers can run the gate alone:
`python -m agentkit_accept.cheat --baseline DIR --patch FILE` (or
`agentkit accept-gate ...`) prints one line of JSON
`{"ok":bool,"flags":[...]}` and exits 0 clean / 1 flagged.

## Supply chain

- Only MIT / Apache-2.0 / BSD code is copied, with attribution in
  NOTICE. No-license code is never copied; GPL is not taken by default.
- Vendored mini-SWE-agent is byte-identical to upstream, so its
  provenance is auditable by diff.
- Prior-art checks before building are read-only: strangers' code is
  never run outside an isolated environment without credentials.

## Reporting

Security issues: open a GitHub issue without exploit details, or
contact the maintainer through the repository. There is no bounty;
this is a free open-source tool.
