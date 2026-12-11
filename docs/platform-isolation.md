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
