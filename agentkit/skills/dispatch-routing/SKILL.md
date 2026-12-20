---
name: dispatch-routing
description: "Choose and pin the model supplier for a worker dispatch: one task runs on one supplier via a pinned model alias, probed with a real call before dispatch, and is reassigned only on genuine supplier failure. Use whenever dispatching or resuming a task whose model is served by more than one supplier/channel behind a gateway."
seat: manager
---

# Dispatch Routing

## Mission

A dispatch is not finished when the brief is written. Which supplier actually serves
the worker's model decides the task's speed, cache warmth, and failure modes. Route
deliberately: pin the supplier, probe the real gate, and treat reassignment as a
manager decision — never let a gateway's silent per-request rotation choose for you.

## Rules

- **One task, one supplier.** Dispatch on a pinned alias: a model name that exactly
  one channel/supplier serves (in new-api-style gateways: the alias goes in that
  channel's model list + model mapping + abilities row, and nowhere else). A generic
  model name served by several suppliers is a rotating name — do not dispatch
  long tasks on it when a pinned alias exists.
- **Probe the real gate, never a proxy.** Before dispatching, make one real minimal
  completion call on the EXACT alias you are about to dispatch. Status pages, balance
  counters, quota percentages and host-memory readings are proxies whose definitions
  differ from the gate's own; the gate's answer outranks every proxy. (War story: a
  task sat paused ~6 hours because resumes were gated on a host memory percentage,
  while a real call through the gateway passed instantly. Another: a supplier's
  points were exhausted and generic traffic had been silently failing over for
  hours — discovered only when a pinned-alias call returned that supplier's own
  quota error.)
- **Cache is the speed.** Same supplier + stable conversation prefix = warm prompt
  cache (measured 93–95% of prompt tokens cached on the caching supplier). Rotation
  to a supplier that does not record or honor cache makes every round re-read the
  full context at full latency. When candidate suppliers tie on quality, prefer the
  one with working prompt cache; treat a no-cache supplier as a fallback, not a peer.
- **Know each supplier's failure modes before you need them.** Quota pools (shared
  vs per-channel — two channels on one provider account may drain one pool, or be
  separate pools; verify, don't assume), key expiry dates, latency profile, cache
  support. Supplier state is volatile: re-probe at dispatch time, never trust
  yesterday's balance.
- **Reassign only on real failure.** Quota exhausted, supplier down, repeated
  stream deaths killing the worker — these justify switching the task to another
  pinned alias, as a deliberate decision recorded in the task record (from, to, why,
  probe evidence). A transient error, a single slow call, or a proxy metric looking
  bad does NOT justify a switch: switching costs the warm cache and the session's
  accumulated context.
- **A mid-task supplier death is an infrastructure stop.** Pause, probe the pinned
  alias; resume on the same alias when it recovers. Switch once, deliberately, only
  when the probe proves the supplier — not the network, not the gateway — is the
  failure.

## Method

1. List the candidate suppliers for the model and their pinned aliases.
2. Probe each candidate alias with one real minimal call; record which answered,
   which refused, and why (read the error body — it names the real gate).
3. Pick: quality first, then cache support, then measured latency. Note suppliers
   that are exhausted or down so the next dispatch skips the discovery cost.
4. Dispatch with the pinned alias as the task's model; record the choice and the
   probe results alongside the brief.
5. While the task runs, attribute every infrastructure stop before acting: gateway
   down, supplier down, quota, or worker crash are different failures with
   different remedies.
6. On genuine supplier failure, switch the task to the next pinned alias once,
   record the switch, and continue. Do not switch back mid-task.

## Anti-patterns

- Dispatching on a rotating generic name "because failover is safer" — failover
  trades a visible, decidable failure for invisible cache loss and mixed latency.
- Gating a dispatch or resume on a dashboard number instead of a real call.
- Switching suppliers because one call was slow.
- Assuming two channels on the same provider share one quota pool (or don't)
  without a probe that proves it.
