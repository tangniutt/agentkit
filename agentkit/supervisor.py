# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""External stall supervisor core (fix C part 2, issue #34).

The worker's own watchdogs only run while its loop keeps returning. A segment
that never issues a model call, or whose subprocess sits without reading input,
has no round to count and no stream to watch. This module decides from outside
whether such a segment is stalled, using growth signals only:

- transcript bytes / mtime
- the worktree diff fingerprint (same algorithm as ``Worker.diff_fingerprint``)

Process liveness, CPU usage and "no error" are deliberately absent: they are not
evidence of progress. The scheduler/dispatch layer owns the impure parts (kill,
resume via ``task resume``/``task handoff``, ending the task). This module only
takes snapshots and returns verdicts / evidence, so it stays pure and testable.

The stall window is per-segment, not a global timeout: ``expected_seconds()``
derives it from the task-size estimate, the segment's round cap and the recent
per-round wall-clock cost for this backend+model. A segment is checked at 2x
that baseline.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

MAX_SUPERVISOR_RESUMES = 2  # at most two automatic supervisor resumes per task
STALL_FACTOR = 2.0  # a segment is checked at 2x its expected elapsed time
ZERO_CHANGE_RESUME_CAP = 1  # a zero-change failed task is steered ONE more time, never a loop


@dataclass(frozen=True)
class Snapshot:
    """The only progress signals a segment produces. Ordering matters for ``advanced``."""

    transcript_bytes: int
    transcript_mtime: float
    diff_fingerprint: str


def _finite(name: str, value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number, got {value!r}") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return number


def _positive(name: str, value) -> float:
    number = _finite(name, value)
    if number <= 0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return number


def expected_seconds(task_size, max_rounds, per_round_cost) -> float:
    """Expected wall-clock duration of one segment, in seconds.

    ``task_size`` is the estimated number of rounds the task will need (>= 1);
    ``max_rounds`` is this segment's round cap; ``per_round_cost`` is the recent
    measured wall-clock seconds per round for this backend+model. The size is
    capped by the segment's round cap, so a 10-round task and a 100-round task
    get different baselines. Callers must pass a measured per-round cost; there
    is no hardcoded global timeout.
    """
    size = _positive("task_size", task_size)
    rounds = _positive("max_rounds", max_rounds)
    per_round = _positive("per_round_cost", per_round_cost)
    return min(size, rounds) * per_round


def diff_fingerprint(worktree) -> str:
    """The worktree diff fingerprint, reusing ``Worker.diff_fingerprint``.

    Called unbound with a minimal object: the worker method only reads ``self.wt``.
    Kept as a function here so the supervisor can fingerprint a worktree without
    constructing a Worker or importing worker code at module load time.
    """
    from types import SimpleNamespace

    from .worker import Worker

    return Worker.diff_fingerprint(SimpleNamespace(wt=Path(worktree)))


def snapshot(transcript_path, worktree, *, fingerprint: Optional[Callable[[Path], str]] = None) -> Snapshot:
    """Record the current growth signals for a segment.

    ``fingerprint`` is an injection point for tests; production callers use the
    default worktree diff fingerprint. A missing transcript is (0 bytes, 0 mtime).
    """
    size, mtime = 0, 0.0
    if transcript_path is not None:
        path = Path(transcript_path)
        try:
            if path.is_file():
                st = path.stat()
                size, mtime = st.st_size, st.st_mtime
        except OSError:
            pass
    fp = fingerprint or diff_fingerprint
    return Snapshot(int(size), float(mtime), str(fp(Path(worktree))))


def advanced(previous: Optional[Snapshot], current: Snapshot) -> bool:
    """True iff at least one growth signal moved since ``previous``.

    A changed size, a changed mtime, or a changed diff fingerprint is activity.
    With no previous snapshot there is nothing to compare, so this is False; the
    caller starts the stall timer at segment launch instead.
    """
    if previous is None:
        return False
    return (current.transcript_bytes != previous.transcript_bytes
            or current.transcript_mtime != previous.transcript_mtime
            or current.diff_fingerprint != previous.diff_fingerprint)


def check(now, last_growth_time, baseline, backoff_until=None) -> str:
    """Verdict for a running segment: ``growing``, ``stalled`` or ``waiting``.

    - ``waiting``: a documented backoff is still active (429 capacity wait,
      retry sleep, ``Outcome('paused')`` pending). A legitimate wait is never
      declared stalled.
    - ``stalled``: no growth for more than 2x the baseline and the backoff has
      expired.
    - ``growing``: inside the 2x window. Callers refresh ``last_growth_time``
      whenever ``advanced()`` reports new activity.

    ``backoff_until`` is an epoch timestamp; ``None`` means no backoff.
    """
    now_f = _finite("now", now)
    growth_f = _finite("last_growth_time", last_growth_time)
    baseline_f = _positive("baseline", baseline)
    if backoff_until is not None and now_f < _finite("backoff_until", backoff_until):
        return "waiting"
    if now_f - growth_f > STALL_FACTOR * baseline_f:
        return "stalled"
    return "growing"


def supervisor_resumes(task: dict) -> int:
    """How many automatic supervisor resumes this task has already used."""
    try:
        return max(0, int((task or {}).get("supervisor_resumes") or 0))
    except (TypeError, ValueError):
        return 0


def resume_decision(task: dict, evidence: dict) -> dict:
    """Decide what the scheduler may do for a confirmed stall.

    Under the cap: ``{"action": "resume", "supervisor_resumes": n + 1, ...}``.
    At/over the cap: ``{"action": "fail", "supervisor_resumes": n, "evidence":
    evidence}`` - never a third resume. This function does not mutate the task
    and never ends it; the caller records the resume or fails the task with the
    returned evidence.
    """
    used = supervisor_resumes(task)
    if used >= MAX_SUPERVISOR_RESUMES:
        return {"action": "fail", "supervisor_resumes": used, "evidence": evidence}
    return {"action": "resume", "supervisor_resumes": used + 1, "evidence": None}


def record_resume(task: dict, decision: dict) -> int:
    """Persist an allowed resume on the task record; return the new count."""
    if decision.get("action") != "resume":
        raise ValueError("cannot record a supervisor resume past the cap")
    task["supervisor_resumes"] = int(decision["supervisor_resumes"])
    return task["supervisor_resumes"]


ZERO_CHANGE_STEER = (
    "The previous attempt ended with ZERO file changes while its check failed. "
    "Do not survey again. Make the first file edit within the first 10 tool calls, and create the "
    "test file the check names FIRST (write it even before the fix). The task ends only when the "
    "check passes; an attempt that changes nothing is a failure, not a finish."
)


def zero_change_resumes(task: dict) -> int:
    """How many automatic zero-change resumes this task has already used."""
    try:
        return max(0, int((task or {}).get("zero_change_resumes") or 0))
    except (TypeError, ValueError):
        return 0


def zero_change_decision(task: dict, *, changed: bool, verdict: Optional[str], cap: int = ZERO_CHANGE_RESUME_CAP) -> dict:
    """Decide whether a terminal run with no file changes earns ONE steering resume.

    Fires only for an unchanged worktree whose check FAILED (``verdict == "fail"``). A
    passing zero-change run is untouched, ``invalid`` (a missing/broken check command) is
    a configuration problem, not a zero-edit run, and needs_review is the manager's. Past
    ``cap`` the answer stays ``none``: the verdict stands and the manager decides. This
    function is pure; the caller records the resume.
    """
    try:
        limit = max(0, int(cap))
    except (TypeError, ValueError):
        limit = ZERO_CHANGE_RESUME_CAP
    if changed or verdict != "fail":
        return {"action": "none", "zero_change_resumes": zero_change_resumes(task)}
    used = zero_change_resumes(task)
    if used >= limit:
        return {"action": "none", "zero_change_resumes": used}
    return {"action": "resume", "zero_change_resumes": used + 1, "steer": ZERO_CHANGE_STEER}


def record_zero_change_resume(task: dict, decision: dict) -> int:
    """Persist an allowed zero-change resume on the task record; return the new count."""
    if decision.get("action") != "resume":
        raise ValueError("cannot record a zero-change resume past the cap")
    task["zero_change_resumes"] = int(decision["zero_change_resumes"])
    task["zero_change_steer"] = str(decision.get("steer") or ZERO_CHANGE_STEER)
    return task["zero_change_resumes"]


def log_tail(path, lines: int = 40, max_bytes: int = 65536) -> str:
    """Last ``lines`` lines of a segment log, or '' when it is missing/unreadable."""
    if path is None:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return ""
    text = data.decode("utf-8", "replace").splitlines()
    return "\n".join(text[-lines:]) if lines > 0 else ""


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def stall_evidence(*, now, last_growth_time, baseline, current: Snapshot,
                   growth_times: Iterable[float] = (), log_path=None,
                   log_tail_lines: int = 40) -> dict:
    """The bundle a caller attaches when ending a task failed past the resume cap.

    Includes the last growth timestamps, the frozen fingerprint (the segment's
    final snapshot) and the segment log tail. Timestamps are epoch seconds plus
    a UTC ISO form for human reading.
    """
    now_f = _finite("now", now)
    growth_f = _finite("last_growth_time", last_growth_time)
    baseline_f = _positive("baseline", baseline)
    times = [round(float(t), 3) for t in growth_times] or [round(growth_f, 3)]
    return {
        "detected_at": round(now_f, 3),
        "detected_at_iso": _iso(now_f),
        "last_growth_time": round(growth_f, 3),
        "last_growth_at": _iso(growth_f),
        "growth_times": times[-10:],
        "stall_seconds": round(now_f - growth_f, 3),
        "baseline_seconds": round(baseline_f, 3),
        "stalled_after_seconds": round(STALL_FACTOR * baseline_f, 3),
        "frozen_fingerprint": current.diff_fingerprint,
        "transcript_bytes": current.transcript_bytes,
        "transcript_mtime": current.transcript_mtime,
        "log_tail": log_tail(log_path, log_tail_lines),
    }
