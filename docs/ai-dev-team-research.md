# Research: Four GitHub Skill Repositories for agentkit Borrowing

Date: 2026-12-02. Sources: `gh repo view` / `gh api repos/.../contents` / raw file fetches on 2026-12-02 (default branch `main` for all four). File paths below are paths actually read in each repo.

---

## 0. The Agent Skills open spec (agentskills/agentskills)

Source read: `docs/specification.mdx` in https://github.com/agentskills/agentskills (also published at agentskills.io).

**Directory convention** — a skill is a directory whose only required file is `SKILL.md`:

```
skill-name/
├── SKILL.md          # Required: YAML frontmatter + Markdown instructions
├── scripts/          # Optional: executable code (self-contained, documented deps)
├── references/       # Optional: docs read on demand (REFERENCE.md, domain files…)
├── assets/           # Optional: templates, images, data files, schemas
└── ...               # Any additional files/directories
```

**`SKILL.md` frontmatter fields** (from the spec table):

| Field | Required | Constraints |
|---|---|---|
| `name` | Yes | 1–64 chars; lowercase letters/numbers/hyphens only; no leading/trailing hyphen; no consecutive hyphens; **must match the parent directory name** |
| `description` | Yes | 1–1024 chars, non-empty; must say what the skill does AND when to use it (keywords help agents trigger it) |
| `license` | No | License name or reference to a bundled license file |
| `compatibility` | No | Max 500 chars; environment requirements (product, packages, network) — most skills don't need it |
| `metadata` | No | Arbitrary string→string map (e.g. `author`, `version`) |
| `allowed-tools` | No | Space-separated pre-approved tools string; experimental, support varies |

Body: unrestricted Markdown; recommended sections are step-by-step instructions, input/output examples, edge cases. The spec's key loading model is **progressive disclosure**: only `name`+`description` (~100 tokens) are loaded at startup for every skill; the full `SKILL.md` loads on activation; `references/`/`scripts/`/`assets/` load on demand. Long skills should split detail into referenced files.

---

## 1. obra/superpowers

- **URL:** https://github.com/obra/superpowers
- **License:** **MIT License** — `LICENSE` file at repo root, "Copyright (c) 2025 Jesse Vincent" (verified by reading the file head).
- **What it is:** An agentic skills framework and software-development methodology (repo description: "An agentic skills framework & software development methodology that works"). It ships a curated set of process skills — brainstorming → plan → TDD implementation → code review → verification → branch finishing — plus plugin packaging for many agent hosts (`.claude-plugin`, `.codex-plugin`, `.cursor-plugin`, `.opencode`, etc. at repo root). It is methodology-first: the skills are opinionated workflows an agent must follow, not code libraries.

**Skill layout:** Skills live in top-level `skills/<name>/`. A skill directory contains `SKILL.md` plus optional sibling helper files (loose Markdown prompt files and a `scripts/` folder — note: not restricted to the spec's `scripts/references/assets` trio).

- Concrete example: `skills/brainstorming/` contains `SKILL.md`, `builder-check-prompt.md`, `visual-companion.md`, and `scripts/`. Simpler skills are a single file, e.g. `skills/writing-plans/` contains only `SKILL.md`.
- Frontmatter used: just the spec-required pair, unquoted plain style:
  ```yaml
  ---
  name: brainstorming
  description: "You MUST use this before any creative work - creating features, building components, adding functionality, modifying behavior, or planning anything new, in software or out of it..."
  ---
  ```

**Skills relevant to a software-development TEAM workflow** (all under `skills/`; descriptions quoted/paraphrased from each `SKILL.md` frontmatter):

| Skill | Purpose |
|---|---|
| `brainstorming` | Requirements discovery before any creative work — questions to pin down what the human actually wants, approaches laid out for approval, design doc written and approved before implementation. |
| `writing-plans` | Turn a spec/requirements into a multi-step implementation plan before touching code (task decomposition). |
| `executing-plans` | Execute an implementation plan inline, as the implementer, in the current session. |
| `subagent-driven-development` | Execute an implementation plan by dispatching independent tasks to subagents in the current session. |
| `dispatching-parallel-agents` | Fan out 2+ independent tasks with no shared state/sequential dependencies to parallel agents. |
| `using-git-worktrees` | Guarantee an isolated workspace (native tools or git worktree fallback) before feature work / plan execution — code isolation. |
| `test-driven-development` | TDD discipline: write the failing test before any feature/bugfix implementation code. |
| `systematic-debugging` | Root-cause debugging process to follow before proposing fixes for any bug/test failure. |
| `requesting-code-review` | When and how to request a code review after tasks/features, before merging, to verify work meets requirements. |
| `receiving-code-review` | How to handle review feedback with technical rigor — verify suggestions instead of blindly implementing them. |
| `verification-before-completion` | Acceptance/verification gate: run verification commands and confirm output before claiming work is complete/fixed/passing — "evidence before assertions". |
| `finishing-a-development-branch` | Integration decision flow once implementation is complete and tests pass (merge/PR/cleanup choices). |
| `writing-skills` | Meta-skill: how to author new skills in this format. |

**Borrowing verdict:** MIT — text/code **may be copied and adapted**, provided the MIT copyright notice and permission notice are included (standard practice: keep the notice in the copied file header or a `NOTICE`/`THIRD-PARTY` file in agentkit). This is the single best source for the team's process layer: it already encodes exactly the plan → decompose → parallel dispatch → review → verify → integrate pipeline the AI Dev Team spec asks for. Adapt wording to agentkit's role names rather than copying wholesale where the methodology references Superpowers-specific tooling.

---

## 2. crewAIInc/skills

- **URL:** https://github.com/crewAIInc/skills
- **License:** **MIT License** — `LICENSE` at repo root, "Copyright (c) 2026 crewAI, Inc." (verified by reading the file head).
- **What it is:** The official skill collection from CrewAI Inc. teaching coding agents best practices for building **with the CrewAI framework itself** (README: "A collection of skills for AI coding agents that teach best practices for building with CrewAI… Skills follow the Agent Skills format"). It is framework-specific documentation-as-skills, not a general dev-team methodology.

**Skill layout:** Skills live in top-level `skills/<name>/`, each with `SKILL.md` and optionally a `references/` folder for exact API material.

- Concrete example: `skills/design-agent/` contains `SKILL.md` + `references/`. Frontmatter is the required `name` + a long, trigger-rich `description`:
  ```yaml
  ---
  name: design-agent
  description: "CrewAI agent design and configuration. Use when creating, configuring, or debugging crewAI agents — choosing role/goal/backstory, selecting LLMs, assigning tools, tuning max_iter/max_rpm/max_execution_time, ..."
  ---
  ```
- The skills cross-reference each other by name and are version-pinned to a CrewAI release ("Verified against crewai 1.15.23"), i.e. they are maintained like product docs.

**Skills relevant to a software-development TEAM workflow** — relevance is mostly *conceptual* (they teach agent/task design for CrewAI, not SDLC process):

| Skill | Purpose |
|---|---|
| `design-agent` | How to design an agent: role/goal/backstory, model selection, tools, delegation/planning switches; includes a strong "how many agents do you actually need — default to ONE" sizing heuristic and team-composition anti-patterns. |
| `design-task` | Task design: descriptions, `expected_output`, task dependencies via context, output schemas (pydantic/json/file), guardrails, human-in-the-loop — the closest analogue to agentkit's task-contract design. |
| `build-flow` | Orchestrating multi-step workflows (CrewAI Flows): structured state, routing, checkpointing, human feedback points. |
| `test-crewai-project` | Deterministic offline testing of agent teams with pytest and a stub LLM — asserting on prompts/routing/guardrails without API keys. Useful pattern for testing agentkit's own team workflows. |
| `getting-started` | Choosing the right abstraction level and scaffolding; architecture-decision guidance. |

The remaining skills (`ask-docs`, `call-deployed-crew`, `check-crewai-api`, `connect-tools-and-mcp`, `deploy-to-amp`) are CrewAI-platform operations and not transferable.

**Borrowing verdict:** MIT — copying/adaptation is legally fine with the copyright + permission notice retained. Practically, though, **borrow ideas, not text**: almost everything is CrewAI-API-specific. The transferable assets are (a) the `design-agent` sizing heuristic ("add an agent only for different tools/permissions, personas, models, or guardrails"), (b) `design-task`'s insistence on explicit `expected_output`/guardrails per task, and (c) `test-crewai-project`'s stub-LLM offline testing pattern for agent workflows.

---

## 3. wshobson/agents

- **URL:** https://github.com/wshobson/agents
- **License:** **MIT License** — `LICENSE` at repo root, "Copyright (c) 2024 Seth Hobson" (verified by reading the file head).
- **What it is:** A large marketplace-style monorepo (91 plugins at time of research) of plugins, sub-agents, skills, and slash-commands for Claude Code, Codex CLI, Cursor, OpenCode, Antigravity CLI, Copilot, and Pi. Content is written once in Markdown and adapted to each host by generators, with validation and evals (`evals/`, `scorecards/`, `tools/` at repo root). Where superpowers is one curated methodology, this is a broad catalog: each plugin bundles `agents/` (role definitions), `commands/`, and in many plugins `skills/`.

**Skill layout:** Skills live inside plugins: `plugins/<plugin>/skills/<skill-name>/SKILL.md`, with optional `references/` subfolders. Plugins without deep skills carry only `agents/*.md` + `commands/`.

- Concrete example: `plugins/developer-essentials/skills/code-review-excellence/` contains `SKILL.md` + `references/review-patterns.md` + `references/review-techniques.md`. Frontmatter is `name` + `description`; some skills in this repo additionally carry a top-level `version:` field (a repo-local extension — e.g. `plugins/agent-teams/skills/team-composition-patterns/SKILL.md` has `version: 1.0.2`; the open spec would put that under `metadata:` instead):
  ```yaml
  ---
  name: code-review-excellence
  description: Master effective code review practices to provide constructive feedback, catch bugs early, and foster knowledge sharing while maintaining team morale. Use when reviewing pull requests, establishing review standards, or mentoring developers.
  ---
  ```

**Skills/agents relevant to a software-development TEAM workflow:**

Skills (path `plugins/<plugin>/skills/<name>/`):

| Skill | Purpose |
|---|---|
| `agent-teams/team-composition-patterns` | Team sizing heuristics and preset compositions (review team vs feature team vs debug team), picking the right agent type per role — directly maps to the spec's dynamic team-formation step. |
| `agent-teams/task-coordination-strategies` | Coordinating work across multiple agents (task assignment/dependency handling). |
| `agent-teams/parallel-feature-development` | Running feature work in parallel across agents. |
| `agent-teams/multi-reviewer-patterns` | Coordinating several reviewers (e.g. code + architecture + security) on the same change. |
| `agent-teams/team-communication-protocols` | Communication conventions between team agents. |
| `agent-teams/parallel-debugging` | Splitting a debugging effort across parallel agents. |
| `conductor/track-management` | Managing "tracks" — logical work units (feature/bug/refactor) with `spec.md` + `plan.md` lifecycle; a document-driven task-management pattern close to the spec's project knowledge base. |
| `conductor/context-driven-development` | Development driven by persistent project context documents. |
| `conductor/workflow-patterns` | Reusable workflow patterns for track-based development. |
| `before-you-build/before-you-build` | Pre-build validation gate — check assumptions/requirements before implementation starts. |
| `developer-essentials/code-review-excellence` | Code-review practice: constructive feedback, review checklists, standards (see layout example above). |
| `developer-essentials/e2e-testing-patterns` | End-to-end testing patterns for QA work. |
| `developer-essentials/git-advanced-workflows` | Branching/merging workflows for integration discipline. |

Role **agent definitions** (not skills, but directly reusable as role templates; path `plugins/<plugin>/agents/<role>.md`): `c4-architecture/agents/c4-context.md`, `c4-component.md`, `c4-container.md`, `c4-code.md` (a four-level C4 architecture-design role set — maps to Chief/Domain Architect duties); `comprehensive-review/agents/code-reviewer.md`, `architect-review.md`, `security-auditor.md`; `full-stack-orchestration/agents/test-automator.md`, `performance-engineer.md`, `deployment-engineer.md`; `agent-orchestration/agents/context-manager.md`; `developer-essentials/agents/monorepo-architect.md`.

**Borrowing verdict:** MIT — copying/adaptation is legally fine with the copyright + permission notice retained (per-file or via a `NOTICE` file). Best used as a **catalog to mine selectively**: team-composition, track-management, multi-reviewer, and code-review material fit the AI Dev Team design, and the C4 agent set is a ready-made template for the architect roles. Caveats: quality/depth varies across 91 plugins; the repo's extra top-level `version:` frontmatter field is non-standard (normalize to `metadata.version` if agentkit validates strictly against the open spec); content is written for Claude-Code-style hosts, so tool references need adapting.

---

## 4. agentskills/agentskills

- **URL:** https://github.com/agentskills/agentskills
- **License:** **Apache License 2.0** — `LICENSE` at repo root is the full Apache-2.0 text (verified by reading the file head). Note: individual subdirectories can carry their own terms — `docs/` contains its own `LICENSE` file; check per-directory before copying docs text verbatim.
- **What it is:** The home of the **Agent Skills open specification** itself: "Specification and documentation for Agent Skills" — the format definition (see §0), client-implementation guidance (`docs/client-implementation/`), a clients list, and `skills-ref/`, a reference library/validator implementation for the format. It contains **no ready-made SDLC skills** to borrow; it is the standard the other three repos (and agentkit) should conform to.

**Borrowing verdict:** Apache-2.0 permits copying/modification with conditions stricter than MIT: retain copyright and license notices, state significant changes, and include the `NOTICE` file if one is present in what you copy. For agentkit the right use is **conformance, not copying**: adopt the spec's directory layout and frontmatter rules (§0) so bundled skills are portable across hosts, and optionally reuse ideas from `skills-ref` (validation logic) under Apache-2.0 terms if code is taken. Spec *ideas* (field names, layout) are unprotectable facts of the standard; verbatim spec text should be paraphrased or attributed per Apache-2.0.

---

## Summary table

| Repo | License | Copy text/code? | Best use for agentkit |
|---|---|---|---|
| obra/superpowers | MIT (© 2025 Jesse Vincent) | Yes, with MIT notice retained | Primary source: process skills for the whole team pipeline (brainstorm → plan → TDD → review → verify → finish) |
| crewAIInc/skills | MIT (© 2026 crewAI, Inc.) | Yes, with MIT notice retained | Ideas only in practice: agent/task design heuristics, stub-LLM testing pattern; text is CrewAI-specific |
| wshobson/agents | MIT (© 2024 Seth Hobson) | Yes, with MIT notice retained | Selective mining: team composition, track management, multi-reviewer, code-review skills; C4/reviewer/test-automator agent role templates |
| agentskills/agentskills | Apache-2.0 | Yes, with Apache-2.0 conditions (notices + change statements) | The format standard to conform to; no SDLC skills inside |

**Top borrowing candidates for the AI Development Team feature** (all MIT, copy-with-attribution into a `NOTICE` file):

1. superpowers `brainstorming` + `writing-plans` — requirements clarification and task decomposition (Manager/Chief Architect stages).
2. superpowers `subagent-driven-development` + `dispatching-parallel-agents` + `using-git-worktrees` — parallel development with workspace isolation.
3. superpowers `verification-before-completion` — the Acceptance Agent's evidence-before-claims gate.
4. superpowers `requesting-code-review` / `receiving-code-review` + wshobson `code-review-excellence` — the Code Reviewer role's process and checklists.
5. wshobson `agent-teams/team-composition-patterns` — dynamic team sizing/formation rules.
6. wshobson `conductor/track-management` — document-driven work-unit (spec.md/plan.md) lifecycle for the project knowledge base.
7. superpowers `test-driven-development` — developer/QA shared testing discipline.
