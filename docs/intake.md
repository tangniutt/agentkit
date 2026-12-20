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

Not yet: to-spec / to-tickets (queue item 4), rejecting a single sharpen addition (today: start a
new version), dispatch reading the restatement into the pack.

Sources: the chain shape follows pstack (Lauren Tan) and mattpocock/skills (both MIT); ideas only,
no code copied.
