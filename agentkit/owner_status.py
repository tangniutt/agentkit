# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Versioned, host-neutral owner status envelope.

Nothing here exports a goal, prompt, environment, credential or private path.
Fields come from task records through the same allowlist and redaction as the
portable dashboard snapshot.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__, owner_dashboard as OD, role_line as RL, tasks as T
from .core import CHARS_PER_TOKEN, Ctx, Result

SCHEMA_VERSION = "status/v1"
# The owner panel consumes the full needs_you list; the generic default budget
# truncates it, dropping the newest items. An explicit --budget still wins.
STATUS_BUDGET_TOKENS = 20000


def _state(task: dict) -> str:
    status = str(task.get("status") or "")
    if task.get("accepted"):
        return "done"  # manager accepted (landed); no longer awaiting the owner
    if task.get("rejected"):
        return "failed"  # owner/manager rejected; terminal, not awaiting anyone
    if status in ("done", "verifying"):
        return "done" if task.get("verdict") == "pass" else "awaiting_owner"
    if status in T.RESUMABLE:
        return "awaiting_manager"
    if status == "waiting":
        return "awaiting_owner"
    if status in ("queued", "starting", "running"):
        return "running"
    if status in ("failed", "cancelled"):
        return "failed"  # terminal: not owner-actionable and not resumable
    return "awaiting_manager"


def build(ctx: Ctx, *, now: datetime | None = None) -> dict:
    clock = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    root = Path(ctx.root)
    records = []
    for t in T.all_tasks(root):
        if not isinstance(t, dict):
            continue
        records.append({
            "item_id": str(t.get("id") or ""),
            "state": _state(t),
            "verified_by": "gate" if t.get("verdict") in ("pass", "reject") else "proxy",
            "observed_at": datetime.fromtimestamp(float(t.get("created") or clock.timestamp()), tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "title": str(t.get("role_line") or "") or str(t.get("id") or ""),
            # Counts, never the goal/prompt text.
            "context": f"checks={len(t.get('checks') or [])}",
            "dispatchable": _state(t) != "running",
            "role_line": str(t.get("role_line") or ""),
            "role_ok": bool(t.get("role_line") and RL.verify(t, {"checks": t.get("checks") or [],
                                                                  "allow": t.get("allow") or [],
                                                                  "baseline_must_fail": (t.get("acceptance") or {}).get("baseline_must_fail", True)})),
        })
    ages = [max(0, int((clock - OD.parse_time(r["observed_at"])).total_seconds())) for r in records]
    envelope = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": clock.isoformat().replace("+00:00", "Z"),
        "gate_verdict": "pass" if any(r["verified_by"] == "gate" and r["state"] == "done" for r in records) else "none",
        "staleness_sec": max(ages) if ages else 0,
        "needs_you": OD.needs_you(records, now=clock),
        "workers": [{"item_id": r["item_id"], "state": r["state"], "verified_by": r["verified_by"],
                     "role_line": r["role_line"], "role_ok": r["role_ok"]} for r in records],
        "queue": [{"item_id": r["item_id"], "state": r["state"], "verified_by": r["verified_by"]}
                  for r in records if r["state"] == "running"],
        "landed": sorted(
            (OD.normalize_item(r, now=clock) for r in records if r["state"] == "done"),
            key=lambda i: -i["age_sec"],
        ),
        "infra": {"version": __version__, "python": "3.10+"},
    }
    clean = OD.sanitize(envelope)
    OD.assert_host_neutral(clean)
    return clean


def cmd_status(ctx: Ctx, a) -> Result:
    # The CLI has a global no-op --json flag; the owner envelope is always JSON
    # so a host cannot accidentally get a prose view of proxy data.
    if "--budget" in (ctx.argv or []):
        return Result(build(ctx))  # explicit user budget wins
    return Result(build(ctx), budget_chars=max(ctx.budget_chars, STATUS_BUDGET_TOKENS * CHARS_PER_TOKEN))
