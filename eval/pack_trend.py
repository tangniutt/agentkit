# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Pack audit aggregate trend: is the scheduler improving across recorded tasks?

``agentkit pack audit`` answers for one ``pack.json``. This harness answers for all of them:
it walks ``<root>/.agentkit/tasks/*/pack.json``, reuses ``agentkit.pack.audit`` as the single
per-pack roll-up (no re-counting, no re-routing), and aggregates:

* mean/median/min/max total tokens,
* per-zone kept tokens (from the manifest ``tokens.by_zone``),
* must kept / dropped (a dropped must is the red flag),
* the drop-reason histogram,
* ``memory_zone_status`` counts,
* the noise ratio (kept scored rows under ``memory_floor``),
* the same totals split by date (month, from the sibling ``task.json`` ``created`` epoch, falling
  back to a manifest ``created`` string) and by manifest ``version``,
* the worst packs by total tokens, named, so a reader can audit them individually.

Ambiguity policy (simplest option): "date" is the task's ``created`` stamp where the recorder
wrote one, else the manifest's ``created`` string, else the group is ``unknown``; "version" is the
manifest schema ``version`` (the pack writer does not record an agentkit release). A pack whose
audit has a red flag is never excluded -- it is the most interesting row.

Usage::

    python -m eval.pack_trend [--root .] [--json]

Read-only: this module never changes the packer, its budgets or its ranking.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import mean, median
from typing import Optional

from agentkit import pack


def _load(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _created_date(task_dir: Path, manifest: dict) -> str:
    """The month a pack was recorded: sibling task.json epoch first, then manifest ``created``."""
    task = _load(task_dir / "task.json") or {}
    created = task.get("created")
    if isinstance(created, (int, float)) and not isinstance(created, bool):
        import datetime

        return datetime.datetime.fromtimestamp(float(created), tz=datetime.timezone.utc).strftime("%Y-%m")
    raw = manifest.get("created")
    if isinstance(raw, str) and len(raw) >= 7 and raw[4] == "-":
        return raw[:7]
    return "unknown"


def collect(root: str) -> list:
    """Every recorded pack under ``root``, each with its audit report attached."""
    base = Path(root) / ".agentkit" / "tasks"
    rows = []
    if not base.is_dir():
        return rows
    for task_dir in sorted(base.iterdir()):
        manifest = _load(task_dir / "pack.json")
        if manifest is None:
            continue
        report = pack.audit(manifest)
        rows.append({
            "task": task_dir.name,
            "date": _created_date(task_dir, manifest),
            "version": str(manifest.get("version")),
            "manifest": manifest,
            "report": report,
        })
    return rows


def _stats(values: list) -> dict:
    if not values:
        return {"mean": 0.0, "median": 0.0, "min": 0, "max": 0}
    return {
        "mean": round(mean(values), 2),
        "median": round(median(values), 2),
        "min": min(values),
        "max": max(values),
    }


def _group(rows: list) -> dict:
    """The per-group version of the headline numbers (date buckets, version buckets)."""
    totals = [r["report"]["total_tokens"] for r in rows]
    return {
        "packs": len(rows),
        "total_tokens": _stats(totals),
        "must_dropped": sum(len(r["report"]["must"]["dropped"]) for r in rows),
    }


def aggregate(rows: list) -> dict:
    reports = [r["report"] for r in rows]
    totals = [rep["total_tokens"] for rep in reports]
    # Per-zone tokens come from the manifests' own by_zone map; that is what the pack wrote.
    zone_tokens: dict = {}
    for row in rows:
        by_zone = (row.get("manifest") or {}).get("tokens") or {}
        if not isinstance(by_zone, dict):
            continue
        by_zone = by_zone.get("by_zone") or {}
        for zone, tok in (by_zone if isinstance(by_zone, dict) else {}).items():
            if isinstance(tok, (int, float)) and not isinstance(tok, bool):
                zone_tokens.setdefault(str(zone), []).append(int(tok))
    zones = {z: _stats(v) for z, v in sorted(zone_tokens.items())}

    must_kept = [i for rep in reports for i in rep["must"]["kept"]]
    must_dropped = [i for rep in reports for i in rep["must"]["dropped"]]
    reasons: dict = {}
    for rep in reports:
        for key, n in (rep.get("drop_reasons") or {}).items():
            reasons[key] = reasons.get(key, 0) + n
    statuses: dict = {}
    for rep in reports:
        key = str(rep.get("memory_zone_status") or "unknown")
        statuses[key] = statuses.get(key, 0) + 1

    scored = sum(int(rep.get("noise", {}).get("scored") or 0) for rep in reports)
    below = sum(int(rep.get("noise", {}).get("below_floor") or 0) for rep in reports)

    by_date: dict = {}
    by_version: dict = {}
    for row in rows:
        by_date.setdefault(row["date"], []).append(row)
        by_version.setdefault(row["version"], []).append(row)

    worst = sorted(
        (
            {
                "task": r["task"],
                "total_tokens": r["report"]["total_tokens"],
                "red_flags": r["report"]["red_flags"],
                "date": r["date"],
            }
            for r in rows
        ),
        key=lambda w: w["total_tokens"],
        reverse=True,
    )

    return {
        "packs": len(rows),
        "ok": not must_dropped and all(not r["report"]["red_flags"] for r in rows),
        "total_tokens": _stats(totals),
        "zones": zones,
        "must": {"kept": len(must_kept), "dropped": len(must_dropped), "dropped_ids": must_dropped},
        "drop_reasons": reasons,
        "memory_zone_status": statuses,
        "noise": {
            "scored": scored,
            "below_floor": below,
            "ratio": round(below / scored, 4) if scored else 0.0,
        },
        "by_date": {d: _group(v) for d, v in sorted(by_date.items())},
        "by_version": {v: _group(g) for v, g in sorted(by_version.items())},
        "worst": worst,
    }


def verdict(agg: dict, top: int = 3) -> str:
    """One-screen health verdict with the numbers that justify it."""
    total = agg.get("total_tokens") or {}
    must = agg.get("must") or {}
    noise = agg.get("noise") or {}
    lines = [
        f"PACK TREND: {'OK' if agg.get('ok') else 'RED FLAG'} over {agg.get('packs', 0)} packs",
        f"total tokens: mean {total.get('mean', 0)}  median {total.get('median', 0)}"
        f"  min {total.get('min', 0)}  max {total.get('max', 0)}",
        f"must kept: {must.get('kept', 0)}  must dropped: {must.get('dropped', 0)}",
    ]
    if must.get("dropped_ids"):
        lines.append("must dropped ids: " + ", ".join(str(i) for i in must["dropped_ids"]))
    zones = ", ".join(f"{z} {v.get('mean', 0)}" for z, v in (agg.get("zones") or {}).items())
    lines.append("zone mean tokens: " + (zones or "(none)"))
    hist = ", ".join(f"{k} {v}" for k, v in sorted((agg.get("drop_reasons") or {}).items()))
    lines.append("drop reasons: " + (hist or "(none)"))
    status = ", ".join(f"{k} {v}" for k, v in sorted((agg.get("memory_zone_status") or {}).items()))
    lines.append("memory zone status: " + (status or "(none)"))
    lines.append(f"noise: {noise.get('below_floor', 0)}/{noise.get('scored', 0)} scored kept rows"
                 f" below floor ({round(float(noise.get('ratio') or 0) * 100)}%)")
    dates = agg.get("by_date") or {}
    if len(dates) >= 2:
        first, last = list(dates.items())[0], list(dates.items())[-1]
        a = first[1]["total_tokens"]["mean"]
        b = last[1]["total_tokens"]["mean"]
        delta = ((b - a) / a * 100) if a else 0.0
        lines.append(f"trend {first[0]} -> {last[0]}: mean {a} -> {b}"
                     f" ({'+' if delta > 0 else ''}{round(delta, 1)}%)")
    elif dates:
        lines.append(f"trend: one date group ({list(dates)[0]}), need two to say improving")
    else:
        lines.append("trend: no recorded packs")
    if agg.get("worst"):
        names = ", ".join(f"{w['task']} {w['total_tokens']}tok" for w in agg["worst"][:top])
        lines.append(f"worst packs: {names}")
    return "\n".join(lines)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="Aggregate `pack audit` reports across recorded tasks.")
    ap.add_argument("root", nargs="?", default=None,
                    help="repo root holding .agentkit/tasks (positional; default .)")
    ap.add_argument("--root", dest="root_opt", help="same as the positional root")
    ap.add_argument("--json", action="store_true", help="print the aggregate JSON instead of text")
    args = ap.parse_args(argv)
    rows = collect(args.root or args.root_opt or ".")
    agg = aggregate(rows)
    if args.json:
        print(json.dumps(agg, indent=2, sort_keys=True))
    else:
        print(verdict(agg))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
