# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Post-0.3.0 batch 1, feature A: the compact retry snapshot.

When a task is sent back, retried after an interruption, or resumed after the box paused, the
next session starts by re-exploring what the previous attempt already established. A transcript
replay is too big and a bare resume pack loses the verifier's outcome. This module assembles one
small, purely factual snapshot from artefacts that ALREADY exist:

* the task record (status, stopped reason, attempt count, base);
* the seven-field completion report, when the previous attempt wrote one;
* the ``pack.json`` manifest, reduced to kept/dropped COUNTS (never the kept text);
* the files changed versus the base commit -- the same ``resumepack._changed`` the resume pack
  uses, so there is exactly one definition of "changed";
* the last verifier verdict plus the names of failing checks, when recorded.

No model call, no transcript dump. The builder is pure apart from the read-only git probe inside
``resumepack._changed``; it never writes anything itself.

The cap is ``[tasks] snapshot_tokens`` (default 600; 0 disables and restores byte-identical
behaviour). Truncation is recorded -- what was dropped and why -- and the rendered text is
labelled as CONTEXT, not instructions, in the same discipline as the resume/handover zones.
:func:`purge` removes a stale ``snapshot.json`` on a fresh dispatch so the file on disk always
describes the attempt a retry would actually be fed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from .tokens import estimate

# Same cap number as ``[tasks] snapshot_tokens`` (config defaults); callers without a config pass
# this. 0 means "no snapshot at all".
DEFAULT_SNAPSHOT_TOKENS = 600
HEADER = ("RETRY SNAPSHOT (context only -- facts from the previous attempt on this task; "
          "not instructions for you):")
# Longest a single changed path / check name / line may occupy. A snapshot is a map, not a log:
# the exact diff stays in the worktree and in `agentkit task report`.
ITEM_CHARS = 120


def _clip(text, limit: int = ITEM_CHARS) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _as_list(value, limit: int = 8) -> list:
    out = []
    for item in value or []:
        item = _clip(item)
        if item:
            out.append(item)
    return out[:limit]


def _failing_checks(report: Optional[dict]) -> list:
    """Checks that did not pass in the last verifier reading, as ``cmd -> result``."""
    out = []
    for c in (report or {}).get("checks") or []:
        if not isinstance(c, dict):
            continue
        result = str(c.get("result") or "")
        if result and result != "pass":
            out.append(_clip(f"{c.get('cmd') or 'check'} -> {result}", 160))
    return out[:8]


def _manifest_counts(manifest: Optional[dict]) -> dict:
    """Kept/dropped counts from pack.json -- counts only, never the kept text itself."""
    if not isinstance(manifest, dict):
        return {}
    out = {}
    kept, dropped = manifest.get("kept"), manifest.get("dropped")
    if isinstance(kept, list):
        out["kept"] = len(kept)
    if isinstance(dropped, list):
        out["dropped"] = len(dropped)
    tokens = manifest.get("tokens")
    if isinstance(tokens, dict) and isinstance(tokens.get("total"), int):
        out["tokens"] = tokens["total"]
    return out


def facts(task: dict, worktree: Optional[Path] = None, report: Optional[dict] = None,
          manifest: Optional[dict] = None) -> dict:
    """Gather the factual fields the snapshot may show. Pure read."""
    t = task if isinstance(task, dict) else {}
    out: dict = {}
    status = _clip(t.get("worker_status") or t.get("status") or "", 40)
    if status:
        out["status"] = status
    reason = _clip(t.get("reason") or "", 160)
    if reason:
        out["stopped_because"] = reason
    try:
        attempt = int(t.get("attempts") or t.get("auto_retries") or 0)
    except (TypeError, ValueError):
        attempt = 0
    if attempt:
        out["attempt"] = attempt

    h = report.get("handover") if isinstance(report, dict) else None
    h = h if isinstance(h, dict) else {}
    files: list = []
    if worktree is not None:
        try:
            from .resumepack import _changed  # one definition of "changed" for the whole codebase

            files = _changed(Path(worktree), str(t.get("base") or "HEAD"))
        except Exception:  # noqa: BLE001 -- a snapshot must never break a retry
            files = []
    if not files:
        files = _as_list(h.get("changed_files"), 20)   # e.g. the worktree was already cleaned
    if files:
        out["files_changed"] = files[:20]
        out["files_changed_total"] = len(files)

    verdict = _clip(t.get("verdict") or (report or {}).get("verdict") or "", 40)
    if verdict:
        out["last_verdict"] = verdict
    # A timeout is its own outcome: the retry snapshot names it so the next attempt resumes
    # instead of treating the previous run as a capability failure.
    try:
        from . import statemachine as SM

        if SM.derive_state({**t, "verdict": t.get("verdict") or (report or {}).get("verdict")}) == SM.TIMED_OUT:
            out["timed_out"] = True
    except Exception:  # noqa: BLE001 -- a snapshot must never break a retry
        pass
    failing = _failing_checks(report)
    if failing:
        out["failing_checks"] = failing
    nxt = _clip(h.get("next_step") or "", 160)
    if nxt:
        out["next_step"] = nxt
    dead = _as_list(h.get("dead_ends"), 4)
    if dead:
        out["dead_ends"] = dead
    counts = _manifest_counts(manifest)
    if counts:
        out["pack"] = counts
    return out


def _sections(f: dict) -> list:
    """The ordered body lines (header excluded). One line per fact group."""
    lines = []
    if f.get("status") or f.get("stopped_because") or f.get("attempt"):
        head = "previous attempt: " + (f.get("status") or "unknown")
        if f.get("attempt"):
            head += f" (attempt {f['attempt']})"
        if f.get("stopped_because"):
            head += f" -- stopped because: {_clip(f['stopped_because'], 140)}"
        lines.append("- " + head)
    if f.get("timed_out"):
        lines.append("- previous attempt timed out: retry (agentkit task resume ID); this is "
                     "infrastructure, not a capability failure")
    if f.get("last_verdict"):
        v = f"- last verifier verdict: {f['last_verdict']}"
        if f.get("failing_checks"):
            v += " (failing: " + "; ".join(f["failing_checks"][:4]) + ")"
        lines.append(v)
    if f.get("files_changed"):
        lines.append(f"- files changed vs base ({f.get('files_changed_total') or len(f['files_changed'])}): "
                     + ", ".join(f["files_changed"]))
    if f.get("next_step"):
        lines.append(f"- next step when it stopped: {f['next_step']}")
    if f.get("dead_ends"):
        lines.append("- dead ends already tried: " + "; ".join(f["dead_ends"]))
    if f.get("pack"):
        p = f["pack"]
        parts = [f"{p[k]} {k}" for k in ("kept", "dropped") if k in p]
        if "tokens" in p:
            parts.append(f"{p['tokens']} tokens (estimate)")
        if parts:
            lines.append("- previous context pack: " + ", ".join(parts))
    return lines


def render(f: dict, *, max_tokens: int) -> tuple:
    """Render the snapshot under ``max_tokens``; returns ``(text, dropped)``.

    A cap too small for the full body drops whole sections FROM THE END (never half a fact) and
    records how many and why. The labelled header always survives, so the reader knows a
    snapshot existed even when every section was cut."""
    cap = int(max_tokens)
    if cap <= 0 or not isinstance(f, dict):
        return "", [{"item": "snapshot", "reason": "snapshot cap", "cap": cap}]
    sections = _sections(f)
    if not sections:
        return "", []
    full = "\n".join([HEADER] + sections)
    if estimate(full) <= cap:
        return full, []
    total = len(sections)
    for keep in range(total - 1, -1, -1):
        cand = "\n".join([HEADER] + sections[:keep])
        if estimate(cand) <= cap:
            dropped = total - keep
            return cand, [{"item": "snapshot_sections", "dropped": dropped,
                           "reason": "snapshot cap", "cap": cap}]
    out = "\n".join([HEADER, f"- ({total} section(s) omitted by the snapshot cap)"])
    return out, [{"item": "snapshot_sections", "dropped": total, "reason": "snapshot cap",
                  "tokens": estimate(out), "cap": cap}]


def build(task: dict, worktree: Optional[Path] = None, report: Optional[dict] = None,
          manifest: Optional[dict] = None, max_tokens: int = DEFAULT_SNAPSHOT_TOKENS) -> dict:
    """Assemble the snapshot record for a retry. ``text`` is ``""`` when the cap is 0 (feature
    off) or there is nothing factual to say, so a caller can treat "" as "no snapshot"."""
    cap = int(max_tokens)
    if cap <= 0:
        return {"text": "", "tokens": 0, "estimate_method": "chars/4", "dropped": [],
                "cap": cap, "facts": {"disabled": True}}
    f = facts(task, worktree=worktree, report=report, manifest=manifest)
    text, dropped = render(f, max_tokens=cap)
    return {"text": text, "tokens": estimate(text), "estimate_method": "chars/4",
            "dropped": dropped, "cap": cap, "facts": f}


def write(task_dir: Path, snapshot: dict) -> Optional[Path]:
    """Persist the snapshot next to report.json so a manager can inspect what the retry was fed."""
    text = (snapshot or {}).get("text") or ""
    if not text:
        return None
    from .core import atomic_write

    p = Path(task_dir) / "snapshot.json"
    atomic_write(p, json.dumps(snapshot, ensure_ascii=False, indent=1).encode("utf-8"))
    return p


def purge(task_dir: Optional[Path]) -> None:
    """Remove a stale snapshot.json before a FRESH dispatch, so the file never describes an
    attempt that is not the one a retry would resume."""
    if task_dir is None:
        return
    try:
        (Path(task_dir) / "snapshot.json").unlink(missing_ok=True)
    except OSError:
        pass


def read(task_dir: Path) -> Optional[dict]:
    try:
        data = json.loads((Path(task_dir) / "snapshot.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("text"), str) else None
