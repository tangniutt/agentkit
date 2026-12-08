# Contract: Script sedimentation （脚本沉淀）

Owner requirement (2026-12-05 ~05:43): some operations are deterministic — they do not need a large model to think. Sediment those into scripts: once an operation is verified good, save it as a script inside the tool. Scripts do not make reasoning errors and cost zero model tokens to run. **A script may only be stored after it passes verification — verified correct, does not misbehave.**

This serves the owner's stated end goal for the tool: 越用越好用 (gets better the more it is used), rarely breaks, finishes tasks.

## What qualifies for sedimentation

An operation qualifies when ALL of these hold:
- **Deterministic**: same input → same output; no judgment needed at run time.
- **Proven**: it has already succeeded in real work — at least twice, or once plus a verification check that stands in for the second run.
- **Bounded**: inputs and outputs are explicit; failure is detectable (non-zero exit / check mismatch), never silent.

Anything needing judgment, taste, or fresh context stays a skill (instructions for a model), not a script. Skills tell a model how to work; scripts replace the model for that step.

## Pipeline

1. **Propose** — manager, curator, or a worker's retrospective flags a repeated operation as a sedimentation candidate (name, purpose, example inputs/outputs from real tasks).
2. **Write** — the script plus a verification fixture set: real input → expected output pairs, including at least one edge case and one failure case.
3. **Verify** — the check must pass on every fixture. A check that would also pass on a broken script is invalid (same discipline as acceptance checks that must fail at baseline: demonstrate the check catches a deliberately wrong variant, or it does not count).
4. **Store** — only after verification passes: the script enters the tool's script registry with metadata (name, purpose, inputs, outputs, verification evidence + date, source task ids). Unverified scripts never enter the registry.
5. **Run** — the manager can invoke a stored script directly (no worker dispatched, zero model tokens). A worker may also be granted a stored script as a tool for its task, the same way MCP grants work (see contract-mcp-grants.md).
6. **Re-verify on change** — any edit to a stored script invalidates its verification; it must pass the fixture check again before further use. A script that fails in production is suspended from the registry pending review, not silently retried.

## Boundaries

- Scripts never handle credentials or secrets (no keys in code, fixtures, or metadata).
- Scripts are code in the repo: signed commits, full test suite green, same review discipline as any other change.
- The registry records failures as well as successes; a script's track record is part of its metadata.
- Sedimentation is a promotion, not a shortcut around acceptance: the fixture check IS the acceptance check for the script.

## Acceptance shape
- End-to-end demo: one real repeated operation from our own history (candidate: the gateway health check + restart sequence, or the Blender render-with-Cycles fix) goes propose → write → verify → store → manager invokes it directly with no worker and no model call.
- A deliberately broken variant of the demo script fails its fixture check and is refused storage.
- Editing a stored script without re-verification blocks its next run with a clear error.
- Full suite stays green apart from the 6 known environmental failures; manual/SPEC sync per repo rules.
