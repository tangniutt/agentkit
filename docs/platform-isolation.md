# Platform notes: isolation tiers and Windows

C-26 WP6. `agentkit doctor` reports what actually works on this host.

- **docker** (preferred on cloud VPS): the probe runs `true` in the smallest local image
  with `--network none`; it never pulls. No local image reports `no_local_image`.
- **bubblewrap**: the probe really launches `/usr/bin/true` in a new namespace. A `bwrap`
  binary on PATH is not evidence; some manager VMs install it and cannot launch it.
- **policy**: no process jail, always available, `enforced: false` (post-checked, not blocked).

`[sandbox] mode`: `auto` takes the strongest working tier and falls back to policy; `required`
fails closed with `AK-SANDBOX-UNAVAILABLE` when no enforced tier works; `policy`/`off` unchanged.

**Windows**: native Windows is policy-only (docker/bubblewrap probes do not apply), so `auto`
reports `enforced: false`. Windows support is WSL only; the production path is a Linux VPS.

## Task groups (C-26 WP6 slice 2)

`agentkit group create --file group.json` runs several subtasks as ordinary tasks and
schedules them from a pure decision function. State lives under the **manager home**, not the
repo: `$AGENTKIT_HOME/groups/<id>/group.json|state.json|events.jsonl|handovers/` (default
`~/.agentkit/groups/`). It is disk-only, so a replaced manager VM resumes where it stopped;
a corrupt `state.json` is reported as `AK-GROUP-STATE` with the path, never a crash loop.

Scheduling rules, and what they mean on a host like this one:

- **Accepted, not finished.** A child dispatches only after its parent's independent verifier
  returned `pass` AND the manager accepted it (`accepted: true`). A parent that exits 0 but
  never passes, or passes and is never accepted, holds the gate.
- **Joint memory.** `agentkit doctor` reports `write=2, readonly=2` because each pool is
  measured alone. The group scheduler draws both from one post-reserve budget, so it never
  schedules a write and a readonly worker at once when that exceeds the host. The reported
  `slots` in `group status` are that joint view.
- **Paths overlap** between concurrent write subtasks adds a `paths-overlap` dependency edge
  in the schedule (visible in `auto_serialized` and in the stored group.json); `--allow-overlap`
  keeps them parallel. It never silently runs two writers over one path.
- **Budget** (`token_budget`) is checked when a dispatch is considered. A running subtask is
  never killed by it; the group can end `partial`.
- **Terminal states**: `done` (every subtask accepted), `partial` (some accepted, some not),
  `failed` (none accepted). Descendants of a failed/rejected subtask are `blocked` and reported,
  never auto-dispatched.
- **Reconnect**: `group status` reads only files on disk and stays under 1500 tokens for eight
  subtasks; `group wait` drives the scheduler and can be killed and rerun at any point.

## Readonly presets and evidence (C-26 WP6 slice 4)

`kind` also accepts `explore` and `review`, both in the readonly allocation family (they draw
the readonly memory/CPU numbers and never a write slot). A preset is data: a role goal template
(when the subtask declares no goal of its own), a read/search posture, an output shape and the
same scheduling/verification/acceptance machinery as write subtasks.

- **Honest enforcement.** 0.3.0 does not pin a helper's worktree at the process level, so the
  subtask record says `readonly.enforced: false` and names the installed sandbox mode. The real
  backstop is the post-hoc diff refusal: a `readonly`, `explore` or `review` subtask that
  changes files is recorded as `readonly_violation` and not accepted.
- **Review** subtasks must follow exactly one write subtask (`AK-GROUP-REVIEW`) and at most one
  review is allowed per branch. The review receives its parent's diff as pre-screen input and its
  findings are advisory: they are recorded on the group record and never accept or reject anything.
- **Evidence packs** (`agentkit.evidence`): `{source, findings[{file, line, claim}],
  stamp{git_head_sha, paths_mtime_hash}, tokens}`. `is_stale(pack, root)` expires a pack when a
  cited file changes; `needs_explore(subtask, evidence)` is the deterministic trigger (no
  evidence and paths empty or more than `[groups] explore_path_limit` -> explore first; 1-3 pinned
  files skip it; fresh evidence skips; stale evidence explores again).
- **Routing**: a fresh pack from an ACCEPTED, declared `explore` parent rides the slice-3 seam
  into the child's budgeted resume zone (cap `[groups] evidence_tokens`, truncation recorded in
  the pack's dropped items, never a must-inject zone). Stale packs are refused and recorded.
  Auto-insertion of explore subtasks at dispatch is slice 5.
- `agentkit group check --file group.json` validates and reports a definition without creating
  state or dispatching (<=1500 tokens): the normalised subtasks, auto-serialised edges with
  reasons, the explore trigger's WOULD-BE insertions, joint envelope fit and the budget shape.
  A readonly preset row also names its output shape: an `explore` writes an evidence pack, a
  `review` an advisory pre-screen verdict (never an acceptance).

Racing, supplier spreading, auto-inserted explores and the duty officer's group watch are slice 5.

## Explore auto-insertion, supplier spreading, officer group watch, reserve (C-26 WP6 slice 5)

**Auto-insertion** is a create-time decision, not a second engine. A write subtask where the
slice-4 trigger fires (`evidence.needs_explore`: no evidence and paths empty or more than
`[groups] explore_path_limit`) gains an inserted `explore` parent with the deterministic id
`explore-<id>`; the write's original parent, if any, becomes the explore's parent, so the group
stays single-parent (explore -> write). The insertion is recorded in `state.json` as
`inserted_explores` (reason `explore-trigger`) and in `group.json`; it counts against
`budget.max_tasks` and the allocation weights. An insertion that would overflow `max_tasks` is the
named `AK-GROUP-EXPLORE` error (split the group or pin 1-3 paths) -- never a silent skip.
`[groups] explore_auto=false` turns the insertion off. A declared explore already on the chain is
never duplicated. Evidence from the accepted inserted explore routes back to the write child by the
slice-4 path unchanged.

**Supplier spreading.** `[groups] supplier_aliases` names gateway model ids. Their health is
MEASURED from the WP0 gateway ledger (`usage.alias_health`: success ratio over `alias_window_s`,
where a success is a row whose `stream_status.status` is `ok`), or DECLARED healthy when a
subtask has too few measured rows for the alias (the count is reported) -- a number that was not
read is never presented as measured. Only with **>=2 healthy** aliases does the scheduler spread
subtasks round-robin (recorded per subtask as `alias_assigned`) -- the healthy basis. Exactly one
healthy alias pins every subtask to it; zero healthy aliases **holds** new dispatch with a
recorded reason in `group status` (`aliases.mode=hold`); running subtasks finish, and a declared
per-subtask alias is never reassigned. Config without `[groups] supplier_aliases` behaves exactly
as before (each subtask's own alias stands).

**Officer group watch** (`duty/officer.py`). Progress is token consumption OR log growth OR repo
activity; measured consumption alone keeps a worker alive regardless of edits, and an unmeasured
ledger is never zero. The progress clock excludes box paused/cooldown spans (a gap in the
officer's own poll cadence) from both no-progress and `max_runtime`, so an unreachable box/SSH is
never a death. The hard stop needs zero measured consumption AND no log/repo activity for
`progress_timeout_s` (default 1800 s); only then does it redispatch, and only with a manager
PRE-QUEUED steer brief (`state["steer"]`, distinct from feed-next-after-completion `queue`).
A group job is never relaunched raw: the officer writes `RESTART_REQUESTED` (attempt+1, reason,
cap) and stands down (exit 5); the group scheduler consumes it through the dispatch seam.

**Reserve budget.** A budgeted group (`budget.token_budget` > 0) splits into a reserve
(`budget_reserve_pct`, default 15%) -- restart caps draw from it -- and a pool assigned by
weights (`weight_explore` 0.5, `weight_write` 1.0, `weight_multifile` 1.5 for a write with more
than `weight_multifile_paths` paths). On acceptance the MEASURED underspend (WP0 numbers) returns
to the reserve; an unmeasured subtask reclaims nothing and is recorded. Crossing
`budget_alarm_pct` (80%) records one `budget_alarm` event and never a stop. `group status` and
`group check` show the reserve shape. Nothing is predicted or queued by estimated cost.

Racing (best-of-n) remains out of 0.3.0, as the baseline defers it.

## Decision seats (C-26 WP6): advisory, off by default

A **decision seat** asks an optional structured-decision model one question per seat and receives
a calibrated probability per named option (`agentkit/decision.py`, stdlib `urllib` only). The seat
is generic: the reference configuration is a Gemini Decision 1 endpoint
(`POST /v1beta/decisions`, model `gemini-decision-1`), but any endpoint that speaks the same
request shape works. AgentKit stays provider-agnostic and offline by default.

**Off by default.** `[decision] enabled = false` is the default; a config without the table, or
with it disabled, produces byte-identical output and makes no transport call. Any failure --
disabled, no key, HTTP error, timeout, malformed answer, an answer naming an option the question
did not offer -- returns a labelled `unavailable` result with a reason. A seat degrades to today's
behaviour, never blocks a job and never guesses. Transport is injectable, so the test suite never
opens a socket.

**Keys are names.** `[decision] key_env` is the NAME of the environment variable holding the key.
The key is read at call time, sent only in an authorization header, and never written to config,
code, records, logs or tests. The settings a diagnostic prints carry `key_env` and `key_present`
(a boolean), never a value.

**FREE-TIER DATA WARNING.** A free tier may use submitted content to improve the provider's
products. Configure a decision seat only for PUBLIC project content. Never send private repository
content, credentials, customer data or anything under NDA to a free-tier decision endpoint.

The three seats are **advisory only**: acceptance stays with the manager, the officer's limits are
unchanged (no contract/scope edits, no merge/release/push, no alias reassignment, screen
preliminary) and every record is labelled preliminary.

* **Officer pre-screen** (`duty/officer.py`). When a worker completes and `[decision]` is enabled,
  the officer asks `complete` / `next_step` questions over the worker's seven-field report BEFORE
  the generative screen. A high-confidence "complete" still gets the generative screen -- the
  decision never replaces it and never declares acceptance. A low-confidence answer (below
  `confidence_threshold`, default 0.8) or a `send_back` top choice is recorded as an escalation
  in the handover log (`DECISION-ESCALATE`, with the probability that triggered it) for the
  manager. The verdict is recorded on the state as `decision`, labelled preliminary.
* **Explore trigger** (`agentkit/groups.py`). The deterministic `evidence.needs_explore` rule
  stays authoritative: a rule-triggered explore is NEVER removed by a decision answer. Where the
  rule SKIPS (1-3 pinned paths, fresh evidence) the seat is consulted on goal-text semantics and
  may RECOMMEND an explore. Insertion happens only when `[decision] explore_recommend_insert=true`
  (default false = record-only) AND confidence is at/above the threshold; the recommendation,
  confidence and action taken are recorded in group state (`decision_seats`) and warnings with
  reason `decision-explore`.
* **Tool selection** (`agentkit/pack.py`). The pack tools zone keeps mandatory tools
  unconditionally and BM25 as the baseline. An enabled seat may rank the BM25 candidate set for
  the task goal; the ranking is recorded in the pack manifest (`manifest["tools"]["decision"]`:
  model, top choice, confidence, applied or record-only). It is applied only with
  `[decision] tool_rank_apply=true` (default false), and even then it may only reorder/select
  WITHIN the candidate set: a mandatory tool is never dropped and no tool outside the catalog is
  ever added.

**Escalation discipline everywhere.** A confidence below the threshold escalates to the existing
path (generative screen / manager / deterministic rule), recorded as `escalated` with the
probability that triggered it. No seat ever silently acts on a low-confidence answer. A recorded
recommendation that was not applied is a named `AK-GROUP-DECISION` warning.

**One off switch.** `[groups] explore_auto=false` turns the whole explore engine off: neither
the deterministic trigger nor the decision seat is consulted, so a group created with it behaves
exactly as one without `[decision]` at all.

## Builtin worker deferred loading (C-26 WP1 item 5)

`agentkit/deferred.py` gives the builtin worker the same tools-zone selection the external
backends get through `mcp-filter`. It runs only when `[pack] tools_deferred = true` AND the task
has an active tools zone; otherwise the worker's surface and system prompt are byte-unchanged.

* **Core up front, the rest advertised.** The worker's own tools (`read`, `edit`, `run`,
  `finish`, granted `script__<name>`, ...) are loaded from round 1. Every tool the scheduler
  selected is a one-line directory entry -- `server:tool -- description` -- in the system prompt;
  no MCP `input_schema` is in the initial request body.
* **Load on first use.** `tool_search(query, k)` BM25-ranks the tools the task is granted, loads
  the full schema of its hits into the model tool list, and returns compact signatures. An
  advertised name is callable directly too: the call loads first, then forwards through
  `mcp_stdio` to the real server (spawned lazily, closed with the run).
* **Grants are structural.** The gate is `pack.in_scope`, the same rule `mcp-filter` enforces, so
  a tool outside the task's grants cannot be loaded, found by search, or smuggled back in. A
  refused load is one `tool_load` event with `AK-TOOL-DEFERRED`.
* **Budgeted and prefix-stable.** Loading is capped by `[pack] tools_tokens` (the tools zone
  budget, default 1500); crossing it refuses the load with a recorded reason. Within a run the
  tool list only grows, so the cached prefix keeps its hit until the worker compacts.
* **Deterministic.** Advertisement order, the directory text and the initial surface are sorted
  and clock-free: the same pack produces byte-identical bytes.
