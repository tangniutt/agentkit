# Philosophy

agentkit is a coding tool **for agents, not for humans**. Personal agents
already exist; what they lack is a coding worker they can drive smoothly
without a human in the loop. That is the whole product.

## Simple and effective

The founding requirement. Every layer must earn its place by measurement,
not by sounding reasonable. Our own history is the evidence: the v0.3.x
control layers (zero-edit brakes, shared wall budgets, memory pack,
scheduler) each sounded sensible alone; together they scored 16/40 with
13 empty patches against the bare loop's 33/40. The census located the
damage precisely, and the rebuild deleted the layers.

## Simple and efficient: script before model

If a deterministic script can do a job reliably, a model in that loop
is pure cost — latency, rate limits, failure modes, injection surface.
The duty supervisor is the worked example: restarting an infra-dead
run once, running acceptance, picking a best-of-N winner by hidden
checks, launching a pre-queued slice are all rules, so the supervisor
is a script. Models are spent only where judgment is actually needed.

## Help the manager, never control the worker

Exploring for the worker, remembering for the worker, and nagging the
worker all measured as negative work. Help belongs on the manager side:
a lean brief (only what bash cannot discover), machine-readable status,
outer acceptance with hidden checks, environment preparation. The worker
loop itself stays a bare bash loop — slow is not stuck, zero edits is
not idle.

## The manager remembers, the worker starts clean

There is no memory layer in the tool. Continuity, judgment, and project
knowledge live with the manager agent; each worker run is a fresh,
isolated worktree with a self-contained brief. Memory may return only
if it beats "the worker bashes it itself" in a measured ablation.

## Honest numbers

Benchmark claims state their limits: n=40, noise bands, what did not
participate. A flattering number gets examined before it gets quoted.
Fully open-source, no charging — the data is the calling card.
