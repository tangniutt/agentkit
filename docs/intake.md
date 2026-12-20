# Intake chain + immutable intent (upgrade queue item 3, 0.3.81)

Turns a fuzzy owner brief into an **owner-confirmed, immutable, versioned intent** that tasks can
reference. Off by default.

```toml
[intake]
enabled = true            # default false: intake commands refuse (AK-CONFIG), nothing is written
strong_model = "big"      # optional model alias for the strong-model steps (sharpen; spec later)
skip_tiers = ["direct"]   # default; tiers from agentkit/tiers.py that skip the chain
```

## Chain (`agentkit/intake.py`)

Fixed order; every run of a step is one row in the record's `steps` log
(`{step, at, strong, model, tokens, source, ...}`):

1. **repo** (查仓库) — deterministic: the `evidence` index (symbols + 40-line windows) and file
   checks answer what the code can: named paths exist?, named identifiers defined where?, where does
   this live (symbol/path rank)? Answers go to `repo_facts` with file:line evidence.
2. **grill** (盘问) — only what the repo could not answer becomes an owner question (max 5), plus
   "what observable result means done?" when the brief names no test/check, and the vague phrase
   when the router saw one. The code is never re-asked to the owner.
3. **sharpen** (深入理解, strong-flagged) — may add requirements (`added_by_sharpen`): deterministic
   rules (regression test when no done-test was given, manual/docs on CLI changes, slices for
   plan/design tiers), plus up to 3 from `strong_model` when configured. Runs **before**
   confirmation.
4. **reframe** (对齐术语) — brief words mapped onto repo identifiers (`terms`).
5. **restate** (复述) — one plain text: goal, repo facts, owner answers, terms, assumptions, and
   "Added by sharpen (approve by confirming):" with every addition.
6. **confirm** (owner 确认门) — human only: a process with `AGENTKIT_WORKER_TASK` or any actor
   other than `human` is refused `AK-SELF-ACCEPT` (P0-B pattern). Needs a current restatement (an
   answer after restate clears it).

Small briefs: a tier in `skip_tiers` (from `tiers.route`) skips 1–4; the record gets the brief as
its restatement and still needs confirmation.

## Record

`.agentkit/intents/<id>/v<N>.json`: `schema, id, version, status (draft|confirmed), parent,
brief, route, chain, steps, repo_facts, questions, assumptions, added_by_sharpen, terms,
restatement, confirmed, sha256`. `sha256` = SHA-256 of the canonical JSON without `sha256`.

- A confirmed version is immutable: `answer`/`restate`/rewrite → `AK-INTENT-IMMUTABLE`; a file
  edited after confirmation fails its sha256 check with the same code.
- A change is a new version: `agentkit intake start --from ID ["new brief"]` → `v<N+1>` draft with
  `parent = {version, sha256}`; answers to identical questions carry over.
- Tokens: a model-backed step records the client's reported `usage` (`{in, out, total}`); a
  deterministic step or a reply without usage records `null`, never 0.

## Commands

`agentkit intake start "<brief>" [--from ID]` · `intake answer ID QID "text"` ·
`intake restate ID` · `intake confirm ID` (owner) · `intake show ID [VERSION]`.

`agentkit task create ... --intent ID` (needs `[intake] enabled`) refuses an unconfirmed intent
(`AK-INTENT-UNCONFIRMED`), stores `intent = {id, version, sha256}` on the task, and never rewrites
the intent. Without `--intent` task records are byte-identical to 0.3.80.

## to-spec → to-tickets (queue item 4, 0.3.82; `agentkit/tickets.py`)

```toml
[intake]
spec = true                      # default false: spec/tickets refuse (AK-CONFIG), nothing written
spec_tiers = ["plan", "design"]  # default; the complexity trigger (tiers from agentkit/tiers.py)
```

Input is a **confirmed** intent only (`intake.verified`: unconfirmed → `AK-INTENT-UNCONFIRMED`).
Spec and tickets live in `.agentkit/specs/<id>/` and reference the intent as `{id, version,
sha256}`; the intent file is never written.

- `agentkit intake spec ID [--force]` — runs only when the intent's tier is in `spec_tiers` or
  `--force`; otherwise `{spec: null, skipped: why}` and nothing is written. Record
  `spec-v<N>.json` (versioned, sha256): requirements (goal, owner answers, sharpen additions) and
  acceptance commands (backticked commands / test files the owner named). Strong-model step
  (`strong_model`) with a deterministic fallback; tokens as in the intake steps (`null`, never 0).
- `agentkit intake tickets ID [FILE] [--force]` — the contract graph: tickets
  `{id, goal, paths (write set), checks, depends_on}` + group `integration_checks`. Source: FILE
  (manager-authored), else the strong model, else one deterministic ticket over the files the repo
  step located. A triggered intent needs its spec first (`AK-USAGE`). Writes `tickets-v<N>.json`
  and `group-v<N>.json` (a valid group definition) only after the precheck passes.

Precheck (deterministic, fail closed; a rejected model graph falls back to the deterministic
planner with `model_graph_rejected` recorded, a rejected FILE is refused):

| Rule | Code |
|---|---|
| every ticket has checks; 2+ tickets need `integration_checks` | `AK-TICKETS-NOCHECK` |
| `depends_on` names known tickets | `AK-GROUP-PARENT` |
| dependencies are acyclic | `AK-TICKETS-CYCLE` |
| tickets that could run concurrently (neither an ancestor of the other) have disjoint write sets (`groups.paths_overlap`); an empty write set is refused | `AK-TICKETS-CONFLICT` |
| the export passes `groups.validate` (single parent, ≤8, schema) with no serialisation edge | `AK-GROUP-*` |

**Group integration acceptance.** A group.json may carry `integration_checks` (absent = unchanged
behaviour). When every subtask is accepted the scheduler runs them once on a throwaway worktree of
the base with every accepted write subtask's stored diff applied in topological order: all pass →
`done`; a diff that does not apply or a failing check → `failed` (`state.integration` holds the
result, `group status` shows `integration`). A status-only step reads `integrating`, never `done`.
`group check` lists them.

Not yet: rejecting a single sharpen addition (today: start a new version), dispatch reading the
restatement into the pack, integration checks inside the bubblewrap sandbox (they run as the
manager, like the manager's own checks).

Sources: the chain shape follows pstack (Lauren Tan) and mattpocock/skills (both MIT); ideas only,
no code copied.
