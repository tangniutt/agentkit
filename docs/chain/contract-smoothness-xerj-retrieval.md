# Contract — Smoothness: XERJ-grade hybrid retrieval, resume packs, evidence packs, dispatch lint

Owner direction, 2026-12-05 ~22:28 CST: reference XERJ's search (fast + accurate) to raise
task efficiency; the smoothness work ships INSIDE release 0.2.10, dispatched immediately
after the current queue (MCP grants → round-limit removal → script sedimentation), NOT
after the release. Memory search must be at least as smooth as XERJ's — aim to beat it
using signals XERJ does not have.

## Why (measured on td12e84, 2026-12-05)

- One task lived through 27 worker sessions (26 resumes); every restart re-pays
  orientation (re-reading contract + target files). Several sessions died after a
  single tool call.
- Gateway logs, last 300 DeepSeek-V4.1-Flash calls: prompt tokens avg 51,596
  (median 37,271, max 255,964); latency avg 21.4 s/call. The model re-reads the whole
  accumulated context every round — that, not file IO, is the "reading takes forever".
- Only 192/300 calls carried cache tokens; on hits 95% of the prompt was cached.
  Misses come from channel failover (TokenRouter records no cache) and restarts.
- Roughly half of the worker's tool activity is finding/reading (grep + read), and it
  re-does that discovery after every restart. There is no code index.

## Reference: XERJ's recipe (xerj.org, audited 2026-12-02, re-checked 2026-12-05)

- ONE persistent index holding a text field (BM25) and a dense_vector field (kNN);
  a single `hybrid` query fuses both ranked lists with Reciprocal Rank Fusion
  (RRF, k=60). No second datastore, no client-side re-ranking.
- BM25 catches exact terms (error strings, function names); vectors catch the same
  idea in other words; fusion rewards agreement while admitting strong single-signal
  hits.
- XERJ's agent-memory store adds two ideas worth adopting: time-decay scoring and
  token-budget-aware retrieval (pack results to a token budget).

## Work packages

### WP1 — Hybrid retrieval engine for agentkit memory (upgrade FD2a `select_for_task`)
- Extend the existing FTS5 index: same SQLite store gains an embedding per memory
  entry; retrieval runs BM25 and cosine-kNN arms and fuses with RRF (k=60).
- Embeddings are LOCAL and OFFLINE: free, bilingual (our corpus is Chinese + English),
  ONNX-class lightweight runtime, model ≤ 500 MB on disk, no torch-sized dependency,
  no external API calls carrying memory text, no new resident process.
- Corpus is small (thousands of entries): in-process cosine over stored vectors is
  acceptable; do NOT build or embed a search server.
- Incremental updates: writing/updating a memory entry updates its vector in place;
  no full-index rebuilds on the dispatch path.
- Graceful degradation: if the embedding model is unavailable, retrieval falls back
  to today's BM25-only behavior and dispatch never breaks.

### WP2 — Beat-XERJ re-ranking (signals a general search engine does not have)
Applied after RRF fusion, before packing:
- Verified-usefulness boost: an entry cited by a task that reached verified_pass
  gains rank; an entry superseded or contradicted loses rank (decay, not deletion).
- Certainty: verified entries outrank unverified notes at equal relevance
  (certainty tagging from the 2026-12-02 essay-#2 audit, still missing today).
- Recency time-decay (adopted from XERJ agent memory).
- One-hop link expansion: entries link to tasks, files and skills; linked entries
  may enter the fused list at a discount (small-scale analogue of Qoder's subgraph
  expansion).

### WP3 — Code evidence packs (the Qoder move, our engine)
- Index project code in the same engine: chunk by symbol where cheap (Python via
  `ast`; other languages by line windows), each chunk carrying file:line refs.
- New manager-facing command (name at implementer's discretion, e.g.
  `agentkit context pack`): given task text + a token budget, emit a pack file —
  top fused passages with file:line references, packed to the budget
  (token-budget-aware, as in WP1's reference). Packs mount at dispatch through the
  existing `--doc` / `--memory` plumbing. The worker starts with the relevant code
  in hand instead of grepping for it.

### WP4 — Resume pack (kill the re-orientation tax)
- The worker maintains a compact state summary in the task record at stage
  boundaries: files completed, current step, next step, open blockers.
- On resume, the runner injects the resume pack plus hybrid-retrieved memories
  (WP1) ahead of the worker's first round.
- Acceptance metric: in a kill/resume fixture, the resumed session reaches its
  first file edit within 3 rounds.

### WP5 — Dispatch lint (dispatch experience as a native mechanism)
- Owner question answered 2026-12-05: dispatch experience is layered — judgment
  stays in skills; invariants become code. `task create` validates the brief:
  required sections present (goal, steps, boundaries, acceptance), an explicit
  budget, at least one check command. Missing pieces produce a named warning
  list; a project config flag may make the lint refuse creation.
- A lesson graduates from skill text to a lint rule only after it has been proven
  in ≥ 2 real dispatches (same bar as script sedimentation).

## Acceptance

- A fixed evaluation set built from real history: ≥ 20 real queries with
  known-relevant memory entries AND ≥ 20 with known-relevant code passages,
  drawn from past tasks. Hybrid retrieval must beat BM25-only on recall@5 and
  MRR on that set, for both surfaces.
- Sabotage control: a variant with shuffled embeddings (or the vector arm off)
  must score strictly worse than the full hybrid on the same set — a check that
  passes on the broken variant is invalid.
- Kill/resume fixture proves the WP4 3-round metric.
- Full test suite green (6 known environmental failures excepted); manual SPEC
  sync for any new/changed command within the manual token budgets; index +
  model memory footprint measured and reported in the task outcome.
- Signed commits; no credentials in any index; scope frozen to WP1–WP5.

## Dispatch split (manager, at dispatch time)

- Task A: WP1 + WP2 (memory retrieval). Task B: WP3 + WP4 (packs). Task C: WP5
  (lint). Sequential, each with the 20-minute watchdog per the standing rule.
- All three land BEFORE the 0.2.10 release; the release then contains: MCP
  grants, round-limit removal, script sedimentation, and this smoothness package.
- Manager-side practices needing no code (effective immediately, not part of
  these tasks): evidence-pack briefs written by the manager by hand until WP3
  lands; worker traffic pinned to the caching gateway channel (AMD Global)
  where the manager controls routing.


---

## Amendment 2026-12-07 — C-22 merged in (owner approved, manager review)

The owner supplied the C-22 design (archived at hidden_files/contract-c22-memory-v2.md)
and approved the merger. Consequences for this package:

- WP2 is REPLACED by C-22 §4.4's three-way RRF recall (k = 60): (1) FTS BM25, (2) anchor
  hits (entry anchors ∩ the task's touch set — anchors already exist on entries today),
  (3) recency by `updated`. Plus C-22 P2's supporting fields: evidence/contradicts lists,
  superseded_by exclusion, used/helped attribution computed from pack.json manifests
  joined with acceptance outcomes (not worker self-report alone). No embeddings in the
  default path.
- WP1's embedding arm is DEMOTED to conditional: it is built only if the C-22 §7 eval
  (fixed query set; hybrid must beat BM25-only on recall@5 and MRR) shows the three-way
  RRF insufficient. The eval decides; no 500 MB model is carried speculatively.
- WP3 (code evidence packs) and WP4 (resume pack) are unchanged — note the condenser
  contract now consumes WP3's packs and C-22 §3.7 routes resume diffs through the
  existing git-diff filter.
- WP5 (dispatch lint) is unchanged.
- Dispatch order inside the chain: the condenser step (with C-22 P1 + P2) runs first;
  this package's remaining work (WP3, WP4, WP5, and WP1 only if the eval demands it)
  runs after it.
