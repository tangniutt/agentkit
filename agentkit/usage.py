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
    return _field_tokens(other, "cache_tokens")


def _quota_value(other) -> Optional[int]:
    """The ledger's own quota figure from a row's ``other`` JSON, or None when this row cannot say.

    Read from ``other.quota`` (a few gateways bill quota units there); a missing key, invalid JSON
    or a non-numeric value is None, never 0. ``task_usage`` also reads a ``quota`` COLUMN when the
    ledger schema has one -- the two are alternatives, not summed together.
    """
    return _field_tokens(other, "quota")


def _field_tokens(other, field: str) -> Optional[int]:
    if not isinstance(other, str) or not other.strip():
        return None
    try:
        data = json.loads(other)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get(field)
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
    "cache_unknown_requests": n, "quota": n|None}`` or ``{"source": "unmeasured", "reason": "..."}``.

    ``quota`` is the ledger's own quota figure for these rows, summed over the rows that report one
    (``other.quota`` and then a ``quota`` column, when the schema has one). It is ``None`` when no
    row of this set can report quota -- unmeasured, never 0, the same rule as cache reads.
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
        columns = {row[1] for row in con.execute("PRAGMA table_info(logs)").fetchall()}
        quota_col = "quota" if "quota" in columns else None
        rows = con.execute(
            "SELECT prompt_tokens, completion_tokens, other" + (f", {quota_col}" if quota_col else "")
            + " FROM logs WHERE token_name = ? AND model_name = ? AND created_at BETWEEN ? AND ?",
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
    quota = 0
    quota_known = True
    for row in rows:
        prompt_tokens, completion_tokens, other = row[0], row[1], row[2]
        prompt += int(prompt_tokens or 0)
        completion += int(completion_tokens or 0)
        value = _cache_tokens(other)
        if value is None:
            unknown += 1
        else:
            cache += value
        if quota_col is not None and len(row) > 3 and row[3] is not None:
            # the ledger's own column wins when it is present; a non-numeric value is unmeasured
            try:
                quota += int(row[3])
            except (TypeError, ValueError):
                quota_known = False
        else:
            value = _quota_value(other)
            if value is None:
                quota_known = False             # no row of this set can report quota: unmeasured
            else:
                quota += value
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
        "quota": quota if quota_known else None,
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


# ---------------------------------------------------------------- C-26 WP6 slice 5: signal sources


def _ledger_path(db_path) -> tuple:
    """``(path, reason)`` for the read-only ledger: an existing file, else ``(None, why)``."""
    raw_path = str(db_path or "").strip()
    if not raw_path:
        return None, "no gateway database configured ([usage] gateway_db)"
    path = Path(raw_path).expanduser()
    if not path.is_file():
        return None, "gateway database not found"
    return path, ""


def _query(db_path, sql: str, params: tuple) -> tuple:
    """``(rows, reason)`` from the read-only ledger; a failure is a reason, never an exception."""
    path, why = _ledger_path(db_path)
    if path is None:
        return None, why
    con = None
    try:
        con = _open_read_only(path)
        return con.execute(sql, params).fetchall(), ""
    except sqlite3.Error as e:
        return None, f"gateway database unreadable: {e}"
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def consumption(db_path, *, token_name: str, start_epoch, end_epoch) -> dict:
    """Tokens a gateway ACCEPTED for one task window, whatever model the rows name.

    This is the duty officer's "is the worker alive?" signal: a worker burning tokens slowly is
    alive even when it has written no file for hours. Deliberately wider than
    :func:`task_usage` -- a handoff may change the model mid-window, and attributing by token +
    window is exactly what the dispatcher already knows. Returns ``{"source": "gateway",
    "tokens": p + c, "prompt_tokens": p, "completion_tokens": c, "requests": n, "window": {...}}``
    or ``{"source": "unmeasured", "reason": ...}``. Never writes and never creates the database.
    """
    token_name = str(token_name or "").strip()
    if not token_name:
        return _unmeasured("no gateway token name recorded")
    try:
        start, end = int(start_epoch), int(end_epoch)
    except (TypeError, ValueError):
        return _unmeasured("window is unknown")
    if end < start:
        return _unmeasured("window is invalid")
    rows, why = _query(
        db_path,
        "SELECT COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(completion_tokens), 0), COUNT(*) "
        "FROM logs WHERE token_name = ? AND created_at BETWEEN ? AND ?",
        (token_name, start, end),
    )
    if rows is None:
        return _unmeasured(why)
    prompt, completion, requests = (int(x or 0) for x in rows[0])
    return {"source": SOURCE, "tokens": prompt + completion, "prompt_tokens": prompt,
            "completion_tokens": completion, "requests": requests,
            "window": {"start": start, "end": end}}


def alias_health(db_path, aliases, *, window_s: int = 6 * 3600, now=None,
                 min_requests: int = 5, min_success: float = 0.9) -> list:
    """Per-alias health from the gateway ledger, labelled MEASURED or DECLARED -- never invented.

    An alias is a gateway model id (``[groups] supplier_aliases``). A row belongs to it when
    ``model_name`` matches; it SUCCEEDED when ``other.stream_status.status`` is ``ok`` and failed
    when it is ``error`` (new-api writes that field per request). Fewer than ``min_requests``
    measured rows is not evidence of health in either direction, so the alias is reported
    ``declared-healthy`` with the count that was too small; only measured rows can mark an alias
    unhealthy. Returns one record per alias, same order:
    ``{alias, healthy, source: "measured"|"declared", requests, ok, failed, success}``.
    """
    names = [str(a) for a in aliases or [] if str(a).strip()]
    if not names:
        return []
    end = int(float(time.time() if now is None else now))
    start = end - max(1, int(window_s))
    marks = {name: (0, 0) for name in names}
    why = ""
    path, reason = _ledger_path(db_path)
    if path is not None:
        con = None
        try:
            con = _open_read_only(path)
            placeholders = ",".join("?" for _ in names)
            rows = con.execute(
                f"SELECT model_name, other FROM logs WHERE model_name IN ({placeholders}) "
                "AND created_at BETWEEN ? AND ?",
                (*names, start, end),
            ).fetchall()
        except sqlite3.Error as e:
            rows, why = None, f"gateway database unreadable: {e}"
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
    else:
        rows, why = None, reason
    if rows is not None:
        for model_name, other in rows:
            status = None
            if isinstance(other, str) and other.strip():
                try:
                    data = json.loads(other)
                except (ValueError, RecursionError):
                    data = None
                if isinstance(data, dict):
                    stream = data.get("stream_status")
                    status = stream.get("status") if isinstance(stream, dict) else None
            if status is None:
                continue  # a row that cannot say whether it succeeded is not evidence either way
            ok, failed = marks[str(model_name)]
            marks[str(model_name)] = (ok + (1 if status == "ok" else 0),
                                      failed + (0 if status == "ok" else 1))
    out = []
    for name in names:
        ok, failed = marks[name]
        requests = ok + failed
        rec = {"alias": name, "requests": requests, "ok": ok, "failed": failed}
        if requests < max(1, int(min_requests)):
            # Not enough measured rows: report it as declared-healthy, and say so. Zero-padding
            # this to "measured healthy" would be inventing a number the ledger never had.
            rec.update({"healthy": True, "source": "declared",
                        "why": f"{requests} measured requests in {int(window_s)}s "
                               f"(below {int(min_requests)}); declared healthy"})
        else:
            ratio = ok / requests
            rec.update({"healthy": ratio >= float(min_success), "source": "measured",
                        "success": round(ratio, 4),
                        "why": f"{ok}/{requests} measured requests ok" +
                               ("" if ratio >= float(min_success) else f" (below {min_success})")})
        out.append(rec)
    if why:
        # The ledger itself was unreadable: every alias is declared, and the record names why.
        for rec in out:
            rec["why"] = f"{rec['why']}; ledger unreadable ({why})"
    return out
