# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Live-fire statistics for the external brake observer (offline, no model, no network).

The external observer went live in 0.3.35 (``brake_observer_started``). This script
replays ``.agentkit/logs/events-*.jsonl`` plus the task records and reports, per task:

- whether the observer started, and with which ``core_edit_steer`` / ``core_edit_stop``;
- at which round it first saw a core (non-test) edit (``core_edit_observed``);
- whether a ``core_edit_brake`` steer record and/or a ``core_edit_stop`` fired, and at
  which round;
- what happened afterwards: resumed and completed, or abandoned.

False fire: a task that was hard-stopped and then completed after a resume. A task that
was stopped and abandoned is at least not disconfirmed by the record.

Threshold sensitivity: for every candidate ``(steer, stop)`` pair it counts how many
observed dispatch segments would have been steered or stopped, using the round of the
first observed core edit where there was one and the observed length where there was
none. A segment cut short by an actual stop is *censored*: for a candidate stop value
above the cut the answer is unknown, not "no".

Ambiguity (also recorded in CHANGELOG): ``core_edit_observed`` is only emitted when a
core edit happens, so for unedited segments the counter value is inferred from the last
event of the dispatch, and a resume restarts the observer's counter. Numbers are
descriptive; with a handful of live dispatches they cannot validate a threshold beyond
"no evidence against".

CLI: ``python -m eval.brake_live_stats [--agentkit DIR] [--out FILE]`` prints JSON.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCHEMA_VERSION = "1.0"
DEFAULT_STEER = 15
DEFAULT_STOP = 25
# candidate (steer, stop) pairs: below default, default, above default
DEFAULT_GRID = ((10, 20), (12, 20), (15, 25), (20, 30), (25, 35))
MIN_STOPS_FOR_TUNING = 5
SUCCESS_STATES = {"verified", "done", "passed", "pass", "complete", "completed", "accepted"}


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _events(agentkit: Path, tid: str) -> list:
    """The task's event records; foreign ``run_id`` lines are skipped, never fatal."""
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


def _step(rec) -> int:
    return _int(rec.get("step")) or 0


def dispatches(events: list) -> list:
    """Split a task's events into observer dispatch segments.

    Each ``brake_observer_started`` opens a segment; it closes at the next start or at
    the end of the log (a resume re-runs the observer with a fresh counter, so segments
    are the honest unit for threshold replay). Steps are global across the task.
    """
    starts = [i for i, e in enumerate(events) if e.get("event") == "brake_observer_started"]
    out = []
    for n, i in enumerate(starts):
        j = starts[n + 1] if n + 1 < len(starts) else len(events)
        seg = events[i:j]
        start_step = _step(seg[0])
        end_step = max((_step(e) for e in seg), default=start_step)
        edits = [e for e in seg if e.get("event") == "core_edit_observed"]
        brakes = [e for e in seg if e.get("event") == "core_edit_brake"
                  and e.get("component") == "supervisor"]
        stops = [e for e in seg if e.get("event") == "core_edit_stop"]
        out.append({
            "start_step": start_step,
            "end_step": end_step,
            "rounds": max(0, end_step - start_step),
            "steer_at": _int(seg[0].get("core_edit_steer")),
            "stop_at": _int(seg[0].get("core_edit_stop")),
            "midrun_steer_supported": bool(seg[0].get("midrun_steer_supported")),
            "core_edit_round": (_step(edits[0]) - start_step) if edits else None,
            "brake_round": _int(brakes[0].get("rounds")) if brakes else None,
            "brake_record_only": bool(brakes[0].get("record_only")) if brakes else None,
            "stop_round": _int(stops[0].get("rounds")) if stops else None,
            "stopped": bool(stops),
        })
    return out


def task_stats(tid: str, task: dict, report: dict, events: list) -> dict:
    """Everything the log says about one task's brake history."""
    segs = dispatches(events)
    brakes = [e for e in events if e.get("event") == "core_edit_brake"
              and e.get("component") == "supervisor"]
    stops = [e for e in events if e.get("event") == "core_edit_stop"]
    stop_idx = [i for i, e in enumerate(events) if e.get("event") == "core_edit_stop"]
    resume_idx = [i for i, e in enumerate(events) if e.get("event") == "resumed"]
    resumed_after_stop = any(ri > si for si in stop_idx for ri in resume_idx)
    outcome = report.get("verdict") or task.get("status")
    success = str(outcome or "").lower() in SUCCESS_STATES or str(task.get("status") or "").lower() in SUCCESS_STATES
    stopped = bool(stops)
    if not stopped:
        stopped_then = None
    elif success and resumed_after_stop:
        stopped_then = "completed"
    elif str(task.get("status") or "").lower() in ("running", "queued", "waiting"):
        stopped_then = "open"
    else:
        stopped_then = "abandoned"
    first_core = next((d["core_edit_round"] for d in segs
                       if d["core_edit_round"] is not None), None)
    return {
        "id": tid,
        "backend": task.get("backend"),
        "rounds": _int(task.get("rounds")),
        "status": task.get("status"),
        "outcome": outcome,
        "success": success,
        "observer_started": bool(segs),
        "dispatches": segs,
        "steer_at": segs[-1]["steer_at"] if segs else None,
        "stop_at": segs[-1]["stop_at"] if segs else None,
        "core_edit_observed_round": first_core,
        "core_edit_after_resume": any(d["core_edit_round"] is not None for d in segs[1:]),        "brake_round": _int(brakes[0].get("rounds")) if brakes else None,
        "brake_record_only": bool(brakes[0].get("record_only")) if brakes else None,
        "stop_round": _int(stops[0].get("rounds")) if stops else None,
        "stop_code": stops[0].get("error_code") if stops else None,
        "resumed": bool(resume_idx),
        "resumed_after_stop": resumed_after_stop,
        "stopped_then": stopped_then,
        "false_fire": None if not stopped else stopped_then == "completed",
    }


def threshold_sensitivity(tasks: list, grid=DEFAULT_GRID) -> list:
    """How many observed dispatches each candidate ``(steer, stop)`` would have hit.

    ``length`` is the round of the first observed core edit, or the dispatch length when
    no core edit was ever seen. A stop fires before the edit iff ``stop <= length``.
    A segment that an actual stop cut short is censored for higher candidate stops.
    """
    live = [t for t in tasks if t["observer_started"]]
    rows = []
    for steer, stop in grid:
        steered, stopped, unknown = set(), set(), set()
        for t in live:
            for d in t["dispatches"]:
                edited = d["core_edit_round"]
                length = edited if edited is not None else d["rounds"]
                if steer and length >= steer:
                    steered.add(t["id"])
                if not stop:
                    continue
                if length >= stop:
                    stopped.add(t["id"])
                elif edited is None and d["stopped"]:
                    unknown.add(t["id"])
        rows.append({
            "steer": steer,
            "stop": stop,
            "would_steer": sorted(steered),
            "would_stop": sorted(stopped),
            "unknown": sorted(unknown - stopped),
        })
    return rows


def false_fire(tasks: list) -> dict:
    """Classify every task that was hard-stopped by what happened after the stop."""
    stopped = [t for t in tasks if t["stopped_then"] is not None]
    done = [t for t in stopped if t["stopped_then"] == "completed"]
    gone = [t for t in stopped if t["stopped_then"] == "abandoned"]
    open_ = [t for t in stopped if t["stopped_then"] == "open"]
    return {
        "stopped": len(stopped),
        "completed_after_stop": len(done),
        "abandoned": len(gone),
        "open": len(open_),
        "false_fire_rate": (len(done) / len(stopped)) if stopped else None,
        "completed_ids": [t["id"] for t in done],
        "abandoned_ids": [t["id"] for t in gone],
        "open_ids": [t["id"] for t in open_],
    }


def verdict(tasks: list) -> dict:
    """Keep 15/25 unless the live record actually justifies a change."""
    live = [t for t in tasks if t["observer_started"]]
    stops = [t for t in tasks if t["stopped_then"] is not None]
    brakes = [t for t in tasks if t["brake_round"] is not None]
    ff = false_fire(tasks)
    steer_live = sum(1 for t in live for d in t["dispatches"]
                     if d["brake_round"] is not None and d["brake_record_only"])
    numbers = {
        "tasks": len(tasks),
        "observed": len(live),
        "steer_records": len(brakes),
        "steer_record_only": steer_live,
        "hard_stops": len(stops),
        "completed_after_stop": ff["completed_after_stop"],
        "abandoned": ff["abandoned"],
        "false_fire_rate": ff["false_fire_rate"],
    }
    reasons = [
        f"{len(live)} task(s) ran with the observer live; {len(brakes)} steer record(s), "
        f"{len(stops)} hard stop(s)",
    ]
    if steer_live:
        reasons.append(f"{steer_live} steer record(s) were record-only: mid-run steer "
                       "injection is unsupported on this backend, so the steer threshold "
                       "has had no effect yet")
    if ff["completed_after_stop"] or ff["abandoned"]:
        reasons.append(f"of {len(stops)} stop(s), {ff['completed_after_stop']} completed "
                       f"after a resume and {ff['abandoned']} were abandoned "
                       f"(false-fire rate {ff['false_fire_rate']:.0%})")
    if len(stops) < MIN_STOPS_FOR_TUNING:
        reasons.append(f"only {len(stops)} hard stop(s) since 0.3.35; below "
                       f"{MIN_STOPS_FOR_TUNING} a threshold change is not evidence-based")
    if len(stops) < MIN_STOPS_FOR_TUNING:
        rec = "keep 15/25"
    elif ff["completed_after_stop"] > ff["abandoned"]:
        rec = "adjust: raise core_edit_stop"
    elif ff["abandoned"] > ff["completed_after_stop"]:
        rec = "keep 15/25 (or tighten)"
    else:
        rec = "keep 15/25"
    return {"current": f"{DEFAULT_STEER}/{DEFAULT_STOP}", "recommendation": rec,
            "numbers": numbers, "reasons": reasons}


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
        tasks.append(task_stats(tid, task, report, events))

    live = [t for t in tasks if t["observer_started"]]
    return {
        "schema_version": SCHEMA_VERSION,
        "source": str(agentkit),
        "tasks": tasks,
        "aggregate": {
            "tasks": len(tasks),
            "observed": len(live),
            "core_edit_observed": sum(1 for t in live if t["core_edit_observed_round"] is not None),
            "brake_records": sum(1 for t in live if t["brake_round"] is not None),
            "hard_stops": sum(1 for t in live if t["stop_round"] is not None),
            "midrun_steer_supported": sum(1 for t in live for d in t["dispatches"]
                                          if d["midrun_steer_supported"]),
        },
        "false_fire": false_fire(tasks),
        "threshold_sensitivity": threshold_sensitivity(tasks),
        "verdict": verdict(tasks),
        "caveats": _caveats(tasks),
    }


def _caveats(tasks: list) -> list:
    live = [t for t in tasks if t["observer_started"]]
    out = []
    if live:
        out.append("observational, not a controlled A/B: task size, model and brief differ")
    if len(live) < 10:
        out.append(f"only {len(live)} observed task(s): compression of the sensitivity grid, "
                   "treat as descriptive")
    missing = [t["id"] for t in tasks if not t["observer_started"]]
    if missing:
        out.append(f"{len(missing)} task(s) predate the 0.3.35 observer or never started it: "
                   "their zero counts mean 'not recorded', not 'not fired'")
    if any(t["core_edit_after_resume"] for t in live):
        out.append("core_edit_observed is emitted only when an edit happens; for unedited "
                   "dispatches the counter value is inferred from the last event")
    return out


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="offline brake observer live-fire statistics")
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
