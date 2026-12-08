# C-23: Language policy (owner order 2026-12-09, ships as 0.2.11)

Owner's words (corrected — an earlier "不用英文" was the owner's typo; the
requirement is the opposite): conversation language follows the user; the
final step fed to the model is preferably in English; model-written records
are all in English; three things are never translated.

## The policy (five rules)

1. **Chat follows the user.** Model↔user conversation uses the language the
   user uses / asks for. No fixed conversation language.
2. **Final instruction in English.** The final step / instruction handed to
   a model for implementation is preferably English.
3. **Original preserved + English summary.** The user's original requirement
   text is stored verbatim (never rewritten, never trimmed away) and an
   English summary is attached alongside it.
4. **Model-written records in English.** Everything a model writes for the
   record — memory entries, decisions, project pages, resume packs, slice
   plans, curator proposals — is written in English.
5. **Never translated:** (a) the user's original requirement text (rule 3);
   (b) code, error messages, and file paths; (c) quoted proper nouns.

## Implementation shape (on top of 0.2.10, main f60981a)

- Config: `[language]` section — `chat = "auto"` (follow user),
  `brief = "en"` (final instruction language), `records = "en"`.
  Validated like other sections; invalid values rejected with a registered
  error or the existing config error path.
- Task records: optional `goal_original` (verbatim user text) +
  `goal_summary_en` (English summary). `task create` accepts
  `--goal-summary-en`; when present, both are stored. The pack goal zone
  renders original verbatim (must-keep, never trimmed) followed by the
  English summary; `pack.json` manifest gains `language` block +
  `goal_original` / `goal_summary_en` hashes and a `summary_missing` flag
  when no summary was supplied (pack still works).
- Pack rules zone carries a short deterministic language directive to the
  worker stating rules 1/2/4/5 (fits the existing rules-zone budget;
  `[pack] enabled=false` byte-identical fallback must stay byte-identical).
- Model-written record paths use English templates/prompts: auto-memory
  (task-failures / model-stats writers), curator proposals, decisions,
  project pages, resume pack render, slice plans. Audit the 0.2.10 code for
  non-English template strings on those paths and fix them. User-typed text
  (e.g. `memory add` by hand) is stored as typed — rule 5(a) spirit:
  never silently rewrite user text.
- Manual: `task create --goal-summary-en` is a command-surface change →
  sync `agentkit/manual.py` SPEC, regenerate `docs/agent-manual.md`,
  respect the hard budgets (full <5000 tok, per-command <450, overview
  <1900). Baseline: register C-23 as a new section in
  `docs/v1.0-baseline.md` (next free number after C-22; §11).

## Acceptance

- New tests: config validation (good + bad values); task create stores
  original + summary verbatim; pack output contains the original verbatim,
  the summary, and the language directive; manifest language block +
  summary_missing flag; pack-disabled fallback unchanged (existing snapshot
  test still passes); resume pack / curator / project-page templates
  English (fixture-level).
- Sabotage control: a check that would pass with the summary silently
  replacing the original is invalid — a test must prove the original
  survives verbatim even when a summary exists.
- Full suite green against the 0.2.10 baseline totals (get them by running
  the suite on clean main first; the 6 known environmental failures remain
  accepted).
- Demo: one real task created from a Chinese requirement, showing the pack
  with the Chinese original verbatim + English summary + English directive.

## Boundaries

- Do not change MCP grants, sedimentation, or condenser behavior beyond the
  language hooks above. Do not edit this contract. Commits signed (`-s`).
  No merge to main until the manager verifies; version bump to 0.2.11 and
  release happen at the manager's landing step.
