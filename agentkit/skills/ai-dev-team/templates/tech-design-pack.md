# Technical Design Pack

- **Document ID:** `<design-id>`
- **Status:** `draft | confirmed` (only `confirmed` baselines may guide task decomposition, dispatch, or acceptance)
- **Version:** `0.1`
- **Owner:** `chief-architect`
- **Input Requirements:** `<docs/team/requirements/<spec>.md @ version>`
- **Last Updated:** `YYYY-MM-DD`

> **Single-file note:** Small and medium projects keep all design sections in this single file. Large projects may split detailed subsystem, schema, or API files into `docs/team/architecture/` and link their confirmed paths here. Developers must never alter this confirmed baseline; escalate incompatibilities to `chief-architect`.

## Technology Selection

- **Chosen Stack:** `<Language, runtime, frameworks, storage, key dependencies with versions>`
- **Alternatives Considered:** `<Rejected option and concise reason>`
- **Selection Rationale & Constraints:** `<Why this stack fits existing repo constraints, license rules, and performance/maintenance needs>`

## Overall Architecture

- **System Boundaries & Components:** `<Top-level components, responsibilities, and external interfaces>`
- **Data & Control Flow:** `<End-to-end request/execution flow between components>`
- **Core Invariants:** `<System-wide guarantees that all modules must preserve>`

## Module Designs

Define each module's boundary so tasks can target disjoint paths:

| Module | Path / Package | Responsibility | Public Interface | Dependencies |
|---|---|---|---|---|
| `<module-a>` | `<src/...>` | `<Single clear purpose>` | `<Functions / classes / events>` | `<Allowed internal/external deps>` |

## Database Design

Describe persistent state, schema, indexes, and migrations (or explicitly state `N/A — stateless / no persistent database` if inapplicable):

- **Entities & Schemas:** `<Tables/collections, primary/foreign keys, constraints>`
- **Indexes & Query Patterns:** `<Critical indexes tied to access paths>`
- **Migration & Compatibility Rules:** `<Backward/forward migration plan and rollback boundaries>`

## API Contracts

Specify exact HTTP, CLI, RPC, or internal service contracts (inputs, outputs, status/error codes, versioning):

- **Endpoint / Command / Function:** `<Signature or method + path>`
- **Request / Input Schema:** `<Required fields, types, validation bounds>`
- **Response / Output Schema:** `<Success shape and invariants>`
- **Error Contract:** `<Stable error codes and failure conditions>`

## Directory Layout

Map where source, tests, configs, and team artifacts live so parallel tasks do not collide:

```text
<repo-root>/
├── <src/...>       # <Owned component/module>
├── <tests/...>     # <Corresponding unit/integration tests>
└── docs/team/      # <Versioned team knowledge base>
```

## Development Conventions

- **Code Style & Naming:** `<Formatter/linter rules, naming conventions, docstring expectations>`
- **Error Handling & Logging:** `<Error propagation rules, redaction requirements, forbidden silent catches>`
- **Git & Worktree Discipline:** `<One worktree per task; workers never commit/push; supervisor merges after review>`

## Security Design

- **Trust Boundaries & Auth:** `<Authentication, authorization, permission checks>`
- **Input Validation & Sandboxing:** `<Untrusted input handling, path/command bounds>`
- **Secrets & High-Risk Operations:** `<Secrets injected via env var names only; never logged/committed; explicit user approval required for deployment, deletion, payments, or credential changes>`

## Test Strategy

- **Unit Tests:** `<Scope, mocking boundaries, deterministic fixtures>`
- **Integration & API Tests:** `<Cross-module/contract tests and test data setup>`
- **E2E & Regression Suite:** `<End-to-end verification commands and baseline regression gates>`
- **Environment & Determinism:** `<Offline/stub rules, seed/timeout settings, non-flaky test requirements>`

## Per-Feature Acceptance Criteria

Freeze verifiable acceptance criteria per requirement before Phase 4 task decomposition:

| Criterion ID | Requirement / Feature | Verifiable Criterion | Verification Command / Method | Expected Evidence |
|---|---|---|---|---|
| `AC-1` | `<FR-1 / Feature name>` | `<Exact observable pass condition>` | `<Exact reproducible test/check command>` | `<Exit code, stdout/JSON assertion, artifact state>` |
