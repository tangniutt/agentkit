# Skill seats (upgrade queue item 2, 0.3.80)

A bundled skill's `SKILL.md` front matter may declare which seat it is written for:

```yaml
---
name: qa-engineer
description: "..."
seat: worker        # manager | worker | any; absent = no seat (today's behaviour)
---
```

- `manager` — supervisor-side discipline (dispatching, grading, routing, accepting). Never mounted
  into a worker pack when enforcement is on.
- `worker` — procedure a dispatched worker follows.
- `any` — usable from either seat.
- An unknown value parses as `invalid` and fails closed (treated like `manager`).

Only the front matter counts; a `seat:` line in the body is not metadata.

## Bundled skills

| Skill | Seat | Why |
|---|---|---|
| acceptance | manager | issues the acceptance verdict; workers never accept (P0-B) |
| ai-dev-team | manager | orchestrates phases, sizing and dispatch |
| chief-architect | manager | owns the baseline and change control |
| cost-efficient-ai-development | manager | grades tasks and routes models |
| dispatch-routing | manager | pins/probes suppliers for a dispatch |
| manager-dispatch | manager | the manager's dispatch discipline |
| code-reviewer | any | reviewer checklist + worker-side receiving-review discipline |
| tech-lead-integration | any | integration runs can be a task or the manager's own step |
| domain-architect | worker | one domain design, submitted upward |
| qa-engineer | worker | executes the test strategy |

## Enforcement (off by default)

```toml
[skills]
enforce_seats = true   # default false
worker_tokens = 300    # 200-400, default 300; effective skills-zone budget of a worker pack
```

`pack.build` is the worker funnel (every backend's context comes from it), so its seat is `worker`.
With enforcement on, the skills zone proposes each mounted skill filled on its own against
`worker_tokens` (with its own "sections not included" pointer), tagged with its seat and a BM25 rank
against the goal. The **arbiter** (`agentkit/arbiter.py`, step 1c "seat gate") then disposes, on the
same single path every other zone goes through:

1. every candidate of a `manager`/`invalid` skill is dropped (`seat:manager` / `seat:invalid`);
2. of the remaining skills only one is kept — the highest goal rank, ties to mount order; the rest
   are dropped `seat:skill-cap`;
3. the skills zone cap is `worker_tokens`. Must sections (front matter, rules/red-line headings) of
   the kept skill are still never refused; `[pack] skills_tokens` (default 1200) stays the hard
   ceiling and `worker_tokens` can never exceed it.

The manifest gets `skill_seats = {enforced, pack_seat, worker_tokens, ceiling, max_skills, mounted
[{skill, seat, rank}], kept, dropped [{skill, seat, reason, kept_instead?}]}`, and each refused item
appears in `dropped` / `arbiter_decisions` with its `seat:*` reason. `pack audit` does not flag the
refused skill's must sections (they never rendered).

With `[pack] enabled = false` there is no arbiter (skill texts go straight into the goal), so
`task create` fails closed with `AK-SKILL-SEAT` when it would mount a manager/invalid skill or more
than one skill.

Off (the default) nothing is parsed and packs, manifests and task records are byte-identical to
0.3.79 for the same SKILL.md inputs. The bundled SKILL.md files themselves gained one `seat:` line,
so their mount version hashes change once.

Not covered yet: there is no manager-seat pack today (direct-mode packs mount no skills), so
`seat: worker` skills are never refused anywhere; the default-on decision waits for benchmark data.
The seat-metadata idea comes from the 2026-12-21 Arena review folded into the upgrade queue; no
third-party code was copied.
