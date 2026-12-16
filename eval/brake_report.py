# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Stall-brake effectiveness report (offline, no model, no network).

Scans task records (``.agentkit/tasks/*/task.json`` plus ``report.json``) and the
per-task event logs (``.agentkit/logs/events-<id>.jsonl``) and reports, per task:
rounds, brake firing counts and outcome. It then aggregates the median rounds of
tasks where any brake fired vs tasks where none did.

Brake event names come from ``agentkit/worker.py`` (0.3.15):

- ``core_edit_brake`` (steer at ``core_edit_steer``) and ``core_edit_stop``
- ``zero_edit_brake`` (0.3.8 zero-edit steer)
- ``readonly_steer`` (and ``readonly_brake`` blocks, counted separately)

This is an observational report, not a controlled experiment: tasks differ in
size, model and brief, so the medians are descriptive only. The report says so
in ``caveats`` when n is small (fewer than ``SMALL_N`` tasks in a bucket).

CLI: ``python -m eval.brake_report [--agentkit DIR] [--out FILE]`` prints JSON.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

SCHEMA_VERSION = "1.0"
SMALL_N = 5          # below this many tasks in a bucket, say so
LONG_ROUNDS = 200    # a task this long is listed for manual inspection

# aggregate key -> worker event names counted as that brake
BRAKES = {
    "core_edit_steer": ("core_edit_brake",),
    "core_edit_stop": ("core_edit_stop",),
    "readonly": ("readonly_steer", "readonly_brake"),
    "zero_edit": ("zero_edit_brake",),
}


def median(values):
    """Median of a numeric list; ``None`` for an empty list (never NaN in JSON)."""
    vals = [v for v in values if v is not None]
    return statistics.median(vals) if vals else None


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _events(agentkit: Path, tid: str) -> list:
    path = agentkit / "logs" / f"events-{tid}.jsonl"
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("run_id") in (None, tid):
                    out.append(rec)
    except FileNotFoundError:
        pass
    return out


def _brake_counts(events: list) -> dict:
    names = [e.get("event") for e in events]
    return {key: sum(names.count(n) for n in evs) for key, evs in BRAKES.items()}


def _why(events: list, task: dict) -> str:
    """Best-effort reason for a long run, from what the records already say."""
    for ev in reversed(events):
        if ev.get("event") in ("worker_end", "forced_stop", "error", "crash"):
            bits = [str(ev.get(k)) for k in ("event", "error_code", "status") if ev.get(k)]
            return " / ".join(bits)
    return str(task.get("status") or "")


def scan(agentkit) -> dict:
    """Read-only scan of ``agentkit`` (usually ``<repo>/.agentkit``). Returns the report dict."""
    agentkit = Path(agentkit)
    tasks = []
    for tdir in sorted((agentkit / "tasks").glob("*")):
        task = _read_json(tdir / "task.json")
        if not isinstance(task, dict):
            continue
        tid = str(task.get("id") or tdir.name)
        events = _events(agentkit, tid)
        report = _read_json(tdir / "report.json") or {}
        tasks.append({
            "id": tid,
            "rounds": task.get("rounds"),
            "status": task.get("status"),
            "backend": task.get("backend"),
            "outcome": report.get("verdict") or task.get("status"),
            "brakes": _brake_counts(events),
            "why": _why(events, task),
        })

    return {
        "schema_version": SCHEMA_VERSION,
        "source": str(agentkit),
        "tasks": tasks,
        "brake_counts": {k: sum(t["brakes"][k] for t in tasks) for k in BRAKES},
        "most_fired": _most_fired(tasks),
        "aggregate": summarize(tasks),
        "small_n": any(summarize(tasks)[k]["n"] < SMALL_N for k in ("fired", "clean")),
        "caveats": _caveats(tasks),
        "long_tasks": [{"id": t["id"], "rounds": t["rounds"], "outcome": t["outcome"],
                        "why": t["why"]}
                       for t in tasks if (t["rounds"] or 0) > LONG_ROUNDS],
    }


def summarize(tasks: list) -> dict:
    """Split tasks into brake-fired vs clean, with median rounds per bucket."""
    fired = [t for t in tasks if any(t["brakes"].values())]
    clean = [t for t in tasks if not any(t["brakes"].values())]
    out = {
        "tasks": len(tasks),
        "fired": {"n": len(fired), "median_rounds": median([t["rounds"] for t in fired]),
                  "ids": [t["id"] for t in fired]},
        "clean": {"n": len(clean), "median_rounds": median([t["rounds"] for t in clean]),
                  "ids": [t["id"] for t in clean]},
    }
    if not fired or not clean:
        out["delta_median_rounds"] = None
    else:
        out["delta_median_rounds"] = out["fired"]["median_rounds"] - out["clean"]["median_rounds"]
    return out


def _most_fired(tasks: list):
    counts = {k: sum(t["brakes"][k] for t in tasks) for k in BRAKES}
    if not any(counts.values()):
        return None
    return max(counts, key=lambda k: counts[k])


def _caveats(tasks: list) -> list:
    agg = summarize(tasks)
    out = []
    for name in ("fired", "clean"):
        if agg[name]["n"] < SMALL_N:
            out.append(f"{name}: n={agg[name]['n']} (< {SMALL_N}) — median not stable, "
                       "treat as descriptive only")
    if agg["fired"]["n"] and agg["clean"]["n"]:
        out.append("observational split, not a controlled A/B: task size, model and brief differ")
    external = [t for t in tasks if t.get("backend") != "builtin"]
    if external and not agg["fired"]["n"]:
        out.append(f"{len(external)} task(s) ran on a non-builtin backend, which does not emit "
                   "brake events — their zero counts mean 'not recorded', not 'not fired'")
    return out


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="offline stall-brake effectiveness report")
    ap.add_argument("--agentkit", default=None, help=".agentkit directory (default: repo root)")
    ap.add_argument("--out", default=None, help="write JSON here instead of stdout")
    return ap


def default_agentkit() -> Path:
    """The repo's ``.agentkit``; from a worktree, the main checkout's (shared records)."""
    repo = Path(__file__).resolve().parents[1]
    if (repo / ".agentkit").is_dir():
        return repo / ".agentkit"
    git = repo / ".git"
    try:
        line = git.read_text(encoding="utf-8").strip()      # worktree: "gitdir: <main>/.git/worktrees/X"
        if line.startswith("gitdir:"):
            main = Path(line.split(":", 1)[1].strip()).parents[1].parent
            if (main / ".agentkit").is_dir():
                return main / ".agentkit"
    except OSError:
        pass
    return repo / ".agentkit"


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.agentkit) if args.agentkit else default_agentkit()
    data = scan(root)
    text = json.dumps(data, indent=1, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
