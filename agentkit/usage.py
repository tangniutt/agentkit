# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP0: per-task usage read from the local new-api gateway log.

All worker traffic goes through a local gateway that writes one row per request into its SQLite
``logs`` table. That ledger is the source of truth; AgentKit does not proxy, estimate or infer.
A task is attributed to rows by three facts the dispatcher already knows:

``token_name``   the gateway token *name* created for this task (never its key)
``model_name``   the model id the request used
``start_epoch`` / ``end_epoch``  the task's wall-clock window, inclusive

The database is opened with URI ``mode=ro``: it is never written, never locked for writing and
never created. Any failure (no path, missing file, unreadable, unexpected schema) returns
``{"source": "unmeasured", "reason": ...}``. Unmeasured is a first-class answer (contract P6):
a number that was not read from the ledger is never returned.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Optional

SOURCE = "gateway"
UNMEASURED = "unmeasured"


def _unmeasured(reason: str) -> dict:
    return {"source": UNMEASURED, "reason": str(reason)[:200]}


def _cache_tokens(other) -> Optional[int]:
    """Cache-read tokens from the row's ``other`` JSON, or None when this row cannot say.

    None covers: no ``other``, invalid JSON, a non-object, a missing key and a non-numeric value.
    It is never treated as 0 on the way in: the caller counts it as ``cache_unknown_requests``.
    """
    if not isinstance(other, str) or not other.strip():
        return None
    try:
        data = json.loads(other)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("cache_tokens")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _open_read_only(path: Path) -> sqlite3.Connection:
    """Open by URI with ``mode=ro``: SQLite then refuses to write or create the file itself."""
    uri = path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5)
    con.execute("PRAGMA query_only = ON")   # belt and braces: writes are rejected at the engine
    return con


def task_usage(db_path, *, token_name: str, model_name: str,
               start_epoch, end_epoch) -> dict:
    """Sum the gateway ledger for one task window. Never raises; never writes the database.

    Returns ``{"source": "gateway", "token": ..., "model": ..., "window": {"start": S, "end": E},
    "requests": n, "prompt_tokens": n, "completion_tokens": n, "cache_read_tokens": n,
    "cache_unknown_requests": n}`` or ``{"source": "unmeasured", "reason": "..."}``.
    """
    token_name = str(token_name or "").strip()
    model_name = str(model_name or "").strip()
    if not token_name:
        return _unmeasured("no gateway token name recorded for this task")
    if not model_name:
        return _unmeasured("no model name recorded for this task")
    try:
        start, end = int(start_epoch), int(end_epoch)
    except (TypeError, ValueError):
        return _unmeasured("task time window is unknown")
    if end < start:
        return _unmeasured("task time window is invalid")
    raw_path = str(db_path or "").strip()
    if not raw_path:
        return _unmeasured("no gateway database configured ([usage] gateway_db)")
    path = Path(raw_path).expanduser()
    if not path.is_file():
        return _unmeasured("gateway database not found")
    con = None
    try:
        con = _open_read_only(path)
        rows = con.execute(
            "SELECT prompt_tokens, completion_tokens, other FROM logs "
            "WHERE token_name = ? AND model_name = ? AND created_at BETWEEN ? AND ?",
            (token_name, model_name, start, end),
        ).fetchall()
    except sqlite3.Error as e:
        return _unmeasured(f"gateway database unreadable: {e}")
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
    prompt = completion = cache = unknown = 0
    for prompt_tokens, completion_tokens, other in rows:
        prompt += int(prompt_tokens or 0)
        completion += int(completion_tokens or 0)
        value = _cache_tokens(other)
        if value is None:
            unknown += 1
        else:
            cache += value
    return {
        "source": SOURCE,
        "token": token_name,
        "model": model_name,
        "window": {"start": start, "end": end},
        "requests": len(rows),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_read_tokens": cache,
        "cache_unknown_requests": unknown,
    }


def task_window(task: dict, end_epoch=None) -> tuple:
    """(start, end) epoch seconds for a task record: created to ``end_epoch``.

    ``created`` is the record's first timestamp and survives resumes (``resume`` clears ``started``
    and sets a new one), so the window covers every run of the task under its token. ``started`` is
    only a fallback for a record that somehow lacks ``created``.
    Returns ``(None, None)`` when the record carries no usable start time.
    """
    start = task.get("created") or task.get("started")
    try:
        start = int(float(start))
    except (TypeError, ValueError):
        return None, None
    end = time.time() if end_epoch is None else end_epoch
    try:
        end = int(float(end))
    except (TypeError, ValueError):
        return None, None
    return start, max(start, end)
