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
