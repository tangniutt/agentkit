# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Smoothness WP4: the resume pack - kill the re-orientation tax.

At every segment boundary (the worker returns: finished, paused, stopped, failed) the runner records a
compact state summary on the task: files changed so far, the current and next step (from the worker's
own plan when it made one), and open blockers (the last failing command or error). On resume, pack.py
puts this summary first in the resume context, so the new session starts editing instead of
re-surveying. Deterministic, from git + the transcript; no model.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Optional

from .core import AKError
from .tokens import estimate

_STEP_RE = re.compile(r"^\s*(?:\d+[.)]|[-*•]|\[[ xX]\])\s*(.+)$")
_FAIL_RE = re.compile(r"(error|failed|failure|traceback|assert|exit [1-9]|exit_code\"?: ?[1-9])", re.I)


def _changed(wt: Path, base: str) -> list:
    from .tasks import git_invocation  # P0-A: trusted form when `wt` is a task worktree

    try:
        argv, genv = git_invocation(wt, "status", "--porcelain", "--untracked-files=all")
        out = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=60, env=genv).stdout
        argv, genv = git_invocation(wt, "diff", "--name-only", base, "--")
        committed = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=60, env=genv).stdout
    except (OSError, subprocess.SubprocessError, AKError):
        return []
    files = [ln[3:].strip() for ln in out.splitlines() if ln[3:].strip()] + [ln.strip() for ln in committed.splitlines()]
    return [f for f in dict.fromkeys(files) if not f.startswith(".agentkit")][:30]


def _transcript_facts(transcript: Optional[Path]) -> tuple:
    plan, blockers, edits = [], [], 0
    if not transcript or not transcript.exists():
        return plan, blockers, edits
    pending = {}
    for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                pending[tc.get("id")] = (fn.get("name"), str(fn.get("arguments") or ""))
                if fn.get("name") == "plan":
                    try:
                        text = str((json.loads(fn.get("arguments") or "{}") or {}).get("plan") or "")
                    except (ValueError, TypeError, AttributeError):
                        text = ""
                    steps = [mm.group(1).strip() for ln in text.splitlines() if (mm := _STEP_RE.match(ln))]
                    if steps:
                        plan, edits = steps, 0   # progress is counted against the newest plan
        elif m.get("role") == "tool":
            name, args = pending.get(m.get("tool_call_id"), ("?", ""))
            content = str(m.get("content") or "")
            failed = _failed(name, content)
            if name in ("edit", "patch", "create") and not failed:
                edits += 1
            if name in ("run", "edit", "patch", "create") and failed:
                blockers.append(f"{name} {args[:80]} -> {' '.join(content.split())[:160]}")
            elif name == "run" and blockers and args[:80] in blockers[-1]:
                blockers.pop()  # the same command passed later
    return plan, blockers[-3:], edits


def _failed(name: str, content: str) -> bool:
    try:
        r = json.loads(content)
    except ValueError:
        return bool(_FAIL_RE.search(content[:600]))
    if not isinstance(r, dict):
        return False
    if r.get("ok") is False:
        return True
    data = r.get("data") if isinstance(r.get("data"), dict) else {}
    return name == "run" and bool(data.get("exit_code")) or bool(data.get("timed_out"))


def compute(t: dict, wt: Path, transcript: Optional[Path] = None, rounds: int = 0) -> dict:
    files = _changed(wt, t.get("base") or "HEAD")
    plan, blockers, edits = _transcript_facts(transcript)
    # one successful edit completes one planned step (in order); a step is never "done" with no changed file
    done = plan[:min(edits, len(plan))] if files else []
    todo = plan[len(done):]
    state = {"files_changed": files, "rounds": rounds}
    if plan:
        state["done_steps"] = done[:10]
        state["current_step"] = todo[0] if todo else "all planned steps touched; run the checks"
        if len(todo) > 1:
            state["next_step"] = todo[1]
    if blockers:
        state["blockers"] = blockers
    if t.get("reason"):
        state["stopped_because"] = str(t["reason"])[:160]
    return state


def render(state: Optional[dict], handover: Optional[dict] = None, *, max_tokens: int = 0) -> str:
    """Render the resume pack. ``state=None`` -> "" (unchanged); with no ``handover`` the output is
    byte-for-byte what it was before C-26 WP6 slice 3.

    ``handover`` (a seven-field completion report, e.g. the parent of a group subtask) is rendered
    in full -- status, changed files, commands_run, checks, dead ends, open questions, next step --
    which closes the WP4 gap on this path. ``max_tokens`` > 0 caps it (chars/4 estimate), and its
    truncation is the caller's to record (the dispatch seam does)."""
    if not state and not handover:
        return ""
    if not state:
        from .dispatch import render_handover

        return render_handover(handover, max_tokens=max_tokens or 900)[0]
    lines = ["RESUME PACK (state when the last session ended):"]
    if state.get("status"):
        lines.append(f"- last outcome: {state['status']}")
    files = state.get("files_changed") or []
    lines.append("- files changed so far: " + (", ".join(files) if files else "(none)"))
    for k, label in (("done_steps", "done"), ("current_step", "current step"), ("next_step", "next step")):
        v = state.get(k)
        if v:
            lines.append(f"- {label}: " + ("; ".join(v) if isinstance(v, list) else v))
    for b in state.get("blockers") or []:
        lines.append(f"- open blocker: {b}")
    if state.get("stopped_because"):
        lines.append(f"- stopped because: {state['stopped_because']}")
    lines.append("Start with the current step: edit first, re-read only the lines you change.")
    return "\n".join(lines)


def retry_snapshot(t: dict, wt: Path, d: Path, cap: int) -> Optional[dict]:
    """Batch 1 feature A: build, persist and return the compact retry snapshot for one attempt.

    Called at a segment boundary (worker end, auto-retry, manual resume) BEFORE ``resume_state``
    is recomputed, so it describes the attempt that just ended: its report.json (if this attempt
    already verified), its pack.json counts, its changed files and its verifier verdict. Returns
    ``None`` when the cap is 0 (feature off) or there is nothing factual to record, so callers can
    treat ``None`` as "no snapshot" and leave every existing behaviour byte-identical.

    Exactly one snapshot file per task: each attempt overwrites ``snapshot.json``, so what a retry
    is fed and what a manager reads are always the same attempt. Never a model call."""
    from . import snapshot as S

    if int(cap or 0) <= 0:
        return None
    report = None
    try:
        import json as _json

        report = _json.loads((Path(d) / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report = None
    manifest = None
    try:
        import json as _json

        manifest = _json.loads((Path(d) / "pack.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    snap = S.build(t, worktree=Path(wt), report=report, manifest=manifest, max_tokens=int(cap))
    if not snap.get("text"):
        return None
    if _handoff_v2_on(Path(d)):  # queue item 5c: same normaliser as report.json (off = absent)
        from . import handoff as HO

        snap["handoff_v2"] = HO.normalize(snap, task=t)
    S.write(Path(d), snap)
    return snap


def _handoff_v2_on(d: Path) -> bool:
    """``[tasks] handoff_v2`` for the repo owning task dir ``<root>/.agentkit/tasks/<id>``."""
    try:
        from .config import load_config
        from .handoff import enabled

        return enabled(load_config(Path(d).resolve().parents[2]))
    except Exception:  # noqa: BLE001 -- a snapshot must never break a retry; off on any doubt
        return False


def render_snapshot(snapshot: Optional[dict], *, max_tokens: int = 0) -> str:
    """The resume-zone text for a stored snapshot; capped (chars/4) when ``max_tokens`` > 0.

    A cap here is the LAST resort: ``snapshot.retry_snapshot`` already caps at
    ``[tasks] snapshot_tokens``, so a second cap only fires when the zone is tighter than the
    feature cap, and the truncation is the caller's (pack's) to record."""
    text = (snapshot or {}).get("text") or ""
    if not text:
        return ""
    if int(max_tokens or 0) <= 0:
        return text
    if estimate(text) <= int(max_tokens):
        return text
    cut = len(text)
    while cut > 0 and estimate(text[:cut]) > int(max_tokens):
        cut = int(cut * 0.9)
    return text[:cut].rsplit("\n", 1)[0] + "\n(retry snapshot truncated by the resume budget)"
