# Contract: Prompt condenser + sliced sequential dispatch （提示词精简器 + 切片顺序调度）

Owner proposal 2026-12-06 ~23:56, design approved by the owner the same night ("行就按这个开工"). Queue position: AFTER script sedimentation, BEFORE the smoothness package; ships inside 0.2.10 (the release chain is now FIVE changes: MCP grants → round-limit removal → script sedimentation → prompt condenser → smoothness).

## Problem (measured on our own tasks)

Wide dispatches stall in exploration and burn tokens:
- td90ee2 (round-limit removal): 98 rounds / 4.25M tokens with ZERO file edits before a manager steer; the worker's Bash activity was exclusively grep/sed survey tours. A single narrow files-first steer produced the first edit within 7 rounds.
- td12e84 (MCP grants): stalled twice the same way; files-first steers broke both stalls.
- Contrast t195ab2 (one-line fix, narrow dispatch): 11 rounds, clean pass.
Three causes, all addressed by this feature: (1) the task is too wide — the model's rational first move is to survey everything; (2) the worker prompt carries noise (full contract + full brief + a memory pack containing other tasks' outcome entries, re-read every round); (3) session resumes replay an ever-growing exploration history, so exploration inertia compounds.

Mainstream tools slice and sequence (Taskmaster: dependency graph, `next` dispatches one task; Kiro Task Runner: fresh session per step, only that step's context, tests + independent review gate each step, retry then re-plan). What they do not have is a dedicated CONDENSER: prompts assembled by the tool from slice records, measured against a token budget, with evidence packs delivered point-to-point. That is the differentiator and the core of this contract.

## Design

### 1. Slice plan （切片计划） — stored, first-class
- A plan belongs to a project and holds an ORDERED list of slices. Plans are stored by the tool (alongside task records), versioned, and inspectable from the CLI.
- Each slice record holds ONLY: `goal` (one small change), `evidence` (file:line references and/or short passages — pointers, not repo copies), `boundaries` (allow list for this slice), `checks` (acceptance commands for this slice), `kind` (`survey` | `build` | `integration`).
- The full contract/brief is NEVER copied into slices. Binding global clauses are referenced by pointer (e.g. "contract §stall-guard") and the manager keeps the whole; a slice carries only the clauses that bind it, quoted short.
- Slice 1 of a plan MAY be a `survey` slice: its deliverable is an evidence map (file:line list) stored on the plan; the tool attaches that map to every later slice's evidence automatically. Build slices in a plan with a survey slice are FORBIDDEN from open-ended exploration by instruction (targeted lookup for a line being edited is fine).

### 2. The condenser （精简器本体） — assembled, measured, budgeted
- The worker prompt for a slice is ASSEMBLED by the tool from the slice record: slice goal + its evidence + slice-relevant memory ONLY (entries filtered to the slice's files/tags — never the unfiltered global pack) + the slice's boundaries + its checks + the plan's one-line context (what the overall job is, in ≤2 lines).
- The assembled prompt is MEASURED at dispatch (token count reported on the plan/task record). A per-slice prompt budget applies (project-configurable; default set from our data — the assembled prompt, excluding evidence passages, should stay in the low thousands of tokens). Over-budget produces a named lint warning; a project flag can make it refuse dispatch (same philosophy as WP5 dispatch lint — the budget check lands as a lint rule).
- NO conversation history crosses slices. Each slice runs as a fresh task/session. The only carry-over is artifacts: files on disk plus a one-line result summary the tool records on the plan when a slice is accepted.

### 3. Sequential runner （顺序调度） — gated, bounded retries
- Build on the existing goal/task machinery; a slice IS a task. The runner dispatches slice k only after slice k−1 is ACCEPTED (verified_pass by the independent checker — a worker self-report never opens the gate).
- A failed slice is retried in a fresh session at most 2 times. After that the plan HALTS and surfaces to the manager for re-slicing (the usual diagnosis: the slice was still too big). No silent continuation, no unbounded retry.
- The plan's last slice is an `integration` slice (or a plan-level final check) running the FULL check set for the whole job — the guard against over-slicing losing cross-file coherence.
- v1 is strictly sequential: no parallel slices.

### 4. Reuse
- A completed plan's slices can be copied into a new plan as a template (v1: copy is enough). Proven slice shapes are assets, same philosophy as script sedimentation. Slices never handle credentials.

## Non-goals (v1)
- No auto-slicing by a model: the MANAGER authors slices. (Auto-slicing is a later question, judged on v1 evidence.)
- No changes to backend execution, the verify/accept machinery (reuse as-is), or the supervisor.
- No parallel execution, no cross-plan scheduling.

## Amendment 2026-12-07 (owner) — the condenser owns the FULL prompt funnel

The owner extended the design the night it was approved: the condenser is not only the slice scheduler — it is the SINGLE assembly point for everything that finally reaches the model. Every component of the worker prompt passes through it, is condensed against ONE total budget, and the exact final version is what gets dispatched. The components:

1. **Task requirement** — the slice goal + what "done" means for this slice.
2. **Relevant memory** — memory retrieval is a CONDENSER STEP, not a pre-packed dump: the condenser queries the memory store with the slice goal, ranks candidates (relevance, verified-usefulness, recency — the WP1/WP2 signals), and packs them into a memory sub-budget. Today's behavior (an unfiltered top-N pack that included other tasks' failure stories) is exactly what this replaces.
3. **Evidence pack** — the file:line code passages for this slice (hand-written in v1, WP3-generated later).
4. **Skills** — the skill texts this slice mounts.
5. **Boundaries** — allow list, forbidden zones, explicit don'ts.
6. **Acceptance checks** — the commands and pass criteria for this slice.
7. **Binding contract clauses** — only the clauses that bind this slice, quoted short (never the whole contract).
8. **Resume state** — a compact state summary (done / current step / next step / blockers) when a slice is a continuation; never a history replay.

Mechanics:
- Each component has a SUB-BUDGET; the sub-budgets sum to the slice's TOTAL prompt budget. When the total overflows, trimming follows a fixed priority: lowest-ranked memory entries first, then evidence passages (by rank), never the requirement, boundaries or checks.
- Condensing is selection, not just truncation: duplicates across components are dropped, and a memory entry contradicted by a newer verified entry is dropped in favor of the newer one.
- The condenser emits the final prompt as an inspectable artifact plus a short manifest (what was included, what was cut and why) recorded on the plan — the manager can audit exactly what the model received.
- This makes the smoothness retrieval engine (WP1/WP2) a supplier to the condenser: retrieval returns ranked candidates; the condenser decides what fits.

## Amendment 2026-12-07 #2 — the pack.py engine (owner-supplied design, manager-verified, MERGED)

The owner brought a second design (written by Claude with the codebase open) for the condensing ENGINE. The manager spot-verified its four most specific claims against the repo — ALL confirmed: `tasks.py:1480` resume diff hard-truncated at `diff[:6000]` (plus `worker.py:794 RESUME_CHARS = 6000`); token estimation really is `len(json.dumps(...)) // 4` (models.py:392, worker.py:321) — materially wrong for Chinese; memory rendering really uses `json.dumps` per field (memory.py:71); `HandoffPacket` exists (protocol.py:717). The two designs merge: THIS contract's slice plan + sequential gating is the SCHEDULER SKELETON; the pack.py design is the ENGINE that assembles and condenses each slice's prompt. Adopted from it:

- **Single funnel**: a new `agentkit/pack.py`; ALL backends (builtin + 5 external) take their worker prompt ONLY from pack.py — today each backend assembles its own, so no condensing rule can take effect in one place.
- **Six-step pipeline (all script, no model)**: (1) clean — strip blank lines/pleasantries/duplicate sentences, run diffs and logs through the existing C-08 filters (the resume diff goes through the git-diff filter instead of the raw 6000-char cut); (2) dedup across sources by content hash + memory id (brief vs pack duplicates die here); (3) select — skills/docs split by section headings, bound rule sections kept whole, the rest BM25-scored against the slice goal, unselected sections collapse to a one-line table of contents the worker can `read` on demand; (4) partitioned budgets — rules+skills / memory / code / history each capped, filled by score; REAL token counting (tiktoken when available, else CJK-aware estimation — never char/4); (5) render — one fixed plain-text template (memory renders as plain text, not JSON), stable content first (rules, skills, memory) and volatile content last (goal, code, previous result) to maximize prompt-cache hits; (6) PROTECTED-TOKEN validation — file paths, symbol names, numbers, acceptance commands and the user's own words found in the inputs must survive verbatim in the output; anything missing is restored. This validation is what makes aggressive condensing safe.
- **Manifest**: pack emits the prompt plus `pack.json` (per-zone tokens, what was kept, what was dropped) — the discard list this contract's auditability clause requires. CLI: `agentkit pack --task ID`, `--raw` shows the uncondensed original; `[pack]` config can disable.
- **Phasing**: P1 the funnel itself (pure script — biggest win, lowest risk); P2 pre-selected code (BM25 + symbols attach full relevant functions + surrounding signature skeletons — this is WP3 arriving early, and it kills the worker's most expensive first exploration rounds); P3 RELAY CARDS — after a slice is accepted, a script generates a state card (files changed, key decisions, open issues) that becomes the next slice's "previous result" input (richer than this contract's original one-line summary — adopted as the standard); P4 optional model fallback — only if still over budget after scripting, a free model condenses ONLY the history and docs zones (never code), hash-cached so identical content is condensed once.
- **Eval gate per phase**: compare tokens-per-verified-pass task against the pre-phase baseline; a phase whose pass rate drops does not merge.

## Relationship to the smoothness package
- WP3 evidence packs become the automated source for slice `evidence` (v1 accepts hand-written evidence — the manager already works this way).
- WP4 resume pack stays: it governs deaths INSIDE a slice; the condenser governs the spaces BETWEEN slices.
- WP5 dispatch lint absorbs the prompt-budget rule (it meets the ≥2-proven-dispatches graduation bar: td12e84 + td90ee2 both stalled on wide prompts).

## Acceptance shape
- End-to-end demo on a real multi-file change from our history, run as a sliced plan: every slice passes its own check, the gate never opens on a failed slice, the plan completes with the integration check green.
- Metrics reported side by side: total worker tokens + rounds of the sliced run vs a comparable unsliced baseline from our task records. The sliced run must not be worse on total tokens, and its first file edit must land inside the first build slice's early rounds.
- Sabotage controls: (a) an over-budget slice prompt is flagged by lint BEFORE dispatch; (b) a plan with a deliberately failing slice check does NOT advance to the next slice; (c) slice 2's assembled prompt contains no slice-1 conversation content (grep proof on the assembled prompt artifact).
- Full suite green apart from the 6 known environmental failures; manual/SPEC sync within the standing token budgets (full <5000, per-command <450).


---

## Amendment 2026-12-07 — C-22 merged in (owner approved, manager review)

The owner supplied the C-22 design (memory v2 + packer; archived verbatim at
hidden_files/contract-c22-memory-v2.md) and approved merging it into this chain per the
manager's review. For the condenser step:

- C-22 P1 is the phase-1 blueprint: tokens.py (CJK-aware estimation), pack.py zone budgets
  (rules 300 / decisions 600 / procedures 400 / memory 800 / skills 1200 / docs 1200 /
  resume 1500; goal + checks unlimited and must-keep), the pack.json manifest format of
  C-22 §3.9, section-level skill/doc selection, resume diff through the git-diff filter.
- C-22's hard safety property is adopted: `[pack] enabled = false` must reproduce the
  pre-pack prompt byte-for-byte (snapshot test), the only addition being pack.json.
- C-22 §7's adversarial fixture `eval/fixtures/memory_rejected/` (goal诱导走被否方案 X,
  assert the diff does not adopt X) is part of this step's acceptance, as is the
  eval --pack on|off comparison (pass rate must not drop; tokens per passed task must not
  rise; offline it must strictly fall or hold).
- The condenser step starts with C-22's paperwork slice: register C-22 in
  docs/v1.0-baseline.md §9 and place the design at docs/c22-memory-v2-packer.md.
- Phase 2 absorbs C-22 P2 (memory fields L0/L1/kind/evidence, decisions category with
  anchor-forced injection, write-time merge, used/helped attribution, three-way RRF
  recall) — see the smoothness contract amendment; C-22 P3 (project pages, procedures,
  mid-task reminders) follows; C-22 P4 merges with this contract's P4 model fallback.
- Manager revisions to C-22: used/helped are computed from pack.json manifests joined
  with acceptance outcomes (worker self-report only as the external-backend fallback);
  Jaccard ≥ 0.8 auto-merge additionally requires same kind + anchor overlap, otherwise
  proposal-only.
