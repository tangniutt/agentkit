---
name: ai-dev-team
description: "Orchestrates an AI software development team on top of agentkit tasks across nine gated phases (requirements, architecture, team formation, task decomposition, parallel worktree development, code review and integration, testing, independent acceptance, and delivery). Use when managing multi-file or multi-module software projects, sizing teams (S/M/L), maintaining docs/team/ knowledge-base artifacts, or coordinating specialist skills and model tiers under supervisor control."
seat: manager
---

# AI Development Team

## Purpose

Run a software project like a disciplined small engineering company on top of `agentkit` tasks (`task create`, `task wait`, `task report`, `task diff`, `task accept`, `task reject`, worktree isolation, and budgets). The user talks only to the supervisor AI; specialist roles communicate through the supervisor and confirmed artifacts in `docs/team/`. Express workflow state through phase gates and knowledge-base records rather than custom UIs or engine state changes.

## Team Sizing (S / M / L)

Select the team tier in Phase 3 using the smallest structure that fits the work:

| Tier | Typical Scope | Active Roles |
|---|---|---|
| **S (Small)** | Single-file edit or small well-bounded fix | Supervisor + Worker + Reviewer (Reviewer also handles final acceptance; standard direct-dispatch flow) |
| **M (Medium)** | Multi-file feature or single cohesive module | Supervisor + `chief-architect` + Worker(s) + `qa-engineer` + independent `code-reviewer` + independent `acceptance` |
| **L (Large)** | Cross-module feature or new system | Full roster: Supervisor + `chief-architect` + `domain-architect` (as needed) + `tech-lead-integration` + parallel Workers + `qa-engineer` + independent `code-reviewer` + independent `acceptance` |

**Restraint and escalation rule:** Start at the smallest tier justified by the task. Never spin up a full L-tier team by default. Escalate only when scope, cross-module coupling, or risk demands it, and record the reason for scaling up in `docs/team/decisions/`.

## Standard Nine-Phase Workflow

Advance strictly by gate. Do not start the next phase until the current gate passes.

### 1. Requirements Analysis
- **Entry:** User request or approved change request.
- **Deliverables:** Requirements spec in `docs/team/requirements/` using `templates/requirements-spec.md`.
- **Gate:** All open questions resolved with the user; scope and requirements marked `status: confirmed` with a version number.

### 2. Architecture Design
- **Entry:** Confirmed requirements spec (`status: confirmed`).
- **Deliverables:** Tech design pack in `docs/team/architecture/` using `templates/tech-design-pack.md` (keep as one file on small/medium projects) and decision records in `docs/team/decisions/`. On S-tier fixes, freeze scope and acceptance commands directly.
- **Gate:** `chief-architect` approves the technical baseline (`status: confirmed`), including test strategy and per-feature acceptance criteria; user approves any tradeoff affecting scope, cost, or risk.

### 3. Team Formation
- **Entry:** Confirmed requirements and architecture baseline (or confirmed S-tier fix scope).
- **Deliverables:** Selected tier (`S` / `M` / `L`), active role roster, verified model/backend assignments, and scaling rationale recorded in `docs/team/decisions/`.
- **Gate:** Model availability and quotas verified for every assigned role (record shortfalls honestly rather than assuming unavailable capacity); `code-reviewer` and `acceptance` use backends distinct from workers.

### 4. Task Decomposition
- **Entry:** Confirmed architecture baseline and formed team roster.
- **Deliverables:** Development task contracts in `docs/team/tasks/` using `templates/dev-task.md`, organized into dependency waves with disjoint write boundaries and frozen `--check` commands.
- **Gate:** Every confirmed requirement and acceptance criterion maps to tasks; parallel tasks touch disjoint paths in separate worktrees; all cited input docs are `status: confirmed`.

### 5. Parallel Development
- **Entry:** Approved `dev-task` contracts with confirmed inputs and frozen check commands.
- **Deliverables:** Code and tests implemented inside isolated per-task worktrees (`agentkit task create`), passing frozen worker checks.
- **Gate:** Tasks finish within retry and budget caps, pass frozen checks with clean diffs (no `AK-VERIFY-SUSPICIOUS`), and remain unmerged until reviewed.

### 6. Code Review and Integration
- **Entry:** Completed development task worktrees passing worker checks.
- **Deliverables:** Review notes in `docs/team/reviews/` covering standards, architecture adherence, logic, security, performance, and test coverage; integration sequencing and conflict resolution (`tech-lead-integration` on L-tier); accepted tasks (`agentkit task accept`) merged sequentially into the integration branch.
- **Gate:** Independent `code-reviewer` raises zero blocking defects; any architecture discrepancy is resolved by `chief-architect`; merged branch passes build and integration checks.

### 7. Testing
- **Entry:** Integrated branch after code review merges.
- **Deliverables:** Test run evidence and defect reports in `docs/team/testing/` using `templates/defect-report.md` across functional, unit, API, integration, E2E, and regression suites per the test strategy.
- **Gate:** Zero open critical/high defects; resolved defects re-reviewed and re-tested; regression suite green.

### 8. Final Acceptance
- **Entry:** Testing gate passed with confirmed requirements and per-feature acceptance criteria available.
- **Deliverables:** Acceptance report in `docs/team/acceptance/` using `templates/acceptance-report.md` with per-criterion command/test evidence and overall verdict (`pass` / `partial` / `fail` / `fix-and-retest`).
- **Gate:** Independent `acceptance` role verifies every criterion from fresh execution output (never worker self-claims) and issues overall verdict `pass`. Any other verdict returns the work to the fix loop.

### 9. Delivery
- **Entry:** Final acceptance overall verdict is `pass`.
- **Deliverables:** Clean repository (finished worktrees removed via `agentkit task clean`), updated `docs/team/` artifacts, and a concise user summary of verified outcomes, changed files, and pending approvals.
- **Gate:** User acknowledges delivery; any high-risk release or operational step waits for explicit user authorization.

## Role Roster

Roles are defined as separate skills; `ai-dev-team` orchestrates them and loads only the roles required by the active tier and phase:

- `chief-architect`: Owns feasibility analysis, tech selection, overall architecture, module/API/data contracts, test strategy, per-feature acceptance criteria, and baseline approval; engage from Phase 2 on M/L projects and on any baseline escalation. Also the **coordinator**: publishes and maintains the team's standing Safety & Integration Spec (`templates/safety-spec.md`), keeps it current when contracts or verified lessons change, and ensures dispatches mount it via `--doc`.
- `domain-architect`: Owns specialist subsystem design (frontend, backend, database, security, DevOps, AI, mobile) submitted to the chief architect without authority to modify the baseline; engage on L projects or specialized high-risk subsystems.
- `tech-lead-integration`: Owns interface consistency checks, integration ordering, merge conflict resolution, and reporting architecture drift to the chief architect; engage on L projects during Phases 5–6.
- `qa-engineer`: Owns executing the test strategy (functional, unit, API, integration, E2E, regression) and filing reproducible defect reports; engage on M/L projects in Phase 7 and defect fix-retest loops.
- `code-reviewer`: Owns independent diff review for conventions, architecture fit, logic, security, performance, and test coverage before merging; engage in Phase 6 on all tiers (also handles acceptance on S projects).
- `acceptance`: Owns independent final verification against confirmed requirements and per-feature acceptance criteria (`pass` / `partial` / `fail` / `fix-and-retest`) from fresh evidence; engage in Phase 8 on M/L projects. Also the **system-level safety lead**: owns system-level/integration checks, runs (or demands) the full suite after multi-task chains, answers Tested/Detected/Fixed-by-named-owner at every acceptance, and may block acceptance on system-level grounds even when declared checks pass.
- `team-orchestration`: Owns single high-difficulty task deliberation ("supervisor–advisors–worker–reviewer" council) and advisor panel selection; engage when `chief-architect` convenes major design reviews or a hard task requires council alignment.
- `cost-efficient-ai-development`: Owns task risk scoring, capability-based model routing, token/USD budgets, failure classification, and evidence-based model escalation; engage across Phases 3–7 for every worker dispatch.

**Safety seats do not overlap:** the coordinator (`chief-architect`) publishes and maintains the Safety & Integration Spec; the system-level safety lead (`acceptance`) verifies against it and may block on system-level grounds. Neither seat does the other's job or the worker's job. The published spec is mounted into dispatches with `--doc`.

## Project Knowledge Base (`docs/team/`)

Store project artifacts under `docs/team/` in the target repository (version-controlled alongside code):

```text
docs/team/
├── requirements/   # Requirements specifications (draft / confirmed)
├── architecture/   # Tech selection, architecture, module/DB/API contracts, layout, conventions, security, test strategy, acceptance criteria
├── tasks/          # Development task contracts
├── reviews/        # Code review reports
├── testing/        # Test execution summaries and defect reports
├── acceptance/     # Final acceptance reports
├── decisions/      # Technical and team-sizing decision records (ADR style)
└── changes/        # Requirements and architecture baseline change logs
```

**Knowledge-base rules:**
- Stamp every document with `status: draft | confirmed` and a version number.
- Only `status: confirmed` documents may be used as dispatch or acceptance inputs.
- Load context selectively: provide each agent only the documents relevant to its task, never the entire `docs/team/` tree.

## Task Decomposition Rules

- Author every development task with `templates/dev-task.md` before dispatch.
- Run independent tasks (no sequential dependencies and disjoint file scopes) in parallel, each in its own `agentkit` worktree via `agentkit task create`.
- Never place two workers in the same worktree.
- Freeze acceptance check commands, allowed paths (`--allow`), budgets, and retry caps when creating the task; reference only `status: confirmed` inputs.

## Model Allocation

| Role | Blueprint Level | AgentKit Allocation |
|---|---|---|
| Supervisor (`ai-dev-team`) | Mid-high | Host session model (the supervising AI itself) |
| Chief Architect | Top reasoning | Strongest available model chosen via `team-orchestration` panel rules (verify quota/channel availability during team formation) |
| Domain Architect | High | High-tier backend |
| Worker (normal / complex) | Mid-high / High | Routed per task difficulty and risk using `cost-efficient-ai-development` |
| Tech Lead | High | High-tier backend |
| QA Engineer | Mid-high | Mid-high tier backend |
| Code Reviewer | High | High-tier backend, **distinct from the worker** |
| Final Acceptance | High | High-tier backend, **distinct from both worker and code reviewer** (on M/L) |

Use `cost-efficient-ai-development` for routing, budget limits, failure classification (infrastructure or configuration errors do not trigger model upgrades; only capability failures escalate), and strict retry caps recorded in each task contract.

## Red Lines (No Overstepping)

- **No unapproved scope expansion:** Record requested changes in `docs/team/changes/` and obtain explicit user approval before modifying confirmed requirements.
- **No developer baseline changes:** Developers never alter the approved architecture baseline; escalate design gaps or conflicts to `chief-architect` through the supervisor.
- **Independent review and acceptance:** Reviewers never review their own work; the final acceptance agent is always independent of development (and of code review on M/L tiers).
- **Explicit user approval for high-risk actions:** Deployment, data deletion, payment flows, and credential/permission changes require explicit user approval before execution; never place secrets in code, docs, or logs.
- **Never wave through failed acceptance:** Any overall verdict other than `pass` (`partial`, `fail`, or `fix-and-retest`) returns the work to the fix loop; never weaken checks to force a pass.

## Templates

- `templates/requirements-spec.md` — Phase 1 requirements specification.
- `templates/tech-design-pack.md` — Phase 2 technical design pack (single-file default for small/medium projects).
- `templates/safety-spec.md` — standing Safety & Integration Spec the coordinator publishes per project and mounts into dispatches.
- `templates/dev-task.md` — Phase 4 development task contract.
- `templates/defect-report.md` — Phase 7 defect report for failing or regressed behavior.
- `templates/acceptance-report.md` — Phase 8 final acceptance report and verdict.
