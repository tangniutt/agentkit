# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Explicit task state machine (structural step 1).

The task record keeps its historical ``status`` field for every existing consumer (CLI
output, groups, goals, plans), but every *stateful* decision is validated here against one
closed transition table and recorded in the record's own ``state_events`` log. This is a
structure, not a convention: an illegal transition raises the registered ``AK-TASK-STATE``
error before any field changes, and the actor (``system``, ``human`` or ``plan``) is part of
the rule.

The lifecycle the brief fixes::

    queued -> running -> verifying -> passed | needs_review | failed | timed_out | infra_failed
    passed        -> accepted            (actor: system | human)
    needs_review  -> accepted            (actor: human | plan[confirm-only])
    needs_review  -> rejected            (actor: human)
    failed        -> queued              (retry)
    timed_out     -> queued              (retry)

Extra rows only preserve behaviour that already existed (pause on a rate limit, cancel,
resume, reject a failed run, ...). They never widen the review rows above: the group
scheduler and the ordinary plan slices call ``tasks.decide`` as ``system``; the CLI passes
``human``; only a confirm-only integration slice uses the narrow ``plan`` actor.

Two ways a record can be read. :func:`derive_state` is the lifecycle state used by the
runner, ``recover``, ``resume`` and ``cancel``. :func:`verified_state` is the state the
*verifier* reached (``pass``/``needs_review``/...), read from the record's ``verdict``; a
record written before this module may hold a paused/stopped status and a verdict at once, so
:func:`transition` accepts an explicit ``frm`` for callers that mean the verified state.
"""

from __future__ import annotations

import time
from typing import Optional

from .core import AKError

# ---------------------------------------------------------------- states

QUEUED = "queued"
RUNNING = "running"
VERIFYING = "verifying"
PASSED = "passed"
NEEDS_REVIEW = "needs_review"
FAILED = "failed"
TIMED_OUT = "timed_out"
INFRA_FAILED = "infra_failed"
ACCEPTED = "accepted"
REJECTED = "rejected"

# Legacy lifecycle outcomes that must keep working unchanged (pause/resume/cancel).
PAUSED = "paused"
STOPPED = "stopped"
CANCELLED = "cancelled"
INTERRUPTED = "interrupted"

STATES = (QUEUED, RUNNING, VERIFYING, PASSED, NEEDS_REVIEW, FAILED, TIMED_OUT,
          INFRA_FAILED, ACCEPTED, REJECTED, PAUSED, STOPPED, CANCELLED, INTERRUPTED)

ACTORS = ("system", "human", "plan")
SYSTEM = frozenset({"system"})
HUMAN = frozenset({"human"})
PLAN = frozenset({"plan"})
# The two manager seats keep their old powers. ``plan`` is deliberately NOT in BOTH: adding
# it would silently widen every retry/reject/cancel edge. Its only new power is CONFIRM.
BOTH = frozenset({"system", "human"})
CONFIRM = HUMAN | PLAN

# (from, to) -> who may do it. The brief's rows are first; the rest are behaviour-preserving
# lifecycle edges. ``needs_review -> accepted`` is reserved for the two decisive seats; the
# plan seat may cross it only for a confirm-only integration (no_diff + every check passed),
# a condition enforced in ``tasks.decide`` before this table is consulted.
TRANSITIONS: dict[tuple[str, str], frozenset] = {
    (QUEUED, RUNNING): SYSTEM,
    (RUNNING, VERIFYING): SYSTEM,
    (VERIFYING, PASSED): SYSTEM,
    (VERIFYING, NEEDS_REVIEW): SYSTEM,
    (VERIFYING, FAILED): SYSTEM,
    (VERIFYING, TIMED_OUT): SYSTEM,
    (VERIFYING, INFRA_FAILED): SYSTEM,
    (PASSED, ACCEPTED): BOTH,
    (NEEDS_REVIEW, ACCEPTED): CONFIRM,
    (NEEDS_REVIEW, REJECTED): HUMAN,
    (FAILED, QUEUED): BOTH,
    (TIMED_OUT, QUEUED): BOTH,
    (INFRA_FAILED, QUEUED): BOTH,
    (FAILED, REJECTED): BOTH,
    (TIMED_OUT, REJECTED): BOTH,
    (INFRA_FAILED, REJECTED): BOTH,
    (PASSED, REJECTED): BOTH,
    # A human may reject a not-yet-finished record (the old decide() had the same freedom).
    (QUEUED, REJECTED): BOTH,
    (VERIFYING, REJECTED): BOTH,
    (PAUSED, REJECTED): BOTH,
    (STOPPED, REJECTED): BOTH,
    (INTERRUPTED, REJECTED): BOTH,
    (CANCELLED, REJECTED): BOTH,
    # A human may reject an already accepted record (reverses the acceptance); decide() is
    # the only writer and records both decisions on the task.
    (ACCEPTED, REJECTED): BOTH,
    # Worker-ended-early outcomes: the runner verifies these too, so they come from verifying.
    (VERIFYING, PAUSED): SYSTEM,
    (VERIFYING, STOPPED): SYSTEM,
    (VERIFYING, INTERRUPTED): SYSTEM,
    (VERIFYING, CANCELLED): BOTH,
    (RUNNING, PAUSED): SYSTEM,
    (RUNNING, STOPPED): SYSTEM,
    (RUNNING, INTERRUPTED): SYSTEM,
    (RUNNING, CANCELLED): BOTH,
    (RUNNING, FAILED): SYSTEM,
    (RUNNING, TIMED_OUT): SYSTEM,
    (RUNNING, INFRA_FAILED): SYSTEM,
    (RUNNING, REJECTED): BOTH,
    # Startup failures happen before the worker ever runs.
    (QUEUED, FAILED): SYSTEM,
    (QUEUED, INFRA_FAILED): SYSTEM,
    (QUEUED, TIMED_OUT): SYSTEM,
    (QUEUED, INTERRUPTED): SYSTEM,
    (QUEUED, CANCELLED): BOTH,
    # Resume/retry from an interrupted lifecycle state.
    (PAUSED, QUEUED): BOTH,
    (STOPPED, QUEUED): BOTH,
    (INTERRUPTED, QUEUED): BOTH,
    (PAUSED, CANCELLED): BOTH,
    (STOPPED, CANCELLED): BOTH,
    (INTERRUPTED, CANCELLED): BOTH,
    # A timed-out record that the worker left paused can still be cancelled, from either seat.
    (TIMED_OUT, CANCELLED): BOTH,
    # A stalled worker that recover first marked interrupted is failed by the supervisor.
    (INTERRUPTED, FAILED): SYSTEM,
}

# Infrastructure failures are excluded from capability judgements elsewhere; keep the same
# closed table so the state machine classifies them identically (see model_ledger.INFRA).
INFRA_CODES = frozenset({
    "AK-MODEL-429", "AK-MODEL-UNAVAILABLE", "AK-MODEL-TIMEOUT", "AK-MODEL-NETWORK",
    "AK-SANDBOX-UNAVAILABLE", "AK-TASK-INTERRUPTED", "AK-WORKER-CRASH",
})

_VERIFIED_FROM_VERDICT = {"pass": PASSED, "needs_review": NEEDS_REVIEW}


def classify(status: str, verdict: Optional[str] = None, error_code: str = "",
             timed_out: bool = False, stopped: Optional[str] = None) -> str:
    """Map a legacy (status, verdict, code) result to the explicit terminal state.

    Pure. ``invalid`` is a capability failure (failed), a timed-out check or model call is
    ``timed_out`` (not failed), and an infrastructure code is ``infra_failed``.
    """
    status = str(status or "")
    verdict = str(verdict or "")
    code = str(error_code or "")
    if status == "done":
        if verdict == "pass":
            return PASSED
        if verdict == "needs_review":
            return NEEDS_REVIEW
        if timed_out or code == "AK-MODEL-TIMEOUT":
            return TIMED_OUT
        if code in INFRA_CODES:
            return INFRA_FAILED
        return FAILED
    if status == "failed":
        if timed_out or code == "AK-MODEL-TIMEOUT":
            return TIMED_OUT
        if code in INFRA_CODES:
            return INFRA_FAILED
        return FAILED
    if status == "paused":
        # A model timeout only pauses the worker; the outcome is its own ``timed_out`` state so
        # a resume is routed as a retry and never learned as a capability lesson.
        return TIMED_OUT if (timed_out or code == "AK-MODEL-TIMEOUT") else PAUSED
    if status in (STOPPED, CANCELLED, INTERRUPTED):
        return status
    if status in ("queued", "starting"):
        return QUEUED
    if status == "running":
        return RUNNING
    if status == "verifying":
        return VERIFYING
    return QUEUED


def derive_state(task: dict) -> str:
    """The task's lifecycle state, derived from legacy fields when no explicit one was written.

    ``accepted``/``rejected`` flags win (they are the manager's final decisions). Otherwise the
    legacy ``status`` decides, so a record written before this module maps exactly the way the
    rest of AgentKit already reads it.
    """
    if not isinstance(task, dict):
        return QUEUED
    if task.get("rejected"):
        return REJECTED
    if task.get("accepted"):
        return ACCEPTED
    status = str(task.get("status") or "")
    explicit = task.get("state")
    if explicit in STATES:
        # A record the machine wrote is authoritative: it can deliberately diverge from the
        # legacy ``status`` (for example status=paused, state=timed_out).
        return explicit
    if status in ("queued", "starting"):
        return QUEUED
    if status in ("running", "verifying", "paused", "stopped", "cancelled", "interrupted"):
        if status == "paused" and (explicit == TIMED_OUT or str(task.get("error_code")) == "AK-MODEL-TIMEOUT"):
            return TIMED_OUT
        return status
    if status in ("failed", "done"):
        if status == "done" and explicit in (PASSED, NEEDS_REVIEW, FAILED, TIMED_OUT, INFRA_FAILED):
            return explicit
        if status == "failed" and explicit in (FAILED, TIMED_OUT, INFRA_FAILED):
            return explicit
        return classify(status, task.get("verdict"), str(task.get("error_code") or ""),
                        timed_out=task.get("timed_out") is True, stopped=task.get("stopped"))
    if explicit in STATES:
        return explicit
    return QUEUED


def verified_state(task: dict) -> Optional[str]:
    """The state the *verifier* reached, or ``None`` when no verdict was recorded.

    ``pass`` -> passed, ``needs_review`` -> needs_review; ``fail``/``invalid`` map through the
    error code so a timed-out or infrastructure failure is not confused with a capability one.
    """
    if not isinstance(task, dict):
        return None
    verdict = str(task.get("verdict") or "")
    if verdict in _VERIFIED_FROM_VERDICT:
        return _VERIFIED_FROM_VERDICT[verdict]
    if verdict in ("fail", "invalid"):
        code = str(task.get("error_code") or "")
        if code == "AK-MODEL-TIMEOUT" or task.get("timed_out") is True:
            return TIMED_OUT
        if code in INFRA_CODES:
            return INFRA_FAILED
        return FAILED
    return None


# The public name the brief uses.
state_of = derive_state

# An explicit ``frm`` exists for legacy verdict records. It may point at a *narrower* source
# than the derived lifecycle state (so a task still reads as failed, never as pass), but it may
# never invent authority: a rejected/terminal record stays rejected/terminal, and a state that
# can be accepted cannot be substituted for one that cannot.
_ACCEPT_CAPABLE = frozenset({PASSED, NEEDS_REVIEW})
_FRM_LOCKED = frozenset({ACCEPTED, REJECTED, FAILED, TIMED_OUT, INFRA_FAILED})


def _resolve_frm(task: dict, derived: str, frm: Optional[str]) -> str:
    """Validate an explicit source state; return the source the transition may use."""
    if frm not in STATES:
        return derived
    if frm == derived:
        return frm
    if derived in _FRM_LOCKED:
        raise AKError(
            f"frm cannot override a {derived} task with {frm}",
            "a terminal or rejected state is authoritative; fix the record instead of widening it",
            "agentkit task status ID",
            data={"derived": derived, "frm": frm}, code="AK-TASK-STATE")
    verified = verified_state(task)
    if verified is not None and frm == verified:
        # The legacy case the argument exists for: status=paused/stopped but a verifier wrote a
        # definitive verdict. That verdict is narrower evidence than the lifecycle status.
        return frm
    if frm in _ACCEPT_CAPABLE and derived not in _ACCEPT_CAPABLE:
        raise AKError(
            f"frm cannot widen {derived} to {frm}",
            "an explicit source state may only narrow an unverified task, never make it acceptable",
            "agentkit task status ID",
            data={"derived": derived, "frm": frm}, code="AK-TASK-STATE")
    if verified in _ACCEPT_CAPABLE and frm in _ACCEPT_CAPABLE and frm != verified:
        raise AKError(
            f"frm {frm} contradicts the recorded verdict state {verified}",
            "a recorded verdict is authoritative; an explicit source must not change it",
            "agentkit task status ID",
            data={"derived": derived, "frm": frm, "verified": verified}, code="AK-TASK-STATE")
    return frm


def allowed_actors(from_state: str, to_state: str) -> frozenset:
    """Actors allowed for one edge (empty set when there is no such transition)."""
    return TRANSITIONS.get((from_state, to_state), frozenset())


def check(t_from: str, to: str, actor: str) -> None:
    """Raise ``AK-TASK-STATE`` unless ``actor`` may move ``t_from`` to ``to``."""
    if actor not in ACTORS:
        raise AKError(f"unknown transition actor '{actor}'",
                      f"actors are {', '.join(ACTORS)}", "agentkit task status ID",
                      data={"from": t_from, "to": to, "actor": actor}, code="AK-TASK-STATE")
    allowed = allowed_actors(t_from, to)
    if not allowed or actor not in allowed:
        who = ", ".join(sorted(allowed)) or "nobody"
        raise AKError(
            f"illegal task transition: {t_from} -> {to} as {actor}",
            f"allowed actors for this edge: {who}",
            "agentkit task status ID",
            data={"from": t_from, "to": to, "actor": actor, "allowed": sorted(allowed)},
            code="AK-TASK-STATE",
        )


def transition(task: dict, to: str, actor: str, *, reason: str = "", now: Optional[float] = None,
               frm: Optional[str] = None) -> dict:
    """Validate one transition and append its event to the task record.

    Mutates ``task`` in place (``state`` plus one ``state_events`` entry) and returns the
    entry ``{from, to, actor, ts, reason}``. ``frm`` names the source state explicitly (for a
    legacy record carrying a verdict); otherwise :func:`derive_state` decides. It may only
    narrow the source, never override a terminal/rejected state or invent an acceptable state.
    A same-state call is an idempotent no-op (it is not an edge and records nothing); every
    other move goes through the closed table and an illegal one raises before the record
    changes. Persisting is the caller's job.
    """
    if not isinstance(task, dict):
        raise AKError("task record must be a mapping", "internal state machine misuse",
                      "agentkit task status ID", code="AK-TASK-STATE")
    if to not in STATES:
        raise AKError(f"unknown task state '{to}'", f"states: {', '.join(STATES)}",
                      "agentkit task status ID", data={"to": to}, code="AK-TASK-STATE")
    derived = derive_state(task)
    src = _resolve_frm(task, derived, frm)
    stamp = round(now if now is not None else time.time(), 3)
    if src == to:
        return {"from": src, "to": to, "actor": actor, "ts": stamp, "reason": str(reason or "")[:300]}
    check(src, to, actor)
    entry = {"from": src, "to": to, "actor": actor, "ts": stamp, "reason": str(reason or "")[:300]}
    task["state"] = to
    log = task.get("state_events")
    if not isinstance(log, list):
        log = []
    log.append(entry)
    task["state_events"] = log[-100:]
    return entry
