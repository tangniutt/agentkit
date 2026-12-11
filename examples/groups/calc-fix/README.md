# Group example: two parallel fixes, a readonly review, a gated integration

`add` and `sub` both declare `paths: ["calc.py"]`, so the group auto-serializes them (one
writer at a time) and records why in `auto_serialized` and in the stored group.json. `review`
is readonly: it must not change files (a diff is reported as `readonly_violation`) and it can
use the second concurrency slot. `integration` waits on `add` and touches `tests/` only, so its
paths do not serialize it against the calc.py writers.

Dependencies are **single-parent** in 0.3.0, so this group joins nothing; a real join would be
a follow-up subtask that waits on one branch and reads the others' stored handovers.

    agentkit group create --file examples/groups/calc-fix/group.json
    agentkit group status GID            # reconnectable, ≤1500 tokens
    agentkit group wait GID --timeout 900

The group does not merge anything: it accepts verified passes (`task accept` semantics) and
leaves the branches for you. Reports land in `~/.agentkit/groups/GID/handovers/<subtask>.json`.
