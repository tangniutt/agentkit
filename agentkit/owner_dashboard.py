# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Host-neutral snapshot substrate for the owner dashboard.

The dashboard is a portable static site: it reads a JSON file and never calls a
manager runtime.  This module produces that file from generic patrol input.
Only an allowlist of fields survives; secrets, host paths, chat IDs and goal IDs
are dropped before serialization.  Every visible item carries ``verified_by``
and an explicit age, so proxy data can never be presented as a live gate.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .core import AKError, atomic_write

SCHEMA_VERSION = "dashboard-snapshot/v1"
VERIFIED_BY = ("gate", "receipt", "proxy")
STATES = ("awaiting_owner", "awaiting_manager", "stale", "done", "running", "failed")

FRESH_SEC = 45 * 60
AGING_SEC = 2 * 60 * 60
ACTIVE_STALE_SEC = 3 * 60 * 60
OWNER_STALE_SEC = 24 * 60 * 60

# Fields copied into the snapshot.  Anything else in the patrol input is
# discarded, which is the strongest guarantee that host-specific identifiers
# cannot leak through an unknown key.
_ITEM_FIELDS = (
    "item_id", "state", "verified_by", "observed_at", "age_sec", "staleness",
    "title", "context", "dispatchable", "detail", "stale_reason", "role_line",
)
_SENSITIVE_KEY = re.compile(
    r"(?i)(secret|token|password|passwd|credential|api[_-]?key|authorization|"
    r"cookie|private[_-]?key|session|bearer|chat[_-]?id|goal[_-]?id|space[_-]?id|"
    r"conversation[_-]?id|webhook|httpx?_proxy|muse[_-]?path)"
)
_SECRET_VALUE = (
    re.compile(r"(?i)\b(?:sk|gh[pousr])[-_][A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~-]{8,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bhttps?://[^/\s:]+:[^@\s]+@\S+"),
)
_HOST_PATH = (
    re.compile(r"(?i)\b(?:[A-Za-z]:\\Users\\[^\\\s]+|/Users/[^/\s]+|/home/[^/\s]+)"),
    re.compile(r"(?i)(?:~|~[^/\s]+)/workspace/[^\s]*"),
)
_HOST_ID = (
    re.compile(r"(?i)\bchat[_-]?(?:id|conversation)[=: ]+[A-Za-z0-9_-]{4,}"),
    re.compile(r"(?i)\bgoal[_-]?id[=: ]+[A-Za-z0-9_-]{4,}"),
)
_REDACTED = "[redacted]"


def _clean_text(value: Any) -> str:
    text = str(value)
    for pattern in _SECRET_VALUE + _HOST_PATH + _HOST_ID:
        text = pattern.sub(_REDACTED, text)
    return text


def sanitize(value: Any) -> Any:
    """Recursively drop sensitive keys and scrub host/secret material in text."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            name = str(key)
            if _SENSITIVE_KEY.search(name):
                continue
            out[name] = sanitize(item)
        return out
    if isinstance(value, (list, tuple)):
        return [sanitize(x) for x in value]
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return _clean_text(value)


def parse_time(value: Any) -> datetime:
    """Parse an ISO-8601 timestamp; naive values are treated as UTC."""
    text = str(value or "").strip()
    if not text:
        raise AKError("timestamp is missing", "every item needs observed_at", "use ISO-8601 with a timezone", code="AK-DASHBOARD")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as e:
        raise AKError("timestamp is invalid", text, "use ISO-8601 with a timezone", code="AK-DASHBOARD") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def staleness(age_sec: int) -> str:
    """Badge tier: fresh, aging (>45m) or stale (>2h)."""
    if age_sec > AGING_SEC:
        return "stale"
    if age_sec > FRESH_SEC:
        return "aging"
    return "fresh"


def stale_mark(state: str, age_sec: int) -> str | None:
    """Sub-mark for needs-you: active slices >3h, owner items >24h."""
    if state == "stale":
        return "stale_state"
    if state == "awaiting_owner" and age_sec > OWNER_STALE_SEC:
        return "owner_wait_over_24h"
    if state in ("awaiting_manager", "stale", "running") and age_sec > ACTIVE_STALE_SEC:
        return "active_over_3h"
    return None


def needs_you(items: Iterable[dict], *, now: datetime | None = None) -> list[dict]:
    """Owner-first ordering; running, undispatchable, done and failed records are excluded.

    The badge tier (>45m / >2h) is a display age.  The stale sub-mark uses the
    slower operational thresholds (>3h active, >24h owner) and never turns a
    proxy record into a gate-verified one.
    """
    clock = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    rank = {"awaiting_owner": 0, "awaiting_manager": 1, "stale": 2, "done": 3}
    visible = []
    for raw in items:
        item = normalize_item(raw, now=clock)
        if item["state"] in ("running", "done", "failed") or not item["dispatchable"]:
            continue
        visible.append(item)
    return sorted(visible, key=lambda i: (rank.get(i["state"], 4), -i["age_sec"], i["item_id"]))


def normalize_item(raw: dict, *, now: datetime) -> dict:
    """Convert one patrol record into an allowlisted, verified snapshot item."""
    if not isinstance(raw, dict):
        raise AKError("dashboard item is not an object", repr(raw)[:120], "pass a JSON object", code="AK-DASHBOARD")
    item_id = str(raw.get("item_id") or "").strip()
    if not item_id:
        raise AKError("dashboard item has no item_id", repr(raw)[:120], "give every item a stable id", code="AK-DASHBOARD")
    state = str(raw.get("state") or "").strip()
    if state not in STATES:
        raise AKError("dashboard item state is unknown", f"{item_id}: {state}", f"use one of {', '.join(STATES)}", code="AK-DASHBOARD")
    verified_by = str(raw.get("verified_by") or "").strip()
    if verified_by not in VERIFIED_BY:
        raise AKError("dashboard item has no valid verified_by", f"{item_id}: {verified_by}",
                      f"use one of {', '.join(VERIFIED_BY)}", code="AK-DASHBOARD")
    observed = parse_time(raw.get("observed_at"))
    age_sec = max(0, int((now - observed).total_seconds()))
    clean = sanitize({k: raw.get(k) for k in _ITEM_FIELDS if k in raw})
    role_line = str(clean.get("role_line") or "").strip()
    if role_line:
        clean["role_line"] = role_line
    else:
        clean.pop("role_line", None)
    title = role_line or str(clean.get("title") or "").strip() or item_id
    clean.update({
        "title": _clean_text(title),
        "item_id": _clean_text(item_id),
        "state": state,
        "verified_by": verified_by,
        "observed_at": observed.isoformat().replace("+00:00", "Z"),
        "age_sec": age_sec,
        "staleness": staleness(age_sec),
        "stale_reason": stale_mark(state, age_sec),
        "dispatchable": bool(raw.get("dispatchable", True)),
    })
    return {k: clean[k] for k in _ITEM_FIELDS if k in clean}


def build_snapshot(items: Iterable[dict], *, now: datetime | None = None, source: str = "patrol") -> dict:
    """Build a host-neutral snapshot with owner-first needs-you ordering."""
    clock = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    normalized = [normalize_item(i, now=clock) for i in items]
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": clock.isoformat().replace("+00:00", "Z"),
        "source": _clean_text(source),
        "items": normalized,
        "needs_you": needs_you(normalized, now=clock),
        "landed": [i for i in normalized if i["state"] == "done"],
    }


def snapshot_bytes(snapshot: dict) -> bytes:
    return (json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def write_snapshot(path: str | Path, snapshot: dict) -> Path:
    """Atomically replace the snapshot so readers never see a partial file."""
    target = Path(path)
    atomic_write(target, snapshot_bytes(snapshot))
    return target


def load_snapshot(path: str | Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise AKError("dashboard snapshot schema is unsupported", str(data.get("schema_version"))[:80],
                      f"regenerate with {SCHEMA_VERSION}", code="AK-DASHBOARD")
    return data


def assert_host_neutral(snapshot: dict) -> None:
    """Fail closed if a host identifier or secret survived sanitization."""
    blob = snapshot_bytes(snapshot).decode("utf-8")
    for pattern in _SECRET_VALUE + _HOST_PATH + _HOST_ID:
        if pattern.search(blob):
            raise AKError("dashboard snapshot contains host material", pattern.pattern,
                          "drop the field or redact the value", code="AK-DASHBOARD")
