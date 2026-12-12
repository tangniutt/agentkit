# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Post-0.3.1 batch 2: a rolling per-model feedback table — RECORD ONLY.

Owner decision (2026-12-11): the filtered borrow list's item ③ is downgraded to a ledger the
manager reads. It never influences dispatch, routing, cooldown, model choice or acceptance; it has
no threshold that triggers anything, makes no model call and predicts no cost. This module only
aggregates what is already on disk, computed on read:

* **task records** (``.agentkit/tasks/*/task.json``) give the alias a task was dispatched to, the
  verifier's ``verdict`` and the ``error_code``; ONLY an independent verified pass counts as a
  success (the same rule as ``task report``, groups and the officer);
* **gateway rows** (``agentkit.usage``, opened read-only) give requests, prompt/completion tokens,
  cache reads and — when the ledger has a ``quota`` column — quota units. Rows the ledger cannot
  answer are ``unmeasured``: counted, never estimated and never zero-filled.

Infrastructure exclusions use only what a task record can prove: an error code from the fixed
``INFRA`` table. A box pause/cooldown has no per-task record (some of those spans surface as
``AK-TASK-INTERRUPTED`` and are excluded there), and whether a dead worker had edited before dying
is not knowable from the record — both limits are stated in every report (``notes``) instead of
being guessed at. Nothing here is a new store: every number is derived on each read.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

from .core import AKError, Ctx, Result

DEFAULT_DAYS = 30
ACTIVE = {"queued", "starting", "running", "verifying"}
NOT_FINAL = {"paused", "stopped", "cancelled"}

# code -> why it is infrastructure. Only a code a task record really carries can be here; the
# classifier is this closed table (auditable) and nothing is inferred from free text.
INFRA = {
    "AK-MODEL-429": "quota / rate limit (429)",
    "AK-MODEL-UNAVAILABLE": "gateway 5xx / 503",
    "AK-MODEL-TIMEOUT": "model did not answer",
    "AK-MODEL-NETWORK": "model endpoint unreachable",
    "AK-SANDBOX-UNAVAILABLE": "sandbox could not start",
    "AK-TASK-INTERRUPTED": "worker process died (a box pause/reboot cannot be told apart)",
    "AK-WORKER-CRASH": "worker process crashed",
}

VERDICT_CODES = {"fail": "AK-VERIFY-FAIL", "invalid": "AK-ENV-INVALID",
                 "needs_review": "AK-VERIFY-SUSPICIOUS"}

NOTES = [
    "record only: nothing here changes dispatch, routing, cooldown, model choice or acceptance",
    "verified_pass = the independent verifier's pass on a done task; needs_review, fail and invalid are not passes",
    "infra (excluded from the rate, counted): " + ", ".join(f"{c} ({why})" for c, why in INFRA.items()),
    "not provable from a task record: box pause/cooldown spans (no per-task record; some surface as "
    "AK-TASK-INTERRUPTED and are excluded there) and whether a dead worker had edited before dying",
    "AK-ENV-INVALID (a broken check command) counts as a failure: environmental, but not on the "
    "owner's exclusion list, so the ledger does not silently drop it",
    "pending = no final outcome yet (active/queued/paused/stopped/cancelled/interrupted); evidence neither way",
    "unmeasured = no gateway rows for the task (accounting off, no token name, unknown model id): kept "
    "out of the token math, counted, never estimated or zero-filled",
    "tokens cover every measured attempt of the alias's tasks, passes and failures alike; per_pass "
    "divides by all verified passes (a task with no rows lowers the per-pass average rather than being guessed)",
    "a handed-off task is counted once, under the alias on its record (the last segment); its earlier "
    "segments are not separable from it",
]


def _records(root) -> list:
    """Every readable task.json, in id order. Never creates a directory: this command writes nothing."""
    base = Path(root) / ".agentkit" / "tasks"
    out = []
    if not base.is_dir():
        return out
    for d in sorted(base.iterdir()):
        p = d / "task.json"
        if d.is_dir() and p.is_file():
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict) and rec.get("id"):
                out.append(rec)
    return out


def _classify(t: dict) -> tuple:
    """(kind, code): pass | infra | pending | fail. Pure; only the record's own fields decide."""
    status = str(t.get("status") or "")
    verdict = str(t.get("verdict") or "")
    code = str(t.get("error_code") or "")
    if status == "done" and verdict == "pass":
        return "pass", ""
    if code in INFRA:
        return "infra", code
    if status in ACTIVE or status in NOT_FINAL or status == "interrupted":
        return "pending", status or "unknown"
    if status in ("done", "failed"):
        return "fail", code or VERDICT_CODES.get(verdict) or "no-verdict"
    return "pending", status or "unknown"


def _task_tokens(cfg: dict, t: dict, db: str, end_epoch: int) -> tuple:
    """(dict|None, reason): this task's gateway rows summed, or None and why it is unmeasured."""
    from . import usage as U
    from .tasks import _gateway_models   # the one attribution rule for alias -> gateway id

    token = str(t.get("usage_token") or "").strip()
    if not token:
        return None, "no gateway token name recorded for this task"
    start, end = U.task_window(t, end_epoch=end_epoch)
    if start is None:
        return None, "task start time is unknown"
    models = _gateway_models(cfg, t)
    if not models:
        return None, "the gateway model id is unknown (alias removed or reconfigured)"
    parts = [U.task_usage(db, token_name=token, model_name=model, start_epoch=start, end_epoch=end)
             for model in models]
    for part in parts:
        if part.get("source") != "gateway":
            return None, str(part.get("reason") or "gateway rows unreadable")
    total = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_read_tokens": 0,
             "cache_unknown_requests": 0, "quota": 0}
    for part in parts:
        for key in ("requests", "prompt_tokens", "completion_tokens", "cache_read_tokens",
                    "cache_unknown_requests"):
            total[key] += int(part.get(key, 0) or 0)
        if isinstance(part.get("quota"), (int, float)) and not isinstance(part.get("quota"), bool):
            total["quota"] += int(part["quota"])
        else:
            total["quota"] = None  # one id's rows cannot report quota -> the sum is unmeasured
    if total["requests"] == 0:
        # Zero rows is not a measurement of zero tokens: the token may be wrong or its rows pruned.
        return None, "no gateway rows for this task's token name and window"
    return total, ""


def _row(alias: str) -> dict:
    return {"model": alias, "dispatched": 0, "verified_pass": 0, "fail": 0, "infra": 0,
            "pending": 0, "handoffs": 0, "infra_codes": {}, "fail_codes": {},
            "measured": 0, "unmeasured": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "cache_read_tokens": 0, "cache_unknown_requests": 0, "quota": 0, "reasons": {}}


def _count(row: dict, key: str, reason: str = "") -> None:
    if reason:
        row["reasons"][reason] = row["reasons"].get(reason, 0) + 1
    row[key] += 1


def _finish(row: dict) -> dict:
    """Turn the accumulator into one reported row. Rates and per-pass costs, never zero-filled."""
    measured, unmeasured = row["measured"], row["unmeasured"]
    quota = row["quota"]
    reasons = row.pop("reasons")
    tok = {k: row.pop(k) for k in ("measured", "unmeasured", "prompt_tokens", "completion_tokens",
                                   "cache_read_tokens", "cache_unknown_requests", "quota")}
    denom = row["dispatched"] - row["infra"] - row["pending"]
    row["denominator"] = denom
    row["pass_rate"] = round(row["verified_pass"] / denom, 4) if denom > 0 else None
    out_tokens = {"measured_tasks": measured, "unmeasured_tasks": unmeasured}
    if measured:
        out_tokens.update({k: tok[k] for k in ("prompt_tokens", "completion_tokens",
                                               "cache_read_tokens", "cache_unknown_requests")})
        if quota is not None:
            out_tokens["quota"] = quota
        passes = row["verified_pass"]
        per = {"prompt_tokens": None if not passes else int(round(tok["prompt_tokens"] / passes)),
               "completion_tokens": None if not passes else int(round(tok["completion_tokens"] / passes)),
               "cache_read_share": (round(tok["cache_read_tokens"] / tok["prompt_tokens"], 4)
                                    if tok["prompt_tokens"] > 0 else None)}
        if quota is not None:
            per["quota"] = None if not passes else int(round(quota / passes))
        row["tokens"] = out_tokens
        row["per_pass"] = per
    else:
        row["tokens"] = out_tokens
        row["per_pass"] = None
    if reasons:
        row["unmeasured_reasons"] = dict(sorted(reasons.items()))
    return row


def collect(root, cfg: dict, *, days: int = DEFAULT_DAYS, now: Optional[float] = None) -> dict:
    """Compute the whole ledger from disk. Pure read: the gateway DB is opened ``mode=ro``."""
    from .config import usage_settings

    now = float(time.time() if now is None else now)
    days = int(days)
    if days < 1:
        raise AKError("--days must be at least 1", "the window is whole days back from now",
                      "agentkit model-ledger --days 30", code="AK-USAGE")
    since, until = int(now - days * 86400), int(now)
    usage_cfg = usage_settings(cfg)
    db = usage_cfg["gateway_db"] or ""
    enabled = bool(usage_cfg["enabled"])
    rows: dict = {}
    skipped = {"outside_window": 0, "no_created_time": 0}
    for t in _records(root):
        try:
            created = int(float(t.get("created")))
        except (TypeError, ValueError):
            skipped["no_created_time"] += 1
            continue
        if not since <= created <= until:
            skipped["outside_window"] += 1
            continue
        alias = str(t.get("model") or t.get("backend") or "unknown").strip() or "unknown"
        row = rows.setdefault(alias, _row(alias))
        row["dispatched"] += 1
        row["handoffs"] += int(t.get("handoffs") or 0)
        kind, code = _classify(t)
        if kind == "pass":
            row["verified_pass"] += 1
        elif kind == "infra":
            _count(row, "infra")
            row["infra_codes"][code] = row["infra_codes"].get(code, 0) + 1
        elif kind == "pending":
            _count(row, "pending")
        else:
            _count(row, "fail")
            row["fail_codes"][code] = row["fail_codes"].get(code, 0) + 1
        if not enabled:
            _count(row, "unmeasured", "usage accounting is off ([usage] enabled=false)")
            continue
        # A finished/paused task ends at ``ended``; a live or resumed one is read up to now. The
        # record's window starts at ``created`` (usage.task_window), so every attempt of the same
        # token is covered; a resume clears ``ended``, which is exactly why it is the only signal.
        end_epoch = int(float(t.get("ended") or until))
        part, reason = _task_tokens(cfg, t, db, end_epoch)
        if part is None:
            _count(row, "unmeasured", reason)
            continue
        row["measured"] += 1
        for key in ("prompt_tokens", "completion_tokens", "cache_read_tokens",
                    "cache_unknown_requests"):
            row[key] += part[key]
        if part.get("quota") is None:
            row["quota"] = None
        elif row["quota"] is not None:
            row["quota"] += int(part["quota"])
    models = [_finish(row) for _, row in sorted(rows.items())]
    sums = {k: sum(m[k] for m in models) for k in
            ("dispatched", "verified_pass", "fail", "infra", "pending")}
    sums["measured_tasks"] = sum(m["tokens"]["measured_tasks"] for m in models)
    sums["unmeasured_tasks"] = sum(m["tokens"]["unmeasured_tasks"] for m in models)
    denom = sums["dispatched"] - sums["infra"] - sums["pending"]
    sums["denominator"] = denom
    sums["pass_rate"] = round(sums["verified_pass"] / denom, 4) if denom > 0 else None
    gateway = {"enabled": enabled, "measured_tasks": sums["measured_tasks"],
               "unmeasured_tasks": sums["unmeasured_tasks"]}
    if not enabled:
        gateway["reason"] = "usage accounting is off ([usage] enabled=false)"
    elif sums["unmeasured_tasks"]:
        gateway["reason"] = "some tasks have no gateway rows; see each model's unmeasured_reasons"
    data = {"days": days, "window": {"since": since, "until": until}, "gateway": gateway,
            "models": models, "totals": sums, "skipped": skipped, "notes": list(NOTES)}
    data["table"] = render_table(models, sums)
    return data


# ---------------------------------------------------------------- human table


def _cell(value, fmt: str = "{:g}") -> str:
    return "-" if value is None else fmt.format(value)


def render_table(models: list, totals: dict) -> list:
    """The human view. Same numbers as the JSON rows: both derive from the same data."""
    head = ["model", "dispatched", "pass", "rate", "infra", "pend", "unmeas",
            "prompt/pass", "compl/pass", "cache%"]
    body = []
    for m in models:
        per = m.get("per_pass") or {}
        body.append([str(m["model"]), str(m["dispatched"]), str(m["verified_pass"]),
                     _cell(None if m["pass_rate"] is None else m["pass_rate"] * 100, "{:.1f}%"),
                     str(m["infra"]), str(m["pending"]), str(m["tokens"]["unmeasured_tasks"]),
                     _cell(per.get("prompt_tokens")), _cell(per.get("completion_tokens")),
                     _cell(None if per.get("cache_read_share") is None
                           else per["cache_read_share"] * 100, "{:.1f}%")])
    body.append(["TOTAL", str(totals["dispatched"]), str(totals["verified_pass"]),
                 _cell(None if totals["pass_rate"] is None else totals["pass_rate"] * 100, "{:.1f}%"),
                 str(totals["infra"]), str(totals["pending"]), str(totals["unmeasured_tasks"]),
                 "-", "-", "-"])
    widths = [max(len(r[i]) for r in [head, *body]) for i in range(len(head))]
    out = ["  ".join(c.ljust(widths[i]) for i, c in enumerate(head)).rstrip()]
    out.append("  ".join("-" * w for w in widths))
    for r in body:
        out.append("  ".join(str(c).ljust(widths[i]) if i == 0 else str(c).rjust(widths[i])
                             for i, c in enumerate(r)).rstrip())
    return out


def days_arg(a) -> int:
    """--days, validated once: both the JSON and the --human path share this one rule."""
    raw = getattr(a, "days", None)
    try:
        days = DEFAULT_DAYS if raw is None else int(raw)
    except (TypeError, ValueError):
        raise AKError("--days must be an integer", "the window is whole days back from now",
                      "agentkit model-ledger --days 30", code="AK-USAGE") from None
    if days < 1:
        raise AKError("--days must be at least 1", "the window is whole days back from now",
                      "agentkit model-ledger --days 30", code="AK-USAGE")
    return days


def cmd_model_ledger(ctx: Ctx, a) -> Result:
    return Result(collect(ctx.root, ctx.config, days=days_arg(a)))


def human_table(data: dict) -> str:
    """The --human rendering for one ledger payload: the table, then the window and the caveats."""
    lines = list(data.get("table") or [])
    gate = data.get("gateway") or {}
    state = "on" if gate.get("enabled") else "off"
    lines += ["", f"window: last {data.get('days')} days; usage accounting {state}"]
    if gate.get("reason") and gate.get("enabled"):
        lines.append(f"gateway: {gate['reason']}")
    skipped = data.get("skipped") or {}
    if skipped.get("outside_window") or skipped.get("no_created_time"):
        lines.append(f"skipped: {skipped.get('outside_window', 0)} outside the window, "
                     f"{skipped.get('no_created_time', 0)} with no usable created time")
    lines += ["", "Notes:"] + [f"- {n}" for n in data.get("notes") or []]
    return "\n".join(lines)
