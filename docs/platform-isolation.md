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

Racing, readonly-helper presets, evidence packs, handover-into-resume and the duty officer's
group watch are slices 3-5; a readonly subtask today is detected as a scope violation
(`readonly_violation`) when it changes files, not blocked at the process level.
