# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Manager-side patrol reminders: duplicate work and dangerous commands.

These are advisory only.  Alerts never change task state, acceptance, merges or
releases.  They carry `verified_by=proxy` and a rule ID so the owner can see
that they are static observations, not gate results.
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import owner_dashboard as OD
from .core import AKError

ACTIVE_STATES = ("awaiting_owner", "awaiting_manager", "running", "stale")
SAFE_DELETE_TARGETS = ("build/", "dist/", ".pytest_cache/", "__pycache__/", "node_modules/")

RULES = (
    ("CMD-FORCE-PUSH", re.compile(r"(?i)\bgit\s+push\b.*(?:--force(?:-with-lease)?|(?:^|\s)-f(?:\s|$))")),
    ("CMD-RECURSIVE-DELETE", re.compile(r"(?i)\b(?:rm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(\S+)|del\s+/s\s+/q\s+(\S+)|rmdir\s+/s\s+(\S+))")),
    ("CMD-CREDENTIAL-DUMP", re.compile(r"(?i)(?:(?:cat|type)\s+\S*(?:\.aws/credentials|\.env|id_rsa)|(?:printenv|env)\s*\|\s*(?:grep|findstr)\s+.*(?:token|key|secret|password))")),
    ("CMD-BROAD-CHMOD", re.compile(r"(?i)\bchmod\s+-R\s+777\b")),
)


def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _alert(rule_id: str, context: str, now: datetime, **extra) -> dict:
    clean = OD._clean_text(context)[:160]
    out = {
        "rule_id": rule_id,
        "context": clean,
        "verified_by": "proxy",
        "observed_at": now.isoformat().replace("+00:00", "Z"),
        "age_sec": 0,
    }
    out.update(extra)
    return out


def detect_duplicate_work(slices: Iterable[dict], *, now: datetime | None = None) -> list[dict]:
    """One alert per overlapping pair of slices seen in the last 24 hours."""
    clock = _now(now)
    active = []
    for raw in slices:
        if not isinstance(raw, dict) or raw.get("state") not in ACTIVE_STATES:
            continue
        try:
            observed = OD.parse_time(raw.get("observed_at"))
        except AKError:
            continue
        if (clock - observed).total_seconds() > OD.OWNER_STALE_SEC:
            continue
        files = {str(p).strip() for p in (raw.get("changed_files") or []) if str(p).strip()}
        active.append((str(raw.get("item_id") or ""), files))
    alerts = []
    for i, (a_id, a_files) in enumerate(active):
        for b_id, b_files in active[i + 1:]:
            overlap = sorted(a_files & b_files)
            if overlap:
                alerts.append(_alert("duplicate_work", "overlap: " + ", ".join(overlap), clock,
                                     item_ids=[a_id, b_id], files=overlap))
    return alerts


def scan_commands(lines: Iterable[str], *, now: datetime | None = None) -> list[dict]:
    """Static regex scan; safe build-artifact deletes are not alerted."""
    clock = _now(now)
    alerts = []
    for line in lines:
        text = str(line)
        for rule_id, pattern in RULES:
            match = pattern.search(text)
            if not match:
                continue
            if rule_id == "CMD-RECURSIVE-DELETE":
                target = next((g for g in match.groups() if g), "")
                if any(target.startswith(safe) for safe in SAFE_DELETE_TARGETS):
                    continue
            alerts.append(_alert(rule_id, text, clock, snippet=OD._clean_text(text)[:160]))
    return alerts


def summarize(alerts: Iterable[dict], *, incidents: Iterable[str] = ()) -> list[dict]:
    """Three hits with no real incident degrade a rule to log-only."""
    known = set(incidents or ())
    counts: dict[str, int] = {}
    for alert in alerts:
        counts[alert["rule_id"]] = counts.get(alert["rule_id"], 0) + 1
    out = []
    for alert in alerts:
        log_only = counts[alert["rule_id"]] >= 3 and alert["rule_id"] not in known
        updated = dict(alert)
        updated["severity"] = "log_only" if log_only else "reminder"
        updated["notify"] = not log_only
        out.append(updated)
    return out


def render_report(alerts: Iterable[dict]) -> str:
    lines = []
    for alert in alerts:
        lines.append(f"[{alert['rule_id']}] {alert.get('verified_by', 'proxy')}: {alert.get('context', '')}")
    return "\n".join(lines) + ("\n" if lines else "")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentkit-dashboard-patrol", description="advisory patrol alerts")
    p.add_argument("--input", required=True, help="JSON with slices, command_log and optional incidents")
    p.add_argument("--output", help="write the JSON report here")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    alerts = detect_duplicate_work(data.get("slices") or []) + scan_commands(data.get("command_log") or [])
    report = {"schema_version": OD.SCHEMA_VERSION, "alerts": summarize(alerts, incidents=data.get("incidents") or [])}
    blob = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output:
        Path(args.output).write_text(blob, encoding="utf-8")
    else:
        print(blob, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
