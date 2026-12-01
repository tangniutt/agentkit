---
status: confirmed
version: 1
---

# Tech Design: H1 — task create --skill / --doc mounting

Approved by chief-architect (supervisor wearing the role) against
docs/team/requirements/h1-skill-doc-mount.md v1 and
docs/ai-dev-team-design.md section 5.

## Design

Mounting happens once, at create time, inside `tasks.create()` — the same
place `--attach` images are resolved. No worker, verify, or state-machine
changes.

1. **CLI (agentkit/cli.py)**: beside the existing `--attach` argument on the
   task-create parser, add `--skill` and `--doc`, both
   `action="append", default=[]`.
2. **Resolution (agentkit/tasks.py, create())**: after the goal is validated
   and before the task record is built:
   - For each `--skill NAME`: read `Path(__file__).parent / "skills" / NAME /
     "SKILL.md"`. Missing file -> AKError(code="AK-USAGE") naming the skill.
     Version = sha256 of the file bytes, first 12 hex chars.
   - For each `--doc PATH`: resolve against ctx.root; must exist and decode
     as UTF-8, else AKError(code="AK-USAGE") naming the path.
   - Build the mounted section and prepend it to the goal text that is stored
     on the task (the worker's system prompt already embeds the stored goal,
     and continuation segments re-send it, so the mounted text stays in front
     of the worker for the task's whole life):

     ```
     MUST-READ (mounted by the supervisor; binding for this task):
     ----- skill: <name> (version <sha12>) -----
     <SKILL.md text>
     ----- doc: <path> -----
     <doc text>

     GOAL:
     <original goal>
     ```

   - Task record gains `skills: [{"name": ..., "version": ...}]` and
     `docs: [<path>, ...]` (only when non-empty, mirroring how optional
     fields like attachments are recorded).
3. **Manual (agentkit/manual.py + docs/agent-manual.md)**: add the two flags
   to the task-create SPEC entry in the same style as `--attach`; regenerate
   with `agentkit manual --format md > docs/agent-manual.md`.

## Test strategy

New file tests/test_skill_doc_mount.py, unit level (no dispatch, no sandbox):
- create with a bundled skill + a repo doc -> stored goal contains both texts
  under the MUST-READ header; task record lists name+version and doc path.
- unknown skill -> AK-USAGE, no task directory created.
- missing doc -> AK-USAGE, no task directory created.
- create without flags -> no `skills`/`docs` keys, goal unchanged.
Follow the existing create-test fixtures (fake model config, temp git repo)
used by tests/test_m2_tasks.py / test_task_acceptance_unit.py.

Regression gates: tests/test_manual.py, tests/test_m2_tasks.py, and the full
suite compared against the known pristine-main baseline (701 passed / 6
pre-existing environmental failures / 88 skipped on this machine).

## Risks

- Goal-size growth: mounted texts inflate every worker segment's prompt.
  Accepted for H1 (skills are small); no truncation in this hook.
- The create() function is long; keep the mount block a small helper
  (`_mount_reading(ctx, a) -> (mounted_text, skills_meta, docs_meta)`) to keep
  the diff reviewable.
