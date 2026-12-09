# C-24: Optional decision model (owner order 2026-12-09, target 0.2.12)

Owner's concept: add a small local decision model; work gets smoother /
faster; when no decision model is present, the original flow runs
unchanged. Manager's verdict: YES with guardrails — the model is an
optional accelerator in advisory seats, never a judge. (This un-parks the
2026-12-08 decision; that park was about a resident judge model, which
this is not.)

## Deployment facts (verified 2026-12-09 on InstaBox backup-1)

- 4 vCPU AMD EPYC, 7.8 GiB RAM (6.9 GiB available while a worker + gateway
  run), 4 GiB swap, 16 GiB free on /data. Capacity is ample.
- Reference runtime: llama.cpp server (OpenAI-compatible), model
  Qwen2.5-1.5B-Instruct GGUF Q4 (~1 GiB) — 0.5B/3B also fit; pick by eval.
- Bound to localhost on the box; started on demand by a script, NOT a
  resident service (the box auto-pauses; cold start is a normal state).

## Hard invariants

1. **Optional, off by default.** `[decision_model]` config: endpoint,
   model name, timeout (default ~2 s). Unset = feature absent.
2. **Fallback is the product.** Not configured / timeout / any error /
   low-confidence output → the ORIGINAL flow runs, behavior identical to
   0.2.10/0.2.11. Every engagement and every fallback is logged in events
   (counts must be measurable at the acceptance exam).
3. **Advisory seats only (v1):** (a) curator proposal pre-triage scoring,
   (b) pack memory pre-filter assist (candidate narrowing before RRF —
   RRF still decides), (c) dispatch-lint hints. The model proposes/scores;
   deterministic rules and the manager/worker judgment decide. It NEVER
   gates acceptance, merges, or safety checks.
4. **No credentials, no user text leaves the box** — inputs are the same
   redacted texts the existing paths already handle; secret-scan rules
   still apply first.
5. **Eval gate before default-on:** fixed eval set, with vs without —
   task latency and verified-pass rate. Ships present but OFF unless the
   eval shows a real gain; the numbers go in the release notes.

## Also in 0.2.12: fixes for 0.2.10 problems

- Worker-death detection loop: port the 2026-12-03 claude_code fix to the
  Codex / Qoder / Cursor backends (same fragile loop, known debt).
- Plus whatever the owner's production acceptance exam of 0.2.10/0.2.11
  finds — failed items loop back as fix tasks into this version.

## Sequencing

Register now; implement AFTER C-23 (0.2.11) lands — one heavy job at a
time on the box. Baseline registration in docs/v1.0-baseline.md as the
next section after C-23's §11, done at branch opening.
