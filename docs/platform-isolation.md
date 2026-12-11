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
