# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP6 slice 2: task groups -- schema, persistence and scheduling.

A group is a small DAG of subtasks dispatched as ordinary AgentKit tasks (same brief,
worktree and independent-verification machinery as ``agentkit task create``). This module
holds the three pieces the brief separates:

* **schema + validator** -- ``group.json`` is decoded, normalised and checked with named
  ``AK-GROUP-*`` errors. Dependencies are single-parent in 0.3.0: ``after`` stays a list,
  but a length above one is rejected. Paths that overlap between write subtasks which
  *could* run at the same time gain a scheduling dependency edge with reason
  ``paths-overlap``; the definition file records the schedule that is actually run.
* **persistence** -- ``$AGENTKIT_HOME/groups/<id>/`` (default ``~/.agentkit/groups/<id>/``,
  ``AGENTKIT_HOME`` overrides, which is how tests isolate it) keeps ``group.json``
  (definition), ``state.json`` (atomic write), ``events.jsonl`` (append-only) and
  ``handovers/`` (per-subtask report copies). Everything needed to resume scheduling is on
  disk; a corrupt ``state.json`` produces a named error carrying the path, never a crash
  loop.
* **scheduler** -- ``next_actions(state, task_records, envelope)`` is a pure decision
  function (no I/O, no clock): it reports dispatch / block / accept / terminal decisions and
  the runtime status each subtask has now. The executor below it is thin: it calls the
  existing ``tasks.create`` path, records task ids in state, accepts a verified pass and
  copies completion reports into ``handovers/``.

Slice 3 (dispatch seam): a child dispatched after an ACCEPTED parent carries the parent's
seven-field handover through :mod:`agentkit.dispatch` on the task record
(``dispatch_context``), so it reaches the pack's budgeted resume zone -- not the goal text and
never a must-inject zone.

Gating rules (owner-approved fusion decisions, 2026-12-11):

* a subtask dispatches only when its parent is ACCEPTED -- the independent verifier's clean
  ``pass`` and the manager's acceptance, never merely process exit. A ``needs_review`` verdict
  is NOT auto-accepted: it becomes the ``awaiting_decision`` manager state, and only an explicit
  ``task accept --force`` (recorded as ``suspicious_override`` on the group) may accept it;
* concurrency is ``min(group max_parallel, joint fit of the resource envelope)``; write and
  readonly workers share the post-reserve memory, so the scheduler allocates them jointly
  (``isolation.envelope``'s own per-pool counts are unchanged -- it reports each pool alone);
* a parent that failed, was rejected, or ended without acceptance makes its descendants
  ``blocked``; partial success is a first-class terminal state (``partial``);
* the group token budget is checked at dispatch boundaries only; a running subtask is never
  killed by it;
* FIFO among ready subtasks (definition order), no fairness scheduler. Racing is deferred
  past 0.3.0, so there is no best-of-n and no verifier voting here.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Optional

from .config import group_settings
from .core import AKError, Ctx, Result, atomic_write, file_lock
from .redact import redact

MAX_SUBTASKS = 8
# Slice 4: four presets. A preset is DATA, not a new engine -- the role changes the allowed
# posture, the output shape and the allocation family (write or readonly); dispatch, scheduling,
# verification and acceptance machinery stay exactly the ones write subtasks already use.
PRESETS = {
    "write": {
        "role": "write", "family": "write", "output": "diff + seven-field handover",
        "posture": [], "goal_hint": "",
    },
    "readonly": {
        "role": "readonly", "family": "readonly", "output": "report (no diff)",
        "posture": ["read", "search", "ls", "glob", "repo_map"],
        "goal_hint": "Investigate as asked and report facts with path:line. Change nothing.",
    },
    "explore": {
        "role": "explore", "family": "readonly", "output": "evidence pack",
        "posture": ["read", "search", "ls", "glob", "repo_map"],
        "goal_hint": "Locate the code and record verifiable facts only -- each finding is a path:line "
                     "plus one-line claim. Change nothing.",
    },
    "review": {
        "role": "review", "family": "readonly", "output": "pre-screen verdict + findings (never acceptance)",
        "posture": ["read", "search", "ls", "glob"],
        "goal_hint": "Pre-screen the parent branch's diff against the acceptance checks and report findings "
                     "as path:line. This is advisory: it never accepts or rejects; the independent verifier and "
                     "the manager decide. Change nothing.",
    },
}
KINDS = tuple(PRESETS)
READONLY_KINDS = frozenset(k for k, p in PRESETS.items() if p["family"] == "readonly")
_ID_RE = re.compile(r"^g[0-9a-f]{6,12}$")
_SUB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
TERMINAL_SUB = {"accepted", "failed", "blocked", "cancelled"}
ACTIVE_TASK = {"queued", "starting", "running", "verifying"}
RESUMABLE_TASK = {"paused", "interrupted", "stopped"}
STATUS_CHARS = 1500 * 4  # a full eight-subtask status must stay under 1500 tokens


# ---------------------------------------------------------------- paths + atomic files


def home() -> Path:
    """Manager home for group state: ``$AGENTKIT_HOME`` or ``~/.agentkit`` (tests override)."""
    return Path(os.path.expanduser(os.environ.get("AGENTKIT_HOME") or "~/.agentkit"))


def groups_dir(base: Optional[Path] = None) -> Path:
    return Path(base) / "groups" if base else home() / "groups"


def group_dir(gid: str, base: Optional[Path] = None) -> Path:
    if not isinstance(gid, str) or not _ID_RE.match(gid):
        raise AKError(f"invalid group id '{str(gid)[:40]}'", "ids look like g1a2b3c", "agentkit group status",
                      code="AK-GROUP")
    return groups_dir(base) / gid


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _event(gdir: Path, event: str, **extra) -> None:
    """Append one redacted event line; logging never breaks the group."""
    try:
        gdir.mkdir(parents=True, exist_ok=True)
        rec = {"at": _now(), "event": event, **{k: v for k, v in extra.items() if v is not None}}
        with open(gdir / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(redact(rec), ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def load_definition(path: str | Path) -> dict:
    """Read group.json from disk; JSON and readability problems are named group errors."""
    p = Path(os.path.expanduser(os.fspath(path)))
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as e:
        raise AKError(f"cannot read group file: {p}", str(e), "agentkit group create --file group.json",
                      code="AK-GROUP-SCHEMA") from None
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise AKError(f"group file is not valid JSON: {p}", str(e)[:200], "fix the JSON and retry",
                      code="AK-GROUP-SCHEMA") from None
    return data


# ---------------------------------------------------------------- schema + validator


def _fail(code: str, what: str, why: str = "", next_: Optional[str] = None) -> AKError:
    return AKError(what, why, next_ or "agentkit manual group create", code=code)


def _sub_str(sub: dict, key: str, code: str, *, required: bool = False) -> str:
    value = sub.get(key)
    if value is None:
        if required:
            raise _fail(code, f"subtask {sub.get('id')!r} needs '{key}'")
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise _fail(code, f"subtask {sub.get('id')!r}: '{key}' must be a non-empty string")
    return value.strip()


def _sub_list(sub: dict, key: str, code: str, limit: int = 32) -> list:
    value = sub.get(key, [])
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise _fail(code, f"subtask {sub.get('id')!r}: '{key}' must be a list of non-empty strings")
    if len(value) > limit:
        raise _fail(code, f"subtask {sub.get('id')!r}: '{key}' has {len(value)} entries (max {limit})")
    return list(dict.fromkeys(x.strip() for x in value))


def _static_prefix(glob: str) -> str:
    """Text before the first wildcard, with any partial filename segment dropped."""
    cut = min((glob.find(ch) for ch in "*?[" if ch in glob), default=len(glob))
    head = glob[:cut]
    if cut < len(glob) and head and not head.endswith("/"):
        head = head.rsplit("/", 1)[0]
    return head.rstrip("/")


def paths_overlap(a: str, b: str) -> bool:
    """Do two path globs possibly touch the same files? Conservative on purpose."""
    pa, pb = a.rstrip("/") or ".", b.rstrip("/") or "."
    if pa == pb:
        return True
    try:
        if fnmatch.fnmatch(pa, pb) or fnmatch.fnmatch(pb, pa):
            return True
    except re.error:  # pragma: no cover - fnmatch translate is not expected to raise
        pass
    sa, sb = _static_prefix(pa), _static_prefix(pb)
    if not sa or not sb:
        # A pattern with no fixed prefix (e.g. '**/*.py') could touch anything.
        return True
    if sa == sb:
        return True
    return sa.startswith(sb + "/") or sb.startswith(sa + "/")


def _check_budget(raw, count: int, settings: dict) -> dict:
    budget = raw if isinstance(raw, dict) else {}
    max_tasks = budget.get("max_tasks", MAX_SUBTASKS)
    max_parallel = budget.get("max_parallel", settings["max_parallel"])
    token_budget = budget.get("token_budget", 0)
    for name, value, code in (("max_tasks", max_tasks, "AK-GROUP-SIZE"),
                              ("max_parallel", max_parallel, "AK-GROUP-BUDGET"),
                              ("token_budget", token_budget, "AK-GROUP-BUDGET")):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise _fail(code, f"budget.{name} must be a non-negative integer")
    if max_tasks > MAX_SUBTASKS:
        raise _fail("AK-GROUP-SIZE", f"budget.max_tasks is {max_tasks}; at most {MAX_SUBTASKS} subtasks per group")
    if max_tasks < count:
        raise _fail("AK-GROUP-BUDGET", f"budget.max_tasks is {max_tasks} but the group declares {count} subtasks")
    if not 1 <= max_parallel <= MAX_SUBTASKS:
        raise _fail("AK-GROUP-BUDGET", f"budget.max_parallel must be 1..{MAX_SUBTASKS}, got {max_parallel}")
    return {"max_tasks": max_tasks, "max_parallel": max_parallel, "token_budget": token_budget}


def validate(spec: dict, settings: Optional[dict] = None) -> tuple[dict, list]:
    """Normalise a group definition. Returns (normalised, warnings); raises named AK-GROUP-*."""
    settings = dict(group_settings({})) if settings is None else settings
    if not isinstance(spec, dict):
        raise _fail("AK-GROUP-SCHEMA", "a group must be a JSON object")
    title = spec.get("title")
    if not isinstance(title, str) or not title.strip():
        raise _fail("AK-GROUP-SCHEMA", "the group needs a non-empty 'title'")
    raw_subs = spec.get("subtasks")
    if not isinstance(raw_subs, list):
        raise _fail("AK-GROUP-SCHEMA", "'subtasks' must be a list")
    if not raw_subs or len(raw_subs) > MAX_SUBTASKS:
        raise _fail("AK-GROUP-SIZE", f"a group has 1..{MAX_SUBTASKS} subtasks, got {len(raw_subs)}")
    warnings: list = []
    subtasks: dict = {}
    for raw in raw_subs:
        if not isinstance(raw, dict):
            raise _fail("AK-GROUP-SCHEMA", "every subtask must be an object")
        sid = raw.get("id")
        if not isinstance(sid, str) or not _SUB_RE.match(sid):
            raise _fail("AK-GROUP-SCHEMA", f"bad subtask id {sid!r} (letters, digits, '_', '-', '.', up to 32)")
        if sid in subtasks:
            raise _fail("AK-GROUP-DUPLICATE", f"duplicate subtask id '{sid}'")
        kind = raw.get("kind", "write")
        if kind not in KINDS:
            raise _fail("AK-GROUP-SCHEMA", f"subtask '{sid}': kind must be one of {', '.join(KINDS)}")
        goal = _sub_str(raw, "goal", "AK-GROUP-SCHEMA")
        brief_ref = _sub_str(raw, "brief_ref", "AK-GROUP-SCHEMA")
        # A write subtask must say what to do. A readonly-family PRESET may omit both: its role
        # template becomes the goal (slice 4), which is the point of a preset -- but supplying
        # both is still contradictory and refused.
        if bool(goal) and bool(brief_ref):
            raise _fail("AK-GROUP-SCHEMA",
                        f"subtask '{sid}' declares both 'goal' and 'brief_ref'; use exactly one")
        if kind not in READONLY_KINDS and bool(goal) == bool(brief_ref):
            raise _fail("AK-GROUP-SCHEMA",
                        f"subtask '{sid}' needs exactly one of 'goal' or 'brief_ref'")
        after = _sub_list(raw, "after", "AK-GROUP-SCHEMA")
        if len(after) > 1:
            raise _fail("AK-GROUP-FANIN",
                        f"subtask '{sid}' declares {len(after)} parents; 0.3.0 allows a single parent",
                        "split the join into a subtask that waits on one branch, or restructure the group")
        paths = _sub_list(raw, "paths", "AK-GROUP-SCHEMA")
        checks = _sub_list(raw, "checks", "AK-GROUP-SCHEMA")
        if kind == "write" and not paths:
            warnings.append({"code": "AK-GROUP-PATHS", "subtask": sid,
                             "why": "a write subtask declares no paths: overlap detection cannot protect siblings"})
        if kind in READONLY_KINDS and kind != "readonly" and not after:
            warnings.append({"code": "AK-GROUP-PRESET", "subtask": sid,
                             "why": f"a {kind} helper with no parent scans the whole repository; "
                                    "declare 'after' to scope it (or leave it and expect a broad survey)"})
        subtasks[sid] = {
            "id": sid, "title": _sub_str(raw, "title", "AK-GROUP-SCHEMA") or sid, "kind": kind,
            "role": PRESETS[kind]["role"], "family": PRESETS[kind]["family"],
            "output": _sub_str(raw, "output", "AK-GROUP-SCHEMA") or PRESETS[kind]["output"],
            "posture": _sub_list(raw, "posture", "AK-GROUP-SCHEMA") or list(PRESETS[kind]["posture"]),
            "after": after, "paths": paths, "checks": checks, "goal": goal, "brief_ref": brief_ref,
            "model": _sub_str(raw, "model", "AK-GROUP-SCHEMA"),
            "supplier_alias": _sub_str(raw, "supplier_alias", "AK-GROUP-SCHEMA"),
        }
    for sid, sub in subtasks.items():
        for parent in sub["after"]:
            if parent == sid:
                raise _fail("AK-GROUP-CYCLE", f"subtask '{sid}' depends on itself")
            if parent not in subtasks:
                raise _fail("AK-GROUP-PARENT", f"subtask '{sid}' depends on unknown subtask '{parent}'",
                            "declare it in 'subtasks' or fix the id")
        if sub["role"] == "review":
            parent = sub["after"][0] if sub["after"] else None
            if parent is None:
                raise _fail("AK-GROUP-REVIEW", f"review subtask '{sid}' has no parent",
                            "a review pre-screens one write subtask's branch: declare 'after'")
            if subtasks[parent]["family"] != "write":
                raise _fail("AK-GROUP-REVIEW",
                            f"review subtask '{sid}' follows '{parent}' (kind {subtasks[parent]['role']}); "
                            "a review's parent must be a write subtask",
                            "point 'after' at the write subtask whose branch this review pre-screens")
    for sid in _review_per_branch(subtasks):
        raise _fail("AK-GROUP-REVIEW", f"subtask '{sid}' is a second review on the same branch",
                    "at most one review per branch (same parent chain) in 0.3.0; merge the two reviews into one")
    order = _topo(subtasks)
    budget = _check_budget(spec.get("budget"), len(subtasks), settings)
    out = {"title": title.strip(), "budget": budget, "subtasks": {sid: subtasks[sid] for sid in order}}
    if "integration_checks" in spec:
        # Queue item 4: optional group-level integration acceptance. Absent = unchanged behaviour.
        ichecks = _sub_list({"id": "(group)", "integration_checks": spec["integration_checks"]},
                            "integration_checks", "AK-GROUP-SCHEMA")
        if ichecks:
            out["integration_checks"] = ichecks
    return out, warnings


def _parents(subtasks: dict) -> dict:
    return {sid: list(sub["after"]) for sid, sub in subtasks.items()}


def _review_per_branch(subtasks: dict) -> list:
    """Sids of reviews beyond the first on the same branch. A branch is one write subtask's
    worktree, so two reviews whose ``after`` names the same write subtask are two reviews of one
    branch. Deterministic: definition (topological) order decides which one is the first."""
    seen, dupes = set(), []
    for sid, sub in subtasks.items():
        if sub.get("role") != "review" or not sub.get("after"):
            continue
        key = sub["after"][0]
        if key in seen:
            dupes.append(sid)
        seen.add(key)
    return dupes


def _family(sub: dict) -> str:
    """The allocation family of a subtask: ``write`` or ``readonly`` (all helper presets)."""
    return PRESETS.get(sub.get("kind") or "", PRESETS["write"])["family"]


def _topo(subtasks: dict) -> list:
    """Deterministic topological order, parents before children, ties in definition order."""
    parents = _parents(subtasks)
    remaining = list(subtasks)
    order, seen = [], set()
    while remaining:
        ready = [sid for sid in remaining if all(p in seen for p in parents[sid])]
        if not ready:  # nothing can go next: only a cycle remains
            loop = [sid for sid in remaining if all(p in remaining for p in parents[sid])]
            raise _fail("AK-GROUP-CYCLE", f"dependency cycle among {', '.join(loop) or remaining}",
                        "break the loop: dependencies must form a DAG")
        for sid in ready:
            seen.add(sid)
            order.append(sid)
        remaining = [sid for sid in remaining if sid not in seen]
    return order


def auto_serialize(subtasks: dict, *, allow_overlap: bool = False) -> tuple[dict, list]:
    """Add an edge between concurrent write subtasks whose paths overlap (never silently).

    Two subtasks "could run concurrently" when neither is an ancestor of the other. The
    later one (definition order) is made to wait for the earlier one; the edge is recorded
    with reason ``paths-overlap``. ``allow_overlap`` keeps the schedule as authored.
    """
    if allow_overlap:
        return {sid: dict(sub) for sid, sub in subtasks.items()}, []
    out = {sid: {**sub, "after": list(sub["after"])} for sid, sub in subtasks.items()}
    edges = []
    order = list(out)
    for i, later in enumerate(order):
        for earlier in order[:i]:
            a, b = out[earlier], out[later]
            if a["kind"] != "write" or b["kind"] != "write":
                continue
            if earlier in _ancestors(out, later) or later in _ancestors(out, earlier):
                continue
            if not a["paths"] or not b["paths"]:
                continue
            hit = sorted({(pa, pb) for pa in a["paths"] for pb in b["paths"] if paths_overlap(pa, pb)})
            if not hit:
                continue
            out[later]["after"].append(earlier)
            edges.append({"after": earlier, "before": later, "reason": "paths-overlap",
                          "paths": sorted({x for pair in hit for x in pair})})
    _topo(out)  # the added edges must still be acyclic
    return out, edges


def _ancestors(subtasks: dict, sid: str) -> set:
    out, stack = set(), list(subtasks[sid]["after"])
    while stack:
        parent = stack.pop()
        if parent not in out:
            out.add(parent)
            stack.extend(subtasks[parent]["after"])
    return out


# ---------------------------------------------------------------- state files


def _state_path(gdir: Path) -> Path:
    return gdir / "state.json"


def new_state(gid: str, definition: dict, subtasks: dict, edges: list, warnings: list) -> dict:
    return {
        "version": 1, "id": gid, "title": definition["title"], "created": _now(), "updated": _now(),
        "status": "pending", "budget": dict(definition["budget"]),
        "subtasks": {sid: {**sub, "status": "pending", "task_id": None, "attempts": 0,
                           "verdict": None, "reason": None, "handover": None, "tokens": 0, "ended": None}
                     for sid, sub in subtasks.items()},
        "order": list(subtasks), "auto_serialized": edges, "warnings": warnings,
    }


def save_state(gdir: Path, state: dict) -> None:
    state["updated"] = _now()
    atomic_write(_state_path(gdir), json.dumps(redact(state), ensure_ascii=False, indent=1).encode("utf-8"))


def load_state(gid: str, base: Optional[Path] = None) -> dict:
    """Read state.json. A missing group or a partial file is a named error with its path."""
    gdir = group_dir(gid, base)
    p = _state_path(gdir)
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise AKError(f"unknown group '{gid}'", f"no state at {p}", "agentkit group list", code="AK-GROUP") from None
    except OSError as e:
        raise AKError(f"cannot read group state: {p}", str(e), "agentkit group status", code="AK-GROUP-STATE") from None
    try:
        state = json.loads(raw)
    except ValueError as e:
        raise AKError(f"group state is corrupt: {p}", f"{p}: {str(e)[:140]}; scheduling cannot resume from it",
                      f"inspect {p} and restore it, or re-create the group", code="AK-GROUP-STATE") from None
    if not isinstance(state, dict) or not isinstance(state.get("subtasks"), dict) or "budget" not in state:
        raise AKError(f"group state is incomplete: {p}", "state.json lacks subtasks/budget",
                      f"inspect {p} and restore it, or re-create the group", code="AK-GROUP-STATE")
    return state


def locked(gdir: Path):
    gdir.mkdir(parents=True, exist_ok=True)
    return file_lock(gdir / ".lock")


def list_groups(base: Optional[Path] = None) -> list:
    d = groups_dir(base)
    if not d.is_dir():
        return []
    out = []
    for child in sorted(d.iterdir()):
        if not child.is_dir() or not _ID_RE.match(child.name):
            continue
        try:
            state = json.loads((child / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out.append({"id": child.name, "status": "corrupt"})
            continue
        counts = _counts({sid: s.get("status", "pending") for sid, s in (state.get("subtasks") or {}).items()})
        out.append({"id": child.name, "title": state.get("title", ""), "status": state.get("status", "pending"),
                    "subtasks": len(state.get("subtasks") or {}), "counts": counts,
                    "updated": state.get("updated")})
    return out


def _counts(statuses: dict) -> dict:
    out: dict = {}
    for status in statuses.values():
        out[status] = out.get(status, 0) + 1
    return out


def _new_gid(base: Optional[Path]) -> str:
    while True:
        gid = "g" + secrets.token_hex(3)
        if not group_dir(gid, base).exists():
            return gid


# ---------------------------------------------------------------- scheduler (pure)


def _accepted(record: dict) -> bool:
    """A subtask is ACCEPTED only by the verifier's verdict plus the manager's acceptance.

    ``tasks.decide`` records ``accepted``; a plain ``done`` task that was never accepted
    (its verdict failed, nobody called accept, or the process only exited) does not open the
    gate. This is the brief's "accepted, not merely finished" rule made concrete.

    A ``needs_review`` verdict with ``accepted`` set can only come from a *manager* force-accept
    (``task accept --force``), never from the group scheduler -- the scheduler accepts clean
    passes only (S1). ``suspicious_override`` is surfaced on the group record."""
    return bool(record.get("accepted")) and record.get("verdict") in ("pass", "needs_review")


def _needs_manager(record: dict) -> bool:
    """S1: a verified task the GROUP must not accept on its own (see ``_status_of``)."""
    return bool(record.get("verdict") == "needs_review" and not record.get("accepted")
                and not record.get("rejected"))


def _task_tokens(record: dict) -> int:
    try:
        return max(0, int(record.get("tokens") or 0))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- slice 5, item 4: reserve budget


def subtask_weight(sub: dict, settings: dict) -> float:
    """The allocation weight of one subtask (owner-approved 0.5 / 1.0 / 1.5 defaults).

    A readonly-family helper (explore/review/readonly) weighs ``weight_explore``; a write subtask
    weighs ``weight_write``, or ``weight_multifile`` when it pins more than ``weight_multifile_paths``
    paths. All four numbers are configurable defaults, never hard-coded."""
    if _family(sub) == "readonly":
        return float(settings["weight_explore"])
    paths = [p for p in sub.get("paths") or [] if str(p).strip()]
    if len(paths) > int(settings["weight_multifile_paths"]):
        return float(settings["weight_multifile"])
    return float(settings["weight_write"])


def budget_shape(state: dict, settings: dict) -> dict:
    """The group's reserve split and per-subtask caps, computed from the budget and weights.

    ``budget.token_budget`` (0 = unlimited) splits into a RESERVE share (``budget_reserve_pct``)
    that restart caps draw from and a NON-RESERVE pool distributed to subtasks by weight. Returns
    ``{token_budget, reserve, pool, weights: {sid: w}, caps: {sid: n}, alarm_at}``. With no token
    budget there is nothing to split: ``pool``/``reserve`` are 0 and ``caps``/``alarm`` are None,
    so a group without a budget behaves exactly as before."""
    budget = state.get("budget") or {}
    total = int(budget.get("token_budget") or 0)
    weights = {sid: subtask_weight(sub, settings) for sid, sub in state["subtasks"].items()}
    if total <= 0:
        return {"token_budget": 0, "reserve": 0, "pool": 0, "weights": weights,
                "caps": {}, "alarm_at": None}
    reserve = int(round(total * float(settings["budget_reserve_pct"]) / 100.0))
    reserve = max(0, min(reserve, total))
    pool = total - reserve
    share = sum(weights.values())
    caps = ({sid: int(pool * w / share) for sid, w in weights.items()} if share > 0 else {})
    return {"token_budget": total, "reserve": reserve, "pool": pool, "weights": weights,
            "caps": caps, "alarm_at": int(round(total * float(settings["budget_alarm_pct"]) / 100.0))}


def _measured_usage(sid: str, records: dict, gdir: Optional[Path]) -> Optional[dict]:
    """The WP0 usage block for one subtask, from the task record or the group's report copy.

    ``tasks.load`` reads ``task.json``, where usage never lives: verify writes it to
    ``report.json``, and the group copies the accepted report into ``handovers/<sid>.json``.
    So the record is checked first (cheap, tests use it) and the group's own accepted copy is
    the fallback -- the exact report the group accepted, still there if the task dir was cleaned.
    """
    rec = records.get(sid) if isinstance(records.get(sid), dict) else None
    usage = (rec or {}).get("usage")
    if isinstance(usage, dict):
        return usage
    if gdir is None:
        return None
    try:
        rep = json.loads((Path(gdir) / "handovers" / f"{sid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    usage = rep.get("usage") if isinstance(rep, dict) else None
    if isinstance(usage, dict):
        return usage
    hand = rep.get("handover") if isinstance(rep, dict) else None
    return hand.get("usage") if isinstance(hand, dict) and isinstance(hand.get("usage"), dict) else None


def _reclaim(state: dict, records: dict, settings: dict, gdir: Optional[Path] = None) -> dict:
    """Return MEASURED underspend to the reserve when an accepted subtask used less than its cap.

    WP0 is the only measured source (``report["usage"]`` written by verify). An unmeasured
    subtask reclaims NOTHING and says so -- an unmeasured number is never estimated into the
    reserve. Reclaim happens once per subtask (``reclaimed`` recorded); a second call is a no-op.
    """
    shape = budget_shape(state, settings)
    if not shape.get("pool"):
        return {"reclaimed": 0, "unmeasured": [], "reclaims": []}
    total_reclaimed, unmeasured, reclaims = 0, [], []
    for sid, sub in state["subtasks"].items():
        if sub.get("reclaimed") or sub.get("status") != "accepted":
            continue
        cap = int(shape["caps"].get(sid) or 0)
        if cap <= 0:
            continue
        usage = _measured_usage(sid, records, gdir)
        if not isinstance(usage, dict) or usage.get("source") != "gateway":
            unmeasured.append(sid)
            sub["reclaimed"] = {"amount": 0, "source": "unmeasured",
                                "why": (usage or {}).get("reason") if isinstance(usage, dict)
                                else "no measured usage on the task record"}
            continue
        used = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
        amount = max(0, cap - used)
        sub["reclaimed"] = {"amount": amount, "source": "gateway", "cap": cap, "used": used}
        total_reclaimed += amount
        reclaims.append({"subtask": sid, "amount": amount, "cap": cap, "used": used})
    if total_reclaimed:
        state["reserve_reclaimed"] = int(state.get("reserve_reclaimed") or 0) + total_reclaimed
    return {"reclaimed": total_reclaimed, "unmeasured": unmeasured, "reclaims": reclaims}


def _status_of(record: Optional[dict], blocked: bool) -> str:
    """The runtime status one subtask has now, derived from the task record alone."""
    if blocked:
        return "blocked"
    if record is None:
        return "pending"
    status = record.get("status")
    if status in ACTIVE_TASK:
        return "running"
    if status in RESUMABLE_TASK:
        return status  # paused / interrupted / stopped still hold the gate; task resume continues it
    if status == "cancelled":
        return "cancelled"
    if status != "done":
        return "failed"
    if _accepted(record):
        return "accepted"
    if record.get("rejected"):
        return "failed"           # a manager rejection is a terminal non-success for the group
    if _needs_manager(record):
        # S1: the verifier flagged this. The scheduler may not force-accept it; a manager must
        # decide (accept --force, or reject). This state gates descendants like awaiting_accept.
        return "awaiting_decision"
    if record.get("verdict") == "pass":
        return "awaiting_accept"   # the verifier passed; only the manager's accept opens the gate
    return "failed"                # done, but the verifier's verdict was not a pass


def _joint_budget(envelope: dict, settings: dict, running_write: int, running_readonly: int) -> dict:
    """Remaining shared capacity after the workers already running (memory and CPU both count).

    ``isolation.envelope`` measures each pool against the whole post-reserve capacity on its
    own (on this box: write 2 and readonly 2, as if all four fit), so a scheduler that trusted
    both numbers would overcommit. Here the two pools draw from one budget and every dispatch
    decrements the same counters, so ``write + readonly`` never exceeds what the host fits."""
    mem = max(0, int(envelope.get("available_mib") or 0))
    cpus = envelope.get("host_cpus")
    mem -= running_write * int(settings["write_worker_mib"]) + running_readonly * int(settings["readonly_mib"])
    cpu_free = None
    if isinstance(cpus, (int, float)) and cpus > 0:
        cpu_free = float(cpus) - (running_write * float(settings["write_worker_cpus"])
                                  + running_readonly * float(settings["readonly_cpus"]))
    return {"mem": max(0, mem), "cpu": None if cpu_free is None else max(0.0, cpu_free)}


def _fits(budget: dict, kind: str, settings: dict) -> bool:
    mem = int(settings["write_worker_mib"] if kind == "write" else settings["readonly_mib"])
    cpu = float(settings["write_worker_cpus"] if kind == "write" else settings["readonly_cpus"])
    if budget["mem"] < mem:
        return False
    return budget["cpu"] is None or budget["cpu"] >= cpu


def _take(budget: dict, kind: str, settings: dict) -> None:
    budget["mem"] -= int(settings["write_worker_mib"] if kind == "write" else settings["readonly_mib"])
    if budget["cpu"] is not None:
        budget["cpu"] -= float(settings["write_worker_cpus"] if kind == "write" else settings["readonly_cpus"])


def _free_slots(envelope: dict, settings: dict, running_write: int, running_readonly: int, cap: int) -> dict:
    """A joint preview: what fits now across both pools, never double-counting one host's memory.

    One pooled budget is filled greedily (readonly first, they are cheaper and usually the ones
    a group waits on), and both counts are reported so a reviewer can see the trade."""
    room = _joint_budget(envelope, settings, running_write, running_readonly)
    out = {"readonly": 0, "write": 0}
    while out["readonly"] < cap and _fits(room, "readonly", settings):
        _take(room, "readonly", settings)
        out["readonly"] += 1
    while out["write"] < cap and _fits(room, "write", settings):
        _take(room, "write", settings)
        out["write"] += 1
    return out


def next_actions(state: dict, task_records: dict, envelope: dict, settings: Optional[dict] = None,
                 alias_state: Optional[dict] = None) -> dict:
    """The pure scheduling decision: what to dispatch, accept, block or conclude. No I/O, no clock.

    ``task_records`` maps subtask id -> its task record (or None). ``envelope`` is
    ``isolation.envelope(...)``. ``alias_state`` is ``alias_report(...)`` when a supplier alias
    registry is configured: zero healthy aliases holds EVERY new dispatch with a recorded reason
    (running subtasks finish). Inputs are never mutated; the returned dict is fresh.
    """
    s = dict(group_settings({})) if settings is None else settings
    subs = state["subtasks"]
    order = [sid for sid in (state.get("order") or []) if sid in subs] or list(subs)
    if not order:  # a hand-edited or half-created group: nothing can ever run, so it is not live
        return {"group": state.get("id"), "status": "failed", "terminal": True, "subtasks": {},
                "actions": [], "pending": [],
                "budget": {"token_budget": 0, "tokens_used": 0, "spent": False,
                           "reserve": 0, "pool": 0, "alarm_at": None, "alarmed": False},
                "slots": {"cap": 1, "running_write": 0, "running_readonly": 0,
                          "free_write": 0, "free_readonly": 0}}
    records = task_records or {}
    guards = envelope.get("limits", {}).get("max_parallel", s["max_parallel"])
    cap = max(1, min(int(state["budget"].get("max_parallel", s["max_parallel"])), int(guards)))

    status = {sid: _status_of(records.get(sid), blocked=False) for sid in order}
    # A subtask that already ended without a task (a dispatch that failed, a readonly violation)
    # must not be retried: its own stored terminal status outranks what the task record alone
    # implies. That includes the manager-gated states -- a refused readonly helper's record can
    # still read pass-and-unaccepted, and without this it would be re-offered every round.
    for sid in order:
        stored = subs[sid].get("status")
        if stored in TERMINAL_SUB and status[sid] in ("pending", "dispatching", "awaiting_accept",
                                                      "awaiting_decision"):
            status[sid] = stored
    blocked = set()
    for sid in order:  # descendants of a failed / rejected / cancelled subtask are blocked
        if any(status.get(a) in ("failed", "cancelled", "blocked") for a in subs[sid]["after"]):
            blocked.add(sid)
    for sid in blocked:
        status[sid] = "blocked"

    running = [sid for sid in order if status[sid] == "running"]
    running_w = sum(1 for sid in running if _family(subs[sid]) == "write")
    running_r = len(running) - running_w
    free_total = max(0, cap - len(running))
    # FIFO dispatch against both caps: the group cap and the shared memory/CPU budget. Only the
    # shared budget is decremented per dispatch (it counts memory AND cpu exactly); `slots` is
    # the read-only preview of what fits now and is reported, not enforced.
    shared = _joint_budget(envelope, s, running_w, running_r)

    used_tokens = sum(_task_tokens(records.get(sid) or {}) for sid in order)
    token_budget = int(state["budget"].get("token_budget") or 0)
    # Item 4: the pool a NEW dispatch may draw from is the non-reserve share; a subtask also
    # stops at its own weighted cap (``shape.caps``). Unbudgeted groups keep the old exact rule.
    shape = budget_shape(state, s)
    pool = int(shape["pool"])
    caps = shape["caps"]
    spent = token_budget > 0 and used_tokens >= token_budget
    pool_spent = bool(token_budget and pool and used_tokens >= pool)
    per_cap = {sid: int(caps.get(sid) or 0) for sid in order}
    used_by = {sid: _task_tokens(records.get(sid) or {}) for sid in order}

    actions, pending, held, manager = [], [], [], []
    for sid in order:
        if status[sid] in TERMINAL_SUB or status[sid] in ("running", "paused", "interrupted", "stopped", "blocked"):
            if status[sid] == "blocked":
                actions.append({"action": "block", "subtask": sid,
                                "by": [a for a in subs[sid]["after"]
                                       if status.get(a) in ("failed", "cancelled", "blocked")]})
            continue
        if status[sid] == "awaiting_accept":
            # S1: the scheduler accepts a CLEAN pass only. ``awaiting_decision`` (needs_review)
            # is deliberately absent here: it is reported for a manager to decide.
            actions.append({"action": "accept", "subtask": sid, "task": (records.get(sid) or {}).get("id")})
            continue
        if status[sid] == "awaiting_decision":
            manager.append({"subtask": sid, "task": (records.get(sid) or {}).get("id"),
                            "why": "the verifier returned needs_review; a manager must accept --force or reject it",
                            "flags": [f.get("flag") for f in (records.get(sid) or {}).get("suspicious") or []
                                      if isinstance(f, dict)][:5]})
            continue
        if not all(status.get(a) == "accepted" for a in subs[sid]["after"]):
            pending.append(sid)
            continue
        kind = _family(subs[sid])
        if alias_state is not None and alias_state.get("mode") == "hold":
            # Slice 5: zero healthy aliases -> hold new dispatch (never spin against 503s).
            # Running subtasks finish normally; the reason is recorded on every held subtask.
            held.append({"subtask": sid, "why": alias_state.get("reason") or "no healthy supplier alias"})
            continue
        # Item 4: a budgeted subtask also stops at its own weighted cap (``per_cap``); an
        # unbudgeted group has no caps, so the slice-2 boundary rule is unchanged.
        over_cap = bool(per_cap.get(sid)) and used_by.get(sid, 0) >= per_cap[sid]
        if spent or pool_spent or over_cap or free_total <= 0 or not _fits(shared, kind, s):
            continue
        _take(shared, kind, s)
        actions.append({"action": "dispatch", "subtask": sid})
        free_total -= 1
        status[sid] = "dispatching"

    terminal = all(status[sid] in TERMINAL_SUB for sid in order)
    if terminal:
        ok = [sid for sid in order if status[sid] == "accepted"]
        group_status = "done" if len(ok) == len(order) else "failed" if not ok else "partial"
    elif running or any(a["action"] == "dispatch" for a in actions):
        group_status = "running"
    elif any(status[sid] == "awaiting_accept" for sid in order):
        group_status = "waiting"        # nothing is running, but the gate needs an accept
    elif manager:
        group_status = "needs_decision"  # S1: a needs_review subtask waits for a manager decision
    elif held:
        group_status = "held"           # readiness is there, but no healthy alias: wait, never spin
    else:
        group_status = "blocked" if any(status[sid] == "blocked" for sid in order) else "waiting"

    # The reported slots describe the state AFTER this round's dispatches: ask the same joint
    # question once more with everything that is (or is about to be) running.
    running_after_w = sum(1 for sid in order if status[sid] in ("running", "dispatching")
                          and _family(subs[sid]) == "write")
    running_after_r = sum(1 for sid in order if status[sid] in ("running", "dispatching")
                          and _family(subs[sid]) == "readonly")
    slots = _free_slots(envelope, s, running_after_w, running_after_r, cap)
    detail = {}
    for sid in order:
        rec = records.get(sid) or {}
        detail[sid] = {
            "status": status[sid], "kind": subs[sid]["kind"],
            "task": rec.get("id") or subs[sid].get("task_id"), "verdict": rec.get("verdict"),
            "tokens": _task_tokens(rec),
        }
        if subs[sid].get("suspicious_override"):
            detail[sid]["suspicious_override"] = subs[sid]["suspicious_override"]
        if status[sid] == "awaiting_decision":
            detail[sid]["suspicious"] = [f for f in rec.get("suspicious") or [] if isinstance(f, dict)][:5]
    return {"group": state.get("id"), "status": group_status, "terminal": terminal,
            "subtasks": detail, "actions": actions, "pending": pending, "held": held,
            "manager": manager,
            "budget": {"token_budget": token_budget, "tokens_used": used_tokens, "spent": bool(spent),
                       "reserve": int(shape["reserve"]), "pool": pool,
                       "alarm_at": shape["alarm_at"],
                       "alarmed": bool(shape["alarm_at"]) and used_tokens >= shape["alarm_at"]},
            "slots": {"cap": cap, "running_write": running_w, "running_readonly": running_r,
                      "free_write": slots["write"], "free_readonly": slots["readonly"]}}


# ---------------------------------------------------------------- executor (thin)


def task_records(state: dict, root: Path) -> dict:
    """Load every dispatched subtask's task record from disk; a missing task loads as None."""
    from . import tasks

    out = {}
    for sid, sub in state["subtasks"].items():
        tid = sub.get("task_id")
        if not tid:
            out[sid] = None
            continue
        try:
            out[sid] = tasks.load(root, tid)
        except AKError:
            out[sid] = {"id": tid, "status": "interrupted"}
    return out


def envelope_for(cfg: dict) -> dict:
    from . import isolation

    return isolation.envelope(isolation.host_mem_mib(), isolation.host_cpus(), (cfg or {}).get("groups"))


def _parent_report(root: Path, records: dict, parent: Optional[str]) -> Optional[dict]:
    from . import tasks

    if not parent:
        return None
    tid = (records.get(parent) or {}).get("id")
    if not tid:
        return None
    rp = tasks.tpath(root, tid) / "report.json"
    try:
        return json.loads(rp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _parent_handover(root: Path, records: dict, parent: Optional[str], gdir: Path, *,
                     with_diff: bool = False) -> Optional[dict]:
    """The parent's seven-field handover, read from disk (never re-derived here).

    The verifier writes it under ``report.json["handover"]`` (``tasks.verify_task``). The group's
    own ``gdir/handovers/<sid>.json`` copy is preferred when present: it is the exact report the
    group accepted, even if the task directory was cleaned afterwards. A parent whose report
    lacks one (e.g. accepted from survey text only) contributes nothing rather than an invention.

    Slice 4: a ``review`` preset's parent is a write subtask, and the review branch has a diff the
    pre-screen must see. With ``with_diff`` (review children only) that diff -- the parent's
    ``diff/<sid>.diff`` copy, else the tree diff of the parent's worktree -- is appended as an
    extra field; the renderer prints it verbatim and capped, never inventing one. A write child
    gets the slice-3 handover unchanged."""
    from . import dispatch as D

    if not parent:
        return None
    h = D.read_handover(gdir / "handovers" / f"{parent}.json")
    if not h:
        rep = _parent_report(root, records, parent)
        h = rep.get("handover") if isinstance(rep, dict) else None
        h = h if isinstance(h, dict) and D.read_handover({"handover": h}) else None
    if h is None:
        return None
    if not with_diff:
        return h
    diff = _parent_diff(root, records, parent, gdir)
    return {**h, "diff": diff} if diff else h


DIFF_CHARS = 40000


def _parent_diff(root: Path, records: dict, parent: str, gdir: Path) -> str:
    """The parent write branch's diff for a review pre-screen, or "" when none is available.

    The group copy (``diff/<sid>.diff``, written when that subtask was ACCEPTED) is preferred, so
    the review still sees the exact diff after a task directory or worktree was cleaned;
    otherwise the parent's worktree is diffed at its base. Nothing is invented: no copy and no
    readable worktree yields "" and the review says so."""
    from . import tasks

    p = gdir / "diff" / f"{parent}.diff"
    try:
        return p.read_text(encoding="utf-8")[:DIFF_CHARS]
    except (OSError, UnicodeDecodeError):
        pass
    tid = (records.get(parent) or {}).get("id")
    if not tid:
        return ""
    try:
        t = tasks.load(root, tid)
    except AKError:
        return ""
    return _worktree_diff(root / str(t.get("worktree") or ""), str(t.get("base") or ""))


def _worktree_diff(wt: Path, base: str) -> str:
    import subprocess

    if not base or not wt.is_dir():
        return ""
    try:
        from .tasks import git_invocation

        argv, genv = git_invocation(wt, "diff", "--no-ext-diff", base, "--")  # P0-A: trusted on a task worktree
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=60, env=genv)
    except (OSError, subprocess.SubprocessError, AKError):
        return ""
    return (r.stdout or "")[:DIFF_CHARS] if r.returncode == 0 else ""


def _store_diff(state: dict, sid: str, root: Path, gdir: Path) -> None:
    """Keep an accepted write subtask's diff for a later review pre-screen (once, if non-empty)."""
    from . import tasks

    sub = state["subtasks"][sid]
    if sub.get("kind") != "write" or sub.get("diff_file") or not sub.get("task_id"):
        return
    try:
        t = tasks.load(root, sub["task_id"])
    except AKError:
        return
    diff = _worktree_diff(root / str(t.get("worktree") or ""), str(t.get("base") or ""))
    if not diff:
        return
    d = gdir / "diff"
    d.mkdir(parents=True, exist_ok=True)
    atomic_write(d / f"{sid}.diff", diff.encode("utf-8"))
    sub["diff_file"] = f"diff/{sid}.diff"


def _goal_for(sub: dict, root: Path) -> str:
    """The subtask goal: its own goal (or brief reference), then -- for a preset with neither --
    the role template. The parent's report is CONTEXT (slice 3): it rides the resume zone through
    :mod:`agentkit.dispatch`, so the goal stays the goal and is never extended by it."""
    if sub.get("goal"):
        return sub["goal"]
    if sub.get("brief_ref"):
        return f"Follow the brief in {sub['brief_ref']}."
    return sub.get("goal_override") or PRESETS.get(sub.get("kind") or "", PRESETS["write"])["goal_hint"]


def _evidence_pack(sub: dict, sid: str, root: Path, gdir: Path) -> Optional[dict]:
    """This subtask's own evidence pack, if it wrote one (explore preset output, slice 4).

    The explore worker's deliverable is its report; the group copies it into
    ``gdir/handovers/<sid>.json`` when the subtask ends. A report carrying ``evidence_pack`` is
    normalised by :mod:`agentkit.evidence`; only a non-empty one is offered to a child, so an
    explore that found nothing changes nothing downstream. The report path is checked first
    because a task directory can be cleaned; the group's accepted copy is the fallback."""
    from . import evidence as E
    from . import tasks

    raw = None
    tid = sub.get("task_id")
    if tid:
        try:
            raw = json.loads((tasks.tpath(root, tid) / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
    if not isinstance(raw, dict):
        try:
            raw = json.loads((gdir / "handovers" / f"{sid}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if isinstance(raw, dict) and isinstance(raw.get("handover"), dict):
        raw = raw["handover"]
    cand = raw.get("evidence_pack") if isinstance(raw, dict) else None
    pack = E.normalize(cand, source=sid) if isinstance(cand, dict) else None
    return pack if pack and pack.get("findings") else None


def _dispatch(ctx: Ctx, state: dict, sid: str, records: dict, gdir: Path) -> dict:
    """Create one task through the existing ``tasks.create`` path; the group only records its id.

    Slice 3: the parent's accepted handover (when there is one) is prepared by the dispatch seam
    and carried on the task record as ``dispatch_context`` -- the pack's budgeted resume zone,
    never the goal text and never a must-inject zone. The estimate is stored beside it (labelled
    ``chars/4``) so WP0's later measurement can be reconciled, never backfilled.

    Slice 4: evidence routing. A fresh pack from an EXPLORE preset's accepted task (the chain is
    analyse -> explore -> child) is also handed to the seam, which renders it into the same
    budgeted resume zone -- fresh only; a stale pack is refused and recorded. Declared explore
    subtasks only: auto-insertion is slice 5. A readonly preset gets no allow list, and its
    record states honestly that the posture is instruction-only in 0.3.0 (``enforced: false``)
    while the real backstop is the post-hoc diff refusal at accept."""
    from . import dispatch as D
    from . import tasks
    from .cli import build_parser

    if not (ctx.root / ".agentkit").is_dir():
        # Group state lives under $AGENTKIT_HOME, but workers are real tasks whose worktrees live
        # in a git repo with .agentkit state; name that instead of failing once per subtask.
        raise AKError(f"not a git repository: {ctx.root}", "group state is under the manager home, but "
                      "subtasks are real tasks with worktrees in the repository",
                      "run agentkit group create from the repository root (--root DIR)", code="AK-TASK-NOGIT")
    settings = group_settings(ctx.config)
    sub = state["subtasks"][sid]
    parent = sub["after"][0] if sub["after"] else None
    handover = _parent_handover(ctx.root, records, parent, gdir, with_diff=sub.get("role") == "review")
    goal = _goal_for(sub, ctx.root)
    argv = ["task", "create", goal, "--fresh"]
    if sub.get("brief_ref"):
        argv += ["--doc", sub["brief_ref"]]
    for c in sub.get("checks") or []:
        argv += ["--check", c]
    if _family(sub) == "write":
        for p in sub.get("paths") or []:
            argv += ["--allow", p]
    if sub.get("model"):
        argv += ["--model", sub["model"]]
    alias = sub.get("assigned_alias") or sub.get("supplier_alias")
    if alias:
        argv += ["--model", alias]
    args = build_parser().parse_args(argv)
    packs, stale = _routed_evidence(state, sid, ctx.root, gdir, settings)
    scratch, scratch_stale = _scratchpad_for(state, sid, goal, ctx.root, gdir, settings)
    # One pipeline (owner 2026-12-15): a group member is a single task plus routing inputs. It
    # calls the SAME ``prepare_single`` a single dispatch does; the only differences are what a
    # group can supply -- the parent handover, routed evidence, the shared scratchpad, a restart
    # snapshot, the supplier alias and required fields -- and the fact that a group already has
    # fresh/stale packs routed for it, so the explore pre-read is not needed here (``pre_read``).
    prepared = D.prepare_single(
        ctx.root, ctx.config, goal=goal, declared_paths=sub.get("paths") or [],
        evidence_packs=packs, scratchpad=scratch,
        upstream_handovers=[(parent, handover)] if handover else [],
        retry_snapshot=sub.get("restart_snapshot") if sub.get("restarts_used") else None,
        role=sub.get("role") or "write", task_id=sid, attempt=int(sub.get("attempts") or 0) + 1,
        pinned_channel=sub.get("model") or "", supplier_alias=alias or "",
        hard_token_cap=int(settings["handover_tokens"]),
        evidence_cap=int(settings["evidence_tokens"]),
        scratchpad_cap=int(settings["scratchpad_tokens"]),
        required=("commands_run", "checks") if handover else (), pre_read=False)
    pack = prepared["pack"]
    stale = list(stale) + list(prepared["stale"])
    applied = {}
    if pack["text"]:
        applied = {"dispatch_context": pack["text"],
                   "dispatch_estimate": D.estimate_record(pack)}
    # Same structural facts a single dispatch records: the role (the brake only presses a write
    # worker) and the files-first must-zone line. A group write child gets both, exactly like a
    # single task; they are not group-only behaviour.
    applied["dispatch_role"] = prepared["role"]
    if prepared["role"] == "write":
        applied["dispatch_first_edit"] = True
    out = tasks.create(ctx, args, **applied)
    sub["task_id"] = out["id"]
    sub["attempts"] = int(sub.get("attempts") or 0) + 1
    if pack.get("evidence") or stale:
        sub["evidence"] = {"routed": [e["source"] for e in pack.get("evidence") or []],
                           "stale": [s["source"] for s in stale],
                           "tokens": sum(int(e.get("tokens") or 0) for e in pack.get("evidence") or []),
                           "cap": int(settings["evidence_tokens"])}
    if pack.get("scratchpad") or scratch_stale:
        # Batch 1 (B): what the pad fed this dispatch (size only) and what it refused as stale.
        sub["scratchpad"] = {"fed": bool(pack.get("scratchpad")),
                             "findings": int((pack.get("scratchpad") or {}).get("findings") or 0),
                             "tokens": int((pack.get("scratchpad") or {}).get("tokens") or 0),
                             "cap": int(settings["scratchpad_tokens"]),
                             "stale": len(scratch_stale) or None}
    if pack["handovers"] or pack["dropped_items"] or pack.get("evidence") or pack.get("scratchpad"):
        sub["dispatch"] = {**D.estimate_record(pack, task_id=out["id"]), "dropped": pack["dropped_items"][:8]}
    if _family(sub) == "readonly":
        # HONEST record, same rule as the isolation tiers: 0.3.0 does not pin a helper's worktree,
        # so the posture is instruction-only and ``enforced`` is False whatever the host tier is.
        # The configured sandbox mode is named (no probe on this path; doctor probes), and the
        # backstop that IS real is the post-hoc diff refusal at accept.
        from . import sandbox
        sub["readonly"] = {"enforced": False, "posture": list(sub.get("posture") or []),
                           "sandbox_mode": sandbox.mode(ctx.config),
                           "backstop": "a diff is refused at accept (readonly_violation)",
                           "note": "posture is instruction-only in 0.3.0; not pinned at the process level"}
    _event(gdir, "dispatched", subtask=sid, task=out["id"], attempt=sub["attempts"],
           handover=parent if handover else None,
           context_tokens=pack["input_tokens_estimate"] if pack["text"] else None,
           evidence=[e["source"] for e in pack.get("evidence") or []] or None)
    return out


def _scratchpad_for(state: dict, sid: str, goal: str, root: Path, gdir: Path, settings: dict) -> tuple:
    """Batch 1 (B): the fresh, relevant slice of the group scratchpad a dispatch may receive.

    Selected by path overlap then the existing evidence ranker (``scratchpad.select``); stale
    entries are refused at read time and returned separately so ``_dispatch`` records why they
    were not fed. ``[groups] scratchpad_tokens = 0`` reads nothing (byte-identical)."""
    from . import scratchpad as S

    cap = int(settings["scratchpad_tokens"])
    if cap <= 0:
        return None, []
    sub = state["subtasks"][sid]
    pack, stale = S.select(gdir, root, goal, sub.get("paths") or [], cap=cap)
    if stale:
        _event(gdir, "scratchpad_stale", subtask=sid, refused=len(stale),
               files=sorted({s["file"] for s in stale})[:6])
    return pack, stale


def _absorb_scratchpad(state: dict, sid: str, root: Path, gdir: Path, settings: dict) -> Optional[dict]:
    """Batch 1 (B): take this ACCEPTED subtask's findings into the group scratchpad.

    Only called from the accept branch of ``step`` -- a running, rejected or failed subtask never
    contributes. Sources, in order: an explore/review preset's evidence pack (its exact
    ``{file, line, claim}`` facts), else the accepted report's advisory ``findings`` list (a
    review's notes), else nothing. ``scratchpad_tokens = 0`` touches nothing."""
    from . import scratchpad as S

    cap = int(settings["scratchpad_tokens"])
    if cap <= 0:
        return None
    rows: list = []
    pack = _evidence_pack(state["subtasks"][sid], sid, root, gdir)
    if pack:
        rows = list(pack.get("findings") or [])
    if not rows:
        try:
            raw = json.loads((gdir / "handovers" / f"{sid}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        hand = raw.get("handover") if isinstance(raw, dict) and isinstance(raw.get("handover"), dict) else raw
        notes = hand.get("findings") if isinstance(hand, dict) else None
        if isinstance(notes, list):
            from . import evidence as E

            rows, _dropped = E.normalize_findings(notes)
    if not rows:
        return None
    # Step 3: the subtask's task is the origin of these findings. This absorb runs only in the
    # ACCEPT branch (its task was just accepted through decide), so the entries are authored by
    # that acceptance and born promoted; the origin task is kept so a later human reversal can
    # revoke them. The trust gate in ``scratchpad.select`` still refuses any provisional or
    # revoked entry, whoever wrote it.
    origin = (state["subtasks"][sid].get("task_id") or "").strip() or None
    res = S.absorb(gdir, rows, cap=cap, root=root, source=sid,
                   origin_task=origin, origin_actor="system", ctx=root,
                   reason=f"accepted subtask {sid}")
    if res.get("added") or res.get("evicted"):
        state["subtasks"][sid]["scratchpad"] = {**res, "cap": cap}
        _event(gdir, "scratchpad_absorbed", subtask=sid, added=res.get("added"),
               entries=res.get("entries"), tokens=res.get("tokens"))
    return res


def _routed_evidence(state: dict, sid: str, root: Path, gdir: Path, settings: dict) -> tuple:
    """Evidence packs a subtask may receive: fresh only, from its EXPLORE ancestor chain.

    Declared routing only (slice 4). The pack's source must be an ACCEPTED explore subtask on this
    subtask's single-parent chain (grandparent included), and the pack must still be fresh under
    :func:`evidence.is_stale`; a stale pack is returned separately so the caller records why it was
    not routed. Returns ``(packs_for_seam, stale_records)``."""
    from . import evidence as E

    chain, cur = [], state["subtasks"][sid].get("after") or []
    subs = state["subtasks"]
    while cur:
        p = cur[0]
        if p not in subs:
            break
        chain.append(p)
        cur = subs[p].get("after") or []
    packs, stale = [], []
    for pid in chain:
        p = subs[pid]
        if p.get("role") != "explore" or p.get("status") != "accepted":
            continue
        pack = _evidence_pack(p, pid, root, gdir)
        if not pack:
            continue
        is_stale, _why = E.is_stale(pack, root)
        if is_stale:
            stale.append({"source": pid, "reason": "stale"})
            continue
        packs.append(pack)
    return packs, stale


# ---------------------------------------------------------------- slice 5: suppliers + restarts


def alias_report(cfg: dict) -> dict:
    """Health of the configured supplier aliases, labelled MEASURED or DECLARED (never invented).

    ``[groups] supplier_aliases`` is a list of gateway model ids. When ``[usage]`` is enabled and
    points at the gateway ledger, each alias's recent success ratio is MEASURED from it
    (``usage.alias_health``); otherwise -- and for any alias with too few measured rows -- it is
    DECLARED healthy and the record says so. Returns ``{"aliases": [...], "healthy": [...],
    "source": "measured"|"declared"|"mixed", "mode": "spread"|"pin"|"none"}``:
    ``spread`` needs >=2 healthy aliases, ``pin`` exactly 1, ``none`` zero (hold new dispatch)."""
    from . import usage as U
    from .config import usage_settings

    settings = group_settings(cfg)
    names = list(settings.get("supplier_aliases") or [])
    if not names:
        # No registry: each subtask keeps its own declared alias (the pre-slice-5 path). This is
        # not "zero healthy" -- there is simply nothing to spread over.
        return {"aliases": [], "healthy": [], "source": "declared", "mode": "none",
                "reason": "no [groups] supplier_aliases configured; each subtask pins its own alias"}
    uc = usage_settings(cfg)
    if uc.get("enabled") and uc.get("gateway_db"):
        rows = U.alias_health(uc["gateway_db"], names, window_s=int(settings["alias_window_s"]),
                              min_requests=int(settings["alias_min_requests"]),
                              min_success=float(settings["alias_min_success"]))
    else:
        rows = [{"alias": n, "healthy": True, "source": "declared", "requests": 0,
                 "why": "no gateway ledger ([usage] disabled); declared healthy"} for n in names]
    healthy = [r["alias"] for r in rows if r.get("healthy")]
    kinds = {r["source"] for r in rows}
    # A registry with ZERO healthy aliases HOLDS new dispatch (owner rule: never spin against
    # 503s). "none" is reserved for "no registry configured", which is the pre-slice-5 path.
    if not healthy:
        mode = "hold"
    elif len(healthy) == 1:
        mode = "pin"
    else:
        mode = "spread"
    return {"aliases": rows, "healthy": healthy,
            "source": kinds.pop() if len(kinds) == 1 else "mixed", "mode": mode,
            "reason": "no healthy supplier alias; new dispatch is held (running subtasks finish)"
                      if mode == "hold" else f"{len(healthy)} healthy alias(es): {mode}"}


def assign_alias(report: dict, index: int) -> dict:
    """Which alias one new dispatch gets. Pure: ``report`` is ``alias_report``'s output.

    >=2 healthy -> round-robin over them by ``index`` (the subtask's position in the group order,
    so the assignment is deterministic and replayable); exactly 1 -> pin it; 0 -> hold
    (``{"alias": None, "hold": True, ...}``, never a dispatch against an unhealthy set)."""
    healthy = list((report or {}).get("healthy") or [])
    if len(healthy) >= 2:
        return {"alias": healthy[int(index) % len(healthy)], "healthy": len(healthy),
                "source": "spread", "hold": False}
    if len(healthy) == 1:
        return {"alias": healthy[0], "healthy": 1, "source": "pin", "hold": False}
    return {"alias": None, "healthy": 0, "source": "hold", "hold": True,
            "reason": (report or {}).get("reason") or "no healthy supplier alias; new dispatch is held"}


def _apply_aliases(state: dict, cfg: dict) -> dict:
    """Record each not-yet-dispatched subtask's alias assignment on the group state.

    Done once, before the first dispatch round, from the CURRENT health report: the assignment is
    part of the schedule (recorded in state and group.json is never rewritten for it), so a
    restart replays it instead of re-rolling. A subtask that declares its own ``supplier_alias``
    keeps it -- the officer and the scheduler never reassign a declared choice. Returns the report
    so the caller can record why a hold happened."""
    report = alias_report(cfg)
    if not report.get("aliases"):
        # No registry: leave every subtask exactly as the pre-slice-5 path (no new state).
        return report
    order = [s for s in (state.get("order") or []) if s in state["subtasks"]]
    spread_i = 0
    for sid in order:
        sub = state["subtasks"][sid]
        if sub.get("supplier_alias") and not sub.get("alias_assigned"):
            continue  # declared: pin it, never reassign
        assigned = sub.get("alias_assigned") or {}
        # A HELD assignment is not final: when the report recovers, the subtask is eligible again.
        # A real assignment (``assigned_alias``) is part of the schedule and is never re-rolled.
        if sub.get("assigned_alias") or (assigned and not assigned.get("hold")):
            spread_i += 1
            continue
        pick = assign_alias(report, spread_i)
        spread_i += 1
        sub["alias_assigned"] = {"alias": pick["alias"], "source": pick["source"],
                                 "healthy": pick["healthy"], "report_source": report["source"]}
        if pick["alias"]:
            sub["assigned_alias"] = pick["alias"]
        elif pick.get("hold"):
            sub["alias_assigned"]["hold"] = True
            sub["alias_assigned"]["why"] = pick["reason"]
    return report


def restart_requests(state: dict) -> list:
    """Subtask ids with an unconsumed RESTART_REQUESTED entry (pure read, stable order).

    The duty officer never relaunches a raw command: after a hard stop it writes
    ``RESTART_REQUESTED`` (job, attempt+1, reason) into the group state, and the scheduler side
    consumes it through the normal dispatch seam -- a fresh attempt, a new cap from reserve."""
    return [sid for sid, sub in (state.get("subtasks") or {}).items()
            if isinstance(sub.get("restart_requested"), dict)
            and not sub["restart_requested"].get("consumed")]


def request_restart(state: dict, sid: str, *, reason: str = "", settings: Optional[dict] = None) -> dict:
    """Write a RESTART_REQUESTED entry for one subtask (the officer's only restart channel).

    Shape (documented in duty/officer-brief.md): ``{"requested_by": "officer", "attempt": n+1,
    "reason": "...", "cap": k, "consumed": false}``. ``cap`` defaults to ``[groups] restart_cap``
    (drawn from reserve); a subtask cannot exceed it."""
    s = dict(group_settings({})) if settings is None else settings
    sub = state["subtasks"][sid]
    entry = {"requested_by": "officer", "attempt": int(sub.get("attempts") or 0) + 1,
             "reason": str(reason or "no progress")[:200],
             "cap": int(s["restart_cap"]), "consumed": False}
    sub["restart_requested"] = entry
    return entry


def consume_restart(state: dict, sid: str, settings: Optional[dict] = None,
                    root: Optional[Path] = None) -> dict:
    """Consume one RESTART_REQUESTED at a dispatch boundary (scheduler side).

    Under the cap: clears the dead attempt's task id and status so the next round re-dispatches
    through the seam (``attempts + 1``), counts the restart. At/over the cap: the subtask is
    marked failed with a named reason -- never a silent relaunch, never an endless cap. Returns
    the applied record; mutates ``state`` only.

    Batch 1 (A): when ``root`` is given, the dead attempt's retry snapshot is carried onto the
    subtask (``restart_snapshot``) BEFORE its task id is cleared, so the next dispatch through the
    seam is fed where the previous attempt got to -- the same fact base a resumed task gets. A
    missing snapshot (cap 0, cleaned task dir, or nothing factual) leaves the record untouched."""
    s = dict(group_settings({})) if settings is None else settings
    sub = state["subtasks"][sid]
    req = sub.get("restart_requested") if isinstance(sub.get("restart_requested"), dict) else None
    if req is None or req.get("consumed"):
        return {"subtask": sid, "applied": False, "why": "no pending restart request"}
    req["consumed"] = True
    cap = int(req.get("cap", s["restart_cap"]))
    used = int(sub.get("restarts_used") or 0)
    if used >= cap:
        sub.update(status="failed", ended=sub.get("ended") or _now(),
                   reason=f"AK-GROUP-RESTART: restart cap reached ({used}/{cap})")
        return {"subtask": sid, "applied": False, "why": f"restart cap reached ({used}/{cap})",
                "status": "failed"}
    sub["restarts_used"] = used + 1
    if root is not None:
        snap = _attempt_snapshot(sub, root)
        if snap:
            sub["restart_snapshot"] = snap
    # Drop the dead attempt so next_actions sees a fresh pending subtask. The parent chain and
    # the recorded alias assignment stay untouched: a restart replays the schedule, not rerolls it.
    sub.update(status="pending", task_id=None, ended=None, verdict=None,
               reason=f"redispatch after restart {used + 1}/{cap}")
    return {"subtask": sid, "applied": True, "restart": used + 1, "cap": cap,
            "attempt": req.get("attempt"), "reason": req.get("reason")}


def _attempt_snapshot(sub: dict, root: Path) -> Optional[dict]:
    """The compact retry snapshot of a subtask's dead attempt, or None (batch 1, feature A).

    Reads the stored ``snapshot.json`` of the attempt being restarted; when the task dir never
    wrote one (its worker died before the segment boundary), it builds one from the task record
    that still exists on disk. Never a model call; a task dir that is gone yields None."""
    from . import snapshot as S, tasks

    tid = sub.get("task_id")
    if not tid:
        return None
    try:
        d = tasks.tpath(root, tid)
    except AKError:
        return None
    snap = S.read(d)
    if snap:
        return {"text": snap["text"], "tokens": int(snap.get("tokens") or 0), "cap": snap.get("cap")}
    try:
        t = tasks.load(root, tid)
    except AKError:
        return None
    from .config import task_settings

    cap = int(task_settings({})["snapshot_tokens"])
    if cap <= 0:
        return None
    wt = root / t["worktree"] if t.get("worktree") else None
    snap = S.build(t, worktree=wt if wt and wt.is_dir() else None, max_tokens=cap)
    if not snap.get("text"):
        return None
    return {"text": snap["text"], "tokens": int(snap.get("tokens") or 0), "cap": cap}


def _store_handover(state: dict, sid: str, root: Path, gdir: Path) -> Optional[dict]:
    """Copy a finished subtask's completion report into handovers/ (slice 2's deliverable)."""
    from . import tasks

    tid = state["subtasks"][sid].get("task_id")
    if not tid:
        return None
    rp = tasks.tpath(root, tid) / "report.json"
    if not rp.exists():
        return None
    try:
        rep = json.loads(rp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    hd = gdir / "handovers"
    hd.mkdir(parents=True, exist_ok=True)
    atomic_write(hd / f"{sid}.json", json.dumps(redact(rep), ensure_ascii=False, indent=1).encode("utf-8"))
    return rep


def _settled(state: dict, decision: dict, records: Optional[dict] = None) -> dict:
    """Fold a subtask's own terminal state into this round's decision view (never the group's).

    A subtask that already finished -- including one whose dispatch failed this round -- keeps
    its outcome even when the fresh decision cannot derive it (no task record, no report)."""
    out = {**decision, "subtasks": {sid: dict(detail) for sid, detail in decision["subtasks"].items()}}
    records = records or {}
    for sid, sub in state["subtasks"].items():
        if sub.get("status") in TERMINAL_SUB and out["subtasks"].get(sid, {}).get("status") in ("pending", "dispatching"):
            out["subtasks"][sid]["status"] = sub["status"]
        flags = sub.get("suspicious_override")
        if flags is None and sub.get("task_id") and (records.get(sid) or {}).get("suspicious_override"):
            # S1: a restart may have accepted this subtask before the group copied the override;
            # read it from the task record once and mirror it onto the group record.
            flags = (records.get(sid) or {}).get("suspicious_override")
            sub["suspicious_override"] = flags
        if flags and out["subtasks"].get(sid, {}).get("status") == "accepted":
            # A manager force-accept of a needs_review subtask is surfaced on the group status;
            # it is never hidden behind a bare "accepted".
            out["subtasks"][sid]["suspicious_override"] = flags
    if all(d["status"] in TERMINAL_SUB for d in out["subtasks"].values()):
        ok = [sid for sid, d in out["subtasks"].items() if d["status"] == "accepted"]
        out["terminal"] = True
        out["status"] = "done" if len(ok) == len(out["subtasks"]) else "failed" if not ok else "partial"
    return out


def _record(state: dict, sid: str, detail: dict) -> None:
    sub = state["subtasks"][sid]
    sub["verdict"] = detail.get("verdict")
    sub["tokens"] = detail.get("tokens") or 0
    override = detail.get("suspicious_override")
    if override:
        # S1: never keep a force-accept quiet -- it is persisted on the subtask and in the events.
        if sub.get("suspicious_override") != override:
            state.setdefault("_events", []).append(("suspicious_override", sid, "accepted"))
        sub["suspicious_override"] = override
    status = detail["status"]
    if status in TERMINAL_SUB:
        if sub.get("status") != status:
            sub["ended"] = sub.get("ended") or _now()
            kind = "subtask_blocked" if status == "blocked" else "subtask_finished"
            state.setdefault("_events", []).append((kind, sid, status))
        sub["status"] = status
    elif status == "running":
        sub["status"] = "running"
    elif status in ("paused", "interrupted", "stopped"):
        sub["status"] = status
    elif status == "awaiting_decision":
        # S1: a manager decision state, surfaced and persisted like the accept gate.
        sub["status"] = status
    if status == "awaiting_decision":
        sub["decision_required"] = {"why": "verifier verdict needs_review",
                                    "flags": [f.get("flag") for f in detail.get("suspicious") or []
                                              if isinstance(f, dict)][:5]}
    else:
        sub.pop("decision_required", None)


def step(ctx: Ctx, gid: str, *, base: Optional[Path] = None, executor: bool = True) -> dict:
    """Advance the group by at most one scheduling round and persist the result.

    ``executor=False`` computes the decision only (status/tests): no task is created and
    nothing is accepted. The group's own state (id statuses, handovers, counters) is still
    kept current from the task records on disk, so a status call after any interruption
    reads the same picture.
    """
    from . import tasks

    gdir = group_dir(gid, base)
    with locked(gdir):
        state = load_state(gid, base)
        settings = group_settings(ctx.config)
        applied, failed_sids = [], set()
        # Slice 5: consume RESTART_REQUESTED entries first -- the officer never relaunches a raw
        # command, it asks the scheduler to re-prepare through the seam with a fresh attempt.
        for sid in restart_requests(state):
            res = consume_restart(state, sid, settings, root=ctx.root)
            applied.append({"action": "restart", **res})
            _event(gdir, "restart_consumed", subtask=sid, applied=res.get("applied"),
                   attempt=res.get("attempt"), why=res.get("why"))
        alias_state = _apply_aliases(state, ctx.config)
        records = task_records(state, ctx.root)
        decision = next_actions(state, records, envelope_for(ctx.config), settings,
                                alias_state=alias_state if alias_state.get("aliases") else None)
        for action in decision["actions"]:
            sid = action["subtask"]
            if action["action"] == "dispatch" and executor:
                try:
                    out = _dispatch(ctx, state, sid, records, gdir)
                    state["subtasks"][sid]["status"] = "running"
                    # Persist the task id the moment it exists: a wait killed mid-round must not
                    # leave a live task whose id only lived in memory.
                    save_state(gdir, state)
                    applied.append({"action": "dispatched", "subtask": sid, "task": out["id"]})
                except AKError as e:
                    sub = state["subtasks"][sid]
                    sub.update(status="failed", reason=f"{e.code}: {e.what}"[:300], ended=_now())
                    failed_sids.add(sid)
                    save_state(gdir, state)
                    _event(gdir, "dispatch_failed", subtask=sid, error_code=e.code)
                    applied.append({"action": "dispatch_failed", "subtask": sid, "code": e.code})
            elif action["action"] == "accept" and executor and action.get("task"):
                if readonly_flag(state["subtasks"][sid]):
                    violation = enforce_readonly(ctx.root, action["task"])
                    if violation:
                        state["subtasks"][sid].update(status="failed", reason=violation, ended=_now())
                        failed_sids.add(sid)
                        save_state(gdir, state)
                        _event(gdir, "readonly_violation", subtask=sid, task=action["task"])
                        applied.append({"action": "readonly_violation", "subtask": sid})
                        continue
                try:
                    # S1: a clean pass only -- the scheduler acts as `system`, so the state
                    # machine refuses a needs_review record by structure (human-only edge). A
                    # race here fails closed instead of force-accepting through the group.
                    tasks.decide(ctx.root, action["task"], True, actor="system")
                except AKError as e:
                    _event(gdir, "accept_failed", subtask=sid, error_code=e.code)
                    # The record was not a clean pass after all: expose it for a manager instead
                    # of retrying the accept every round.
                    state["subtasks"][sid]["status"] = "awaiting_decision"
                    state["subtasks"][sid]["decision_required"] = {
                        "why": f"accept refused ({e.code}): a manager must decide"}
                    save_state(gdir, state)
                    applied.append({"action": "accept_failed", "subtask": sid, "code": e.code})
                    continue
                state["subtasks"][sid]["status"] = "accepted"
                state["subtasks"][sid]["ended"] = _now()
                # S1: the accept action is emitted for a clean pass only. Defensively, if the
                # record turned needs_review between the decision and here, record the manager
                # override on the group instead of silently accepting a flagged subtask.
                rec_now = records.get(sid) or {}
                if rec_now.get("verdict") == "needs_review" or rec_now.get("suspicious_override"):
                    override = rec_now.get("suspicious_override") or {
                        "forced": True, "flags": rec_now.get("suspicious") or []}
                    state["subtasks"][sid]["suspicious_override"] = override
                    _event(gdir, "suspicious_override", subtask=sid, flags=override.get("flags"))
                    # S5: the task record carries accepted=True after the manager's force-accept;
                    # nothing else to do here (learn ran inside tasks.decide).
                if state["subtasks"][sid].get("kind") == "write":
                    # a review may pre-screen this branch later, possibly after the worktree is
                    # cleaned: keep the exact accepted diff on the group record.
                    _store_diff(state, sid, ctx.root, gdir)
                # Batch 1 (B): ONLY accepted work contributes findings to the group scratchpad.
                # The handover copy is written here (before the store below) so a review's/explore's
                # report is available in handovers/<sid>.json when it is read. Skipped entirely
                # when the pad is off (cap 0), so an unused group writes exactly what it did before.
                if int(settings["scratchpad_tokens"]) > 0:
                    try:
                        _store_handover(state, sid, ctx.root, gdir)
                        _absorb_scratchpad(state, sid, ctx.root, gdir, settings)
                    except Exception:  # noqa: BLE001 -- advisory context must never break an accept
                        pass
                    pad = _pad_summary(state, cap=int(settings["scratchpad_tokens"]))
                    if pad:
                        state["scratchpad"] = pad
                save_state(gdir, state)
                applied.append({"action": "accepted", "subtask": sid, "task": action["task"]})
        # This round's outcomes are recorded from the round-start decision; the fresh decision
        # below (which re-reads the task records) is what reports and persists the group status.
        settled = _settled(state, decision, records)["subtasks"]
        for failed in failed_sids:
            settled[failed] = {**settled.get(failed, {}), "status": "failed"}
        # a subtask whose task is still queued/starting/verifying is "running" for the group,
        # which is exactly what _status_of reports; a task id recorded here survives a restart.
        for sid, detail in settled.items():
            _record(state, sid, detail)
        for event, sid, status in state.pop("_events", []):
            _event(gdir, event, subtask=sid, status=status)
        for sub_id, sub in state["subtasks"].items():
            if sub.get("task_id") and not sub.get("handover") and sub.get("status") in (TERMINAL_SUB | {"awaiting_decision"}):
                # S1: a needs_review subtask waits for a manager decision; its report and
                # advisory findings are copied too, so the decision can be made from the disk.
                rep = _store_handover(state, sub_id, ctx.root, gdir)
                h = (rep or {}).get("handover") if isinstance(rep, dict) else None
                h = h if isinstance(h, dict) else {}
                if rep is not None:
                    sub["handover"] = {"file": f"handovers/{sub_id}.json", "status": h.get("status"),
                                       "next_step": str(h.get("next_step") or "")[:200],
                                       "changed_files": list(h.get("changed_files") or [])[:20]}
                    if sub.get("role") == "review" and isinstance(h.get("findings"), list):
                        # slice 4: a pre-screen verdict is ADVISORY only; it never accepts anything.
                        # The findings list is kept on the group record so a manager can read it.
                        sub["prescreen"] = {"verdict": str(h.get("verdict") or h.get("status") or "")[:40],
                                            "findings": [str(x)[:200] for x in h["findings"][:20]],
                                            "advisory": True}
                    if sub.get("role") == "explore":
                        pack = _evidence_pack(sub, sub_id, ctx.root, gdir)
                        if pack:
                            sub["evidence_pack"] = {"file": f"handovers/{sub_id}.json",
                                                    "findings": len(pack["findings"]),
                                                    "stamp": pack.get("stamp")}
            if sub.get("status") == "accepted" and _family(sub) == "readonly" and sub.get("readonly"):
                # slice 4: the post-hoc backstop the preset relies on. Record, once, whether the
                # accepted readonly task actually kept its worktree clean.
                if "violation" not in sub["readonly"]:
                    sub["readonly"]["violation"] = enforce_readonly(ctx.root, sub["task_id"]) if sub.get("task_id") else None
        final_settled = next_actions(state, task_records(state, ctx.root),
                                     envelope_for(ctx.config), settings,
                                     alias_state=alias_state if alias_state.get("aliases") else None)
        final = _settled(state, final_settled, records)
        final = _integration_gate(ctx, state, gdir, final, executor)
        state["status"] = final["status"]
        # Item 4: 80% crossing records an ALARM event ONCE (label changed) -- an alarm, never a
        # stop. Measured underspend of accepted subtasks returns to the reserve at this boundary.
        b = final.get("budget") or {}
        alarm_at = b.get("alarm_at")
        if alarm_at and b.get("tokens_used", 0) >= alarm_at and not state.get("alarm_recorded"):
            state["alarm_recorded"] = {"at": int(b["tokens_used"]), "threshold": int(alarm_at)}
            _event(gdir, "budget_alarm", tokens_used=int(b["tokens_used"]), threshold=int(alarm_at))
        rc = _reclaim(state, records, settings, gdir)
        if rc["reclaims"]:
            state.setdefault("reclaims", []).extend(rc["reclaims"])
            _event(gdir, "budget_reclaimed", amount=rc["reclaimed"],
                   subtasks=[r["subtask"] for r in rc["reclaims"]])
        if rc["unmeasured"]:
            state["reclaim_unmeasured"] = list(rc["unmeasured"])
        if alias_state.get("aliases"):
            # Record WHY a hold happened (and the health basis) so group status can show it.
            state["aliases"] = {"source": alias_state["source"],
                                "mode": alias_state["mode"],
                                "healthy": list(alias_state["healthy"]),
                                "why": (final["held"][0]["why"] if final.get("held")
                                        else (alias_state.get("reason")
                                              if alias_state["mode"] == "hold" else None))}
        save_state(gdir, state)
        if final["terminal"]:
            _event(gdir, "terminal", status=final["status"])
        return {"id": gid, "status": final["status"], "terminal": final["terminal"], "actions": applied,
                "decision": final}


INTEGRATION_TIMEOUT = 900
INTEGRATION_TAIL = 600


def _integration_gate(ctx: Ctx, state: dict, gdir: Path, final: dict, executor: bool) -> dict:
    """Queue item 4: a group with ``integration_checks`` is ``done`` only after they pass together.

    Every subtask accepted -> the checks run ONCE on an integration tree (base + every accepted write
    subtask's stored diff, applied in topological order). Pass -> ``done``; any failure (a diff that
    does not apply, a check that fails or times out) -> ``failed`` with the result on the state.
    Before they run (``executor=False``) the group reads ``integrating``, never ``done``. A group
    without integration checks is untouched."""
    if final.get("status") != "done" or not state.get("integration_checks"):
        return final
    res = state.get("integration")
    if res is None and executor:
        res = run_integration(ctx.root, state, gdir)
        state["integration"] = res
        _event(gdir, "integration", ok=res["ok"], failed=res.get("failed"))
    if res is None:
        return {**final, "status": "integrating", "terminal": False}
    return final if res["ok"] else {**final, "status": "failed"}


def run_integration(root: Path, state: dict, gdir: Path) -> dict:
    """Apply accepted diffs onto a throwaway worktree of the base and run the integration checks."""
    import shutil
    import subprocess
    import tempfile

    from . import tasks
    from .acceptance import check_references_main_repo

    checks = list(state.get("integration_checks") or [])
    out = {"ok": False, "at": _now(), "checks": [], "applied": [], "failed": None}
    bad = check_references_main_repo(checks, str(root))
    if bad:
        out["failed"] = f"AK-CHECK-MAIN-REPO: {bad}"[:200]
        return out
    order = [sid for sid in (state.get("order") or []) if sid in state["subtasks"]]
    base = ""
    for sid in order:
        sub = state["subtasks"][sid]
        if sub.get("kind") == "write" and sub.get("task_id"):
            try:
                base = str(tasks.load(root, sub["task_id"]).get("base") or "")
            except AKError:
                base = ""
            if base:
                break

    from .executor import EXECUTOR, SpawnPolicy, policy_temp_home

    def git(cwd, *args):  # host git through the Executor gate, command-running config off
        argv, genv = tasks.git_invocation(Path(cwd), *args)
        return EXECUTOR.capture(SpawnPolicy(kind="trusted", argv=tuple(argv), timeout=120,
                                            **({"env_mode": "explicit", "env": tuple(genv.items())}
                                               if genv is not None else {})))

    tmp = Path(tempfile.mkdtemp(prefix="ak-integ-"))
    tree = tmp / "tree"
    try:
        r = git(root, "worktree", "add", "--detach", str(tree), base or "HEAD")
        if r.returncode != 0:
            out["failed"] = f"worktree: {(r.stderr or '').strip()[-160:]}"
            return out
        for sid in order:
            sub = state["subtasks"][sid]
            if sub.get("kind") != "write" or not sub.get("diff_file"):
                continue
            r = git(tree, "apply", "--whitespace=nowarn", str(gdir / sub["diff_file"]))
            if r.returncode != 0:
                out["failed"] = f"apply {sid}: {(r.stderr or '').strip()[-160:]}"
                return out
            out["applied"].append(sid)
        for chk in checks:
            env, home = policy_temp_home()
            try:
                # The manager's own checks under the policy isolation decision (temp HOME); the
                # bubblewrap jail the verifier uses is not applied here yet (docs/intake.md).
                p = EXECUTOR.capture(SpawnPolicy(kind="check", shell_command=chk, cwd=tree,
                                                 env_mode="policy-temp-home", env=tuple(env.items()),
                                                 isolation_decision="policy", timeout=INTEGRATION_TIMEOUT))
                code, tail = p.returncode, ((p.stdout or "") + (p.stderr or ""))[-INTEGRATION_TAIL:]
            except subprocess.TimeoutExpired:
                code, tail = None, f"timed out after {INTEGRATION_TIMEOUT}s"
            finally:
                shutil.rmtree(home, ignore_errors=True)
            out["checks"].append({"check": chk, "exit": code, "tail": redact(tail)})
            if code != 0 and out["failed"] is None:
                out["failed"] = f"check: {chk}"[:200]
        out["ok"] = out["failed"] is None
        return out
    finally:
        git(root, "worktree", "remove", "--force", str(tree))
        shutil.rmtree(tmp, ignore_errors=True)


def _schedule(spec: dict, settings: dict, allow_overlap: bool) -> tuple:
    """Validate + auto-serialize: exactly what ``create`` lands on disk. Returns
    ``(definition, subtasks, edges, warnings)`` and raises the same named errors ``create`` would."""
    definition, warnings = validate(spec, settings)
    subtasks, edges = auto_serialize(definition["subtasks"], allow_overlap=allow_overlap)
    warnings = list(warnings) + [{"code": "AK-GROUP-PATHS", "subtask": e["before"], "paths": e["paths"],
                                  "why": f"paths overlap {e['after']}; serialized to run after it"} for e in edges]
    return definition, subtasks, edges, warnings


EXPLORE_PREFIX = "explore-"


def explore_id(sid: str) -> str:
    """The deterministic id an inserted explore parent gets for write subtask ``sid``.

    Deterministic on purpose: the same definition always produces the same id, so a re-run, a
    ``group check`` projection and a reader of ``group.json`` all name the same subtask. The
    prefix plus the original id also stays inside the 32-char subtask id limit (ids are <= 32)."""
    return f"{EXPLORE_PREFIX}{sid}"[:32]


def _explore_subtask(sid: str, reason: str, settings: dict, *, by: str = "explore-trigger") -> dict:
    """The inserted explore subtask, shaped exactly like a declared preset (slice 4's data).

    ``by`` names who inserted it: the deterministic owner rule (``explore-trigger``) or the
    advisory decision seat (``decision-explore``, only with the explicit opt-in)."""
    limit = int(settings["explore_path_limit"])
    why = ("no evidence and no paths declared" if not reason else reason)
    return {
        "id": explore_id(sid), "title": f"explore before {sid}",
        "kind": "explore", "role": PRESETS["explore"]["role"], "family": PRESETS["explore"]["family"],
        "output": PRESETS["explore"]["output"], "posture": list(PRESETS["explore"]["posture"]),
        "after": [], "paths": [], "checks": [], "goal": "", "brief_ref": "",
        "model": "", "supplier_alias": "",
        "goal_override": PRESETS["explore"]["goal_hint"] + f" The write subtask '{sid}' follows you "
                         f"and consumes your evidence pack. Trigger: {why} (limit {limit} paths).",
        "inserted": {"by": by, "for": sid, "reason": by, "why": why},
    }


# ---------------------------------------------------------------- decision seat (advisory)


def decision_explore_seat(sub: dict, cfg, *, transport=None, settings: Optional[dict] = None) -> Optional[dict]:
    """Ask the optional decision seat whether a rule-SKIPPED write subtask should still explore.

    Advisory only, and it can never override the owner rule: the caller consults this only where
    :func:`evidence.needs_explore` returned False, so a rule-triggered explore is never removed.
    Returns ``None`` when the seat is disabled (the default: byte-identical behaviour, no
    transport call). Otherwise a record with the recommendation, its confidence, the threshold
    and the action taken -- ``record`` (recorded only, the default), ``applied`` (inserted; only
    with ``[decision] explore_recommend_insert = true`` AND confidence at/above the threshold) or
    ``escalated`` (the seat could not answer confidently: the deterministic path stands).

    Never raises and never blocks: every failure is an ``unavailable`` record with a reason."""
    from . import decision as D

    cfg = cfg if isinstance(cfg, dict) else {}
    s = D.decision_settings(cfg) if settings is None else dict(settings)
    if not s.get("enabled"):
        return None
    goal = str(sub.get("goal") or sub.get("brief_ref") or "").strip()
    paths = [str(p) for p in sub.get("paths") or [] if str(p).strip()]
    text = ("A group write subtask was given 1-3 pinned paths, which SKIPS the deterministic "
            "explore trigger. Judge only whether the goal text implies the worker still needs a "
            "read-only survey first.\n\n"
            f"goal:\n{goal[:1500]}\n\npinned paths: {', '.join(paths[:12]) or '(none)'}")
    questions = {"explore": {"type": "choice",
                             "instructions": "Should a read-only explore subtask run before this "
                                             "write subtask? Pick one option with a probability.",
                             "criteria": {"insert": "run an explore first",
                                          "skip": "the pinned paths are enough; write directly"}}}
    result = D.decide(text, questions, cfg=cfg, settings=s, transport=transport)
    rec = D.labelled(result)
    rec["reason"] = "decision-explore"
    rec["routed"] = "recorded only; the deterministic trigger decided"
    if result.get("status") != "answered":
        rec["action"] = "escalated"
        rec["routed"] = "deterministic trigger decides (no explore inserted)"
        return rec
    ans = (result.get("answers") or {}).get("explore") or {}
    rec["recommendation"] = ans.get("top")
    rec["confidence"] = ans.get("confidence")
    if not D.confident(result) or ans.get("top") != "insert":
        # A low-confidence answer is an ESCALATION with the probability that triggered it; a
        # confident "skip" is recorded like any other confident recommendation (still record-only).
        rec["action"] = "escalated" if not D.confident(result) else "record"
        rec["routed"] = "deterministic trigger decides (no explore inserted)"
        return rec
    if s.get("explore_recommend_insert"):
        rec["action"] = "applied"
        rec["routed"] = "explore inserted (opt-in [decision] explore_recommend_insert=true)"
    else:
        rec["action"] = "record"
        rec["routed"] = ("recommended an explore; not inserted (record-only: set [decision] "
                         "explore_recommend_insert=true)")
    return rec


def _insert_explores(subtasks: dict, definition: dict, settings: dict, cfg=None,
                     transport=None) -> tuple:
    """Perform the owner-approved explore trigger at create: a write subtask that needs one gains
    an inserted explore PARENT (explore -> write; the write's original parent, if any, becomes the
    explore's parent, so the single-parent chain is preserved).

    Pure apart from ``subtasks``/``definition`` inputs (never mutated). Returns ``(subtasks,
    inserted, warnings, decisions)``; raises ``AK-GROUP-EXPLORE`` when the insertion cannot fit -- a
    named error telling the manager to split the group or pin 1-3 paths. Never a silent skip, never
    a silent overflow. Skipped entirely when ``[groups] explore_auto = false`` or when the write
    subtask already follows an explore on its chain (declared or inserted).

    The optional decision seat is consulted only where this owner rule SKIPS (1-3 pinned paths,
    fresh evidence): it may RECOMMEND an explore, and inserts one only with the explicit opt-in
    and a confidence at/above the threshold. Without ``[decision]`` enabled ``decisions`` is
    empty and the schedule is exactly today's. ``[groups] explore_auto=false`` is the single off
    switch for the whole engine: neither the rule nor the seat is consulted, and the schedule is
    today's."""
    from . import evidence as E

    inserted, warnings = [], []
    if not settings.get("explore_auto"):
        # The owner switch is off: the seat is not consulted either (the deterministic rule --
        # including its off switch -- decides the whole question).
        return subtasks, inserted, warnings, []
    out = {sid: {**sub, "after": list(sub["after"])} for sid, sub in subtasks.items()}
    limit = int(settings["explore_path_limit"])
    for sid in list(out):
        sub = out[sid]
        if _family(sub) != "write":
            continue
        if not E.needs_explore(sub, None, path_limit=limit):
            continue
        parent = sub["after"][0] if sub["after"] else None
        # A declared explore already on the chain means the evidence path exists; inserting a
        # second one would be a helper for a helper. "Accepted inserted" routing still works.
        cur = parent
        while cur and cur in out:
            if out[cur].get("role") == "explore":
                break
            cur = out[cur]["after"][0] if out[cur].get("after") else None
        if cur and cur in out and out[cur].get("role") == "explore":
            continue
        eid = explore_id(sid)
        if eid in out:  # an id collision can only come from a hand-authored id; name it, never overwrite
            raise _fail("AK-GROUP-EXPLORE", f"inserted explore id '{eid}' for '{sid}' collides with a declared subtask",
                        "rename the declared subtask: ids starting 'explore-' are reserved for auto-insertion")
        if len(out) + 1 > int(definition["budget"]["max_tasks"]):
            paths = [p for p in sub.get("paths") or [] if str(p).strip()]
            raise _fail("AK-GROUP-EXPLORE",
                        f"explore insertion for '{sid}' would exceed budget.max_tasks "
                        f"({definition['budget']['max_tasks']}); the group declares {len(out)} subtasks",
                        next_=f"split the group, pin 1-{limit} paths on '{sid}', or set [groups] explore_auto=false")
        paths = [p for p in sub.get("paths") or [] if str(p).strip()]
        ex = _explore_subtask(sid, "paths empty" if not paths else f"{len(paths)} paths (limit {limit})", settings)
        ex["after"] = [parent] if parent else []
        out[eid] = ex
        # single-parent chain: explore -> write; the write's old parent is now the explore's parent
        out[sid]["after"] = [eid]
        inserted.append({"subtask": sid, "explore": eid, "parent": parent, "reason": "explore-trigger"})
        warnings.append({"code": "AK-GROUP-EXPLORE", "subtask": sid, "explore": eid,
                         "why": f"inserted explore parent (paths empty or more than {limit}); "
                                f"evidence routes back to '{sid}' when accepted"})
    # C-26 WP6 decision seat: advisory only, and ONLY where the owner rule skipped. Asked last so
    # the deterministic insertions above are never touched; disabled (the default) returns nothing.
    # A recommendation never inserts unless [decision] explore_recommend_insert=true AND the
    # confidence is at/above the threshold; an insertion that cannot fit is RECORDED, never raised
    # (the owner rule is authoritative, the seat never blocks a create).
    decisions = []
    for sid in list(out):
        sub = out[sid]
        if _family(sub) != "write" or E.needs_explore(sub, None, path_limit=limit):
            continue
        cur = sub["after"][0] if sub["after"] else None
        while cur and cur in out:
            if out[cur].get("role") == "explore":
                break
            cur = out[cur]["after"][0] if out[cur].get("after") else None
        if cur and cur in out and out[cur].get("role") == "explore":
            continue
        rec = decision_explore_seat(sub, cfg, transport=transport)
        if rec is None:
            continue
        rec["subtask"] = sid
        decisions.append(rec)
        if rec.get("action") != "applied":
            warnings.append({"code": "AK-GROUP-DECISION", "subtask": sid,
                             "why": rec.get("routed") or "decision seat recommendation recorded"})
            continue
        eid = explore_id(sid)
        if eid in out or len(out) + 1 > int(definition["budget"]["max_tasks"]):
            rec["action"] = "record"
            rec["routed"] = ("recommendation kept as a record: the insertion does not fit "
                             "(id collision or budget.max_tasks)")
            warnings.append({"code": "AK-GROUP-DECISION", "subtask": sid, "why": rec["routed"]})
            continue
        parent = sub["after"][0] if sub["after"] else None
        limit_paths = [p for p in sub.get("paths") or [] if str(p).strip()]
        ex = _explore_subtask(sid, f"decision seat recommended an explore "
                                   f"(p={rec.get('confidence')} >= threshold); "
                                   f"{len(limit_paths)} paths pinned", settings, by="decision-explore")
        ex["after"] = [parent] if parent else []
        out[eid] = ex
        out[sid]["after"] = [eid]
        inserted.append({"subtask": sid, "explore": eid, "parent": parent, "reason": "decision-explore",
                         "decision": {"model": rec.get("model"), "confidence": rec.get("confidence"),
                                      "threshold": rec.get("threshold")}})
        warnings.append({"code": "AK-GROUP-DECISION", "subtask": sid, "explore": eid,
                         "why": f"decision seat (preliminary) recommended an explore; inserted with "
                                f"opt-in [decision] explore_recommend_insert=true"})
    return out, inserted, warnings, decisions


def _schedule_with_explores(spec: dict, settings: dict, allow_overlap: bool, cfg=None,
                            transport=None) -> tuple:
    """``_schedule`` + the performed explore insertion: what create lands AND check reports.

    Order matters: insert first, then auto-serialize, so the inserted explore (a readonly helper)
    never takes part in path-overlap serialisation and the write/dependency edges stay correct.
    The group budget's ``max_tasks`` is re-checked against the FINAL size."""
    definition, warnings = validate(spec, settings)
    subtasks, inserted, more, decisions = _insert_explores(definition["subtasks"], definition,
                                                           settings, cfg=cfg, transport=transport)
    if inserted:
        # the definition is what state/status read; keep it in sync with what is actually scheduled
        definition = {**definition, "subtasks": subtasks}
        _topo(subtasks)  # the chain must still be a DAG
    subtasks, edges = auto_serialize(subtasks, allow_overlap=allow_overlap)
    warnings = list(warnings) + more + [
        {"code": "AK-GROUP-PATHS", "subtask": e["before"], "paths": e["paths"],
         "why": f"paths overlap {e['after']}; serialized to run after it"} for e in edges]
    return definition, subtasks, edges, warnings, inserted, decisions


def create(ctx: Ctx, spec: dict, *, allow_overlap: bool = False, base: Optional[Path] = None,
           decision_transport=None) -> dict:
    """Validate, auto-serialize overlapping paths, insert needed explores, persist and dispatch once."""
    settings = group_settings(ctx.config)
    definition, subtasks, edges, warnings, inserted, decisions = _schedule_with_explores(
        spec, settings, allow_overlap, cfg=ctx.config, transport=decision_transport)
    gid = _new_gid(base)
    gdir = group_dir(gid, base)
    gdir.mkdir(parents=True, exist_ok=True)
    # group.json stays the DEFINITION, but records the schedule the group actually runs
    # (auto-serialized edges and inserted explore subtasks included), so a reader who loses
    # state.json can still see them. Inserted explores are appended with their trigger recorded.
    by_id = {str(sub_spec.get("id")): sub_spec for sub_spec in spec["subtasks"]}
    written = []
    for sub_spec in spec["subtasks"]:
        sid = str(sub_spec.get("id"))
        written.append({**sub_spec, "after": list(subtasks[sid]["after"])})
    for item in inserted:
        ex = subtasks[item["explore"]]
        by = item.get("reason") or "explore-trigger"
        written.append({"id": ex["id"], "kind": "explore", "role": "explore",
                        "goal": ex["goal_override"], "after": list(ex["after"]),
                        "inserted": {"by": by, "for": item["subtask"], "reason": by}})
    definition_file = {**spec, "subtasks": written}
    atomic_write(gdir / "group.json", json.dumps(redact(definition_file), ensure_ascii=False,
                                                  indent=1).encode("utf-8"))
    state = new_state(gid, {"title": definition["title"], "budget": definition["budget"]},
                      {sid: subtasks[sid] for sid in _topo(subtasks)}, edges, warnings)
    state["inserted_explores"] = inserted
    if definition.get("integration_checks"):
        state["integration_checks"] = list(definition["integration_checks"])
    if decisions:
        # C-26 WP6: the advisory seat's opinion, confined to where the owner rule skipped. Every
        # record is labelled preliminary and names the action taken (record / applied / escalated).
        state["decision_seats"] = decisions
    save_state(gdir, state)
    _event(gdir, "created", title=definition["title"], subtasks=len(state["subtasks"]),
           auto_serialized=len(edges), inserted_explores=[i["explore"] for i in inserted] or None,
           decision_seats=[d.get("action") for d in decisions] or None)
    result = step(ctx, gid, base=base)
    out = {"id": gid, "status": result["status"], "subtasks": len(state["subtasks"]),
           "auto_serialized": edges, "inserted_explores": inserted,
           "warnings": warnings, "actions": result["actions"],
           "next": f"agentkit group wait {gid} --timeout 600" if not result["terminal"] else None}
    if decisions:
        out["decision_seats"] = decisions   # only when the seat is enabled (byte-identical otherwise)
    return out


CHECK_CHARS = 1500 * 4  # `group check` reports within the same <=1500 token budget as status


def _simulate(subtasks: dict, envelope: dict, settings: dict) -> tuple:
    """Dry-run the joint allocation over the CURRENT schedule: what dispatches now, what queues.

    The same pure allocator ``next_actions`` uses (``_joint_budget``/``_fits``/``_take``), run in
    topological order with no task records -- so it is a projection, not a prediction. Returns
    ``(now, queued)``: subtask ids that would start in the first round, and the rest in order."""
    room = _joint_budget(envelope, settings, 0, 0)
    cap = max(1, int(envelope.get("limits", {}).get("max_parallel", settings["max_parallel"])))
    now, queued = [], []
    free = cap
    for sid, sub in subtasks.items():
        fam = _family(sub)
        if free > 0 and _fits(room, fam, settings):
            _take(room, fam, settings)
            now.append(sid)
            free -= 1
        else:
            queued.append(sid)
    return now, queued


def _check_explores(subtasks: dict, settings: dict, evidence: Optional[dict] = None) -> list:
    """What the owner-approved trigger WOULD still add, given evidence and the switch.

    Kept as a pure projection for callers that already hold a schedule: it applies the same owner
    rule :func:`_insert_explores` performs. With ``[groups] explore_auto = false`` nothing is
    inserted there either, so this returns [] -- the switch is honoured in one place."""
    from . import evidence as E

    if not settings.get("explore_auto"):
        return []
    out = []
    evidence = evidence or {}
    for sid, sub in subtasks.items():
        if _family(sub) != "write":
            continue
        ev = evidence.get(sid)
        if E.needs_explore(sub, ev, path_limit=int(settings["explore_path_limit"])):
            paths = [p for p in sub.get("paths") or [] if str(p).strip()]
            if ev:
                out.append({"subtask": sid, "why": "the evidence pack is stale"})
                continue
            why = "no paths declared" if not paths else f"{len(paths)} paths (limit {int(settings['explore_path_limit'])})"
            out.append({"subtask": sid, "why": f"no evidence and {why}"})
    return out


def check(ctx: Ctx, spec: dict, *, allow_overlap: bool = False, decision_transport=None) -> dict:
    """Validate and REPORT a definition without creating state or dispatching anything.

    Same validator, same auto-serialisation, the same PERFORMED explore insertion and the same
    named errors as ``create`` (the test corpus proves parity), but no group directory, no task
    and no event is written: the output is a projection on this host -- normalised subtasks, the
    schedule edits and why, envelope fit under the joint allocator, the explore parents the
    trigger inserted (``explore_inserted``; performed, since slice 5 inserts them for real) and
    the budget shape as configured. Read-only by construction (cache-only isolation probe)."""
    from . import isolation

    settings = group_settings(ctx.config)
    definition, subtasks, edges, warnings, inserted, decisions = _schedule_with_explores(
        spec, settings, allow_overlap, cfg=ctx.config, transport=decision_transport)
    envelope = isolation.envelope(isolation.host_mem_mib(), isolation.host_cpus(), ctx.config.get("groups"))
    now, queued = _simulate(subtasks, envelope, settings)
    rows = []
    for sid, sub in subtasks.items():
        row = {"id": sid, "kind": sub["kind"], "after": list(sub["after"])}
        if sub.get("inserted"):
            row["inserted"] = sub["inserted"]["reason"]
        if sub.get("paths"):
            row["paths"] = list(sub["paths"])[:8]
        if _family(sub) == "readonly":
            row["out"] = sub["output"][:40]     # what this helper must deliver (a write row is implicit)
        rows.append(row)
    budget = dict(definition["budget"])
    budget["envelope"] = {"max_parallel": envelope.get("limits", {}).get("max_parallel"),
                          "available_mib": envelope.get("available_mib"),
                          "write": envelope.get("write"), "readonly": envelope.get("readonly")}
    budget["weights"] = {k: settings[k] for k in ("write_worker_mib", "write_worker_cpus",
                                                  "readonly_mib", "readonly_cpus", "reserve_mib")}
    # Item 4: the token reserve shape a budgeted group would run with (weights are per subtask).
    shape = budget_shape({"budget": definition["budget"], "subtasks": subtasks}, settings)
    budget["token"] = {"budget": shape["token_budget"], "reserve": shape["reserve"],
                       "pool": shape["pool"], "alarm_at": shape["alarm_at"],
                       "weight": {sid: shape["weights"][sid] for sid in subtasks}}
    out = {"valid": True, "title": definition["title"], "subtasks": rows,
           "serialized": [{"after": e["after"], "before": e["before"], "reason": e["reason"],
                           "paths": e["paths"]} for e in edges],
           "warnings": warnings,
           "fit": {"now": now, "queued": queued,
                   "why": ("readonly workers are allocated before write workers out of one joint budget; "
                           "the rest wait for a free slot") if queued else "everything fits at once"},
           "explore_inserted": inserted,
           "explore_auto": bool(settings.get("explore_auto")),
           "budget": budget}
    if definition.get("integration_checks"):
        out["integration_checks"] = list(definition["integration_checks"])
    if decisions:
        # One short row per advisory answer: the decision output stays inside the <=1500-token
        # `group check` budget (the full records live on the state `create` writes).
        out["decision_seats"] = [
            {k: d.get(k) for k in ("subtask", "action", "recommendation", "confidence", "model")
             if d.get(k) is not None}
            for d in decisions[:8]]
    if env_fit_missing(envelope):
        out["warnings"] = list(out["warnings"]) + [{
            "code": "AK-GROUP-ENVELOPE", "why": "this host reports no post-reserve capacity; "
            "workers would not be capped"}]
    return out


def env_fit_missing(envelope: dict) -> bool:
    """True when neither pool fits one worker: the envelope is a declared limit, not a guarantee."""
    return not (int(envelope.get("write") or 0) + int(envelope.get("readonly") or 0))


def status(gid: str, *, base: Optional[Path] = None, budget_tokens: int = 1500) -> dict:
    """The reconnectable, budgeted summary -- disk alone, no scheduling, no task side effects.

    Every subtask is one short row; lists and strings shrink until the serialized JSON fits
    ``budget_tokens``. Nothing here depends on a live process, so after any interruption the
    same call returns the same summary and a fresh ``group wait`` continues from it."""
    state = load_state(gid, base)
    limit = int(budget_tokens) * 4
    data = _status_view(state, gid)
    for _ in range(64):
        if len(json.dumps(data, ensure_ascii=False, separators=(",", ":"))) <= limit:
            return data
        if not _shrink(data):
            return data
    return data


def _pad_summary(state: dict, cap: Optional[int] = None) -> Optional[dict]:
    """The group's live scratchpad summary, or None when the pad was never used.

    ``None`` when the feature is off (cap 0) or ``scratchpad.json`` was never written, so
    ``group status`` stays byte-identical on a group that does not use the pad."""
    from . import scratchpad as S

    cap = int(group_settings({})["scratchpad_tokens"] if cap is None else cap)
    if cap <= 0:
        return None
    return S.summary(group_dir(state.get("id") or ""), cap=cap)


def _status_view(state: dict, gid: str) -> dict:
    order = [s for s in (state.get("order") or []) if s in state["subtasks"]] or list(state["subtasks"])
    rows = []
    for sid in order:
        sub = state["subtasks"][sid]
        row = {"id": sid, "kind": sub.get("kind"), "status": sub.get("status")}
        if sub.get("task_id"):
            row["task"] = sub["task_id"]
        if sub.get("verdict"):
            row["verdict"] = sub["verdict"]
        if sub.get("status") in ("failed", "blocked") and sub.get("reason"):
            row["why"] = str(sub["reason"])[:120]
        if sub.get("status") in ("failed", "blocked") and _family(sub) == "readonly":
            # slice 4: a readonly preset that ended badly because it wrote says so in one word
            why = str(sub.get("reason") or "")
            if why.startswith("readonly_violation"):
                row["rule"] = "readonly_violation"
        if sub.get("prescreen"):
            row["prescreen"] = {"verdict": sub["prescreen"].get("verdict"),
                                "findings": len(sub["prescreen"].get("findings") or [])}
        h = sub.get("handover") or {}
        if h.get("changed_files"):
            row["files"] = list(h["changed_files"])[:6]
        if h.get("next_step"):
            row["next"] = str(h["next_step"])[:90]
        d = sub.get("dispatch") or {}
        if d.get("input_tokens"):
            # labelled estimate (chars/4), never a measured token count; WP0 reads the ledger
            row["ctx_tokens"] = {"estimate": d["input_tokens"], "method": d.get("method", "chars/4")}
        aa = sub.get("alias_assigned") or {}
        if aa.get("alias"):
            row["alias"] = aa["alias"]            # slice 5: recorded assignment, never reassigned
        if sub.get("restarts_used"):
            row["restarts"] = int(sub["restarts_used"])
        if sub.get("restart_requested") and not sub["restart_requested"].get("consumed"):
            row["restart_pending"] = int(sub["restart_requested"].get("attempt") or 0)
        if sub.get("decision_required"):
            # S1: a needs_review subtask is not accepted by the scheduler; the row says a manager
            # must decide, and which verifier flags raised it.
            row["decision_required"] = sub["decision_required"]
        if sub.get("suspicious_override"):
            # A manager force-accepted this subtask; the override is never hidden in group status.
            row["suspicious_override"] = sub["suspicious_override"]
        rows.append(row)
    out = {"id": gid, "title": state.get("title"), "status": state.get("status"),
           "budget": {"max_parallel": (state.get("budget") or {}).get("max_parallel"),
                      "token_budget": (state.get("budget") or {}).get("token_budget")},
           "counts": _counts({r["id"]: r["status"] for r in rows}), "subtasks": rows}
    reserve = _status_reserve(state)
    if reserve:
        out["budget"]["reserve"] = reserve
    if state.get("reserve_reclaimed"):
        out["budget"]["reclaimed"] = int(state["reserve_reclaimed"])
    if state.get("reclaim_unmeasured"):
        out["budget"]["reclaim_unmeasured"] = list(state["reclaim_unmeasured"])[:8]
    if state.get("aliases"):
        a = state["aliases"]
        out["aliases"] = {k: a[k] for k in ("source", "mode", "healthy", "why") if a.get(k) is not None}
    if state.get("scratchpad"):
        # Batch 1 (B): the pad's live size inside its cap (measured chars/4). None when the pad
        # vanished, and then the key is simply absent (status of an unused group is unchanged).
        summ = _pad_summary(state)
        if summ:
            out["scratchpad"] = summ
    if state.get("inserted_explores"):
        out["inserted_explores"] = [i["explore"] for i in state["inserted_explores"]]
    if state.get("decision_seats"):
        # C-26 WP6: one short row per advisory seat answer (never anything binding). A recommendation
        # that was not applied says so; the deterministic rule is the reason the schedule is what it is.
        out["decision_seats"] = [
            {k: d.get(k) for k in ("subtask", "action", "recommendation", "confidence", "model",
                                   "routed") if d.get(k) is not None}
            for d in state["decision_seats"][:8]]
    if state.get("auto_serialized"):
        out["serialized"] = [f"{e['after']}->{e['before']}" for e in state["auto_serialized"]]
    if state.get("integration_checks"):
        integ = state.get("integration")
        out["integration"] = ({"ok": integ["ok"], "failed": integ.get("failed")} if integ
                              else {"pending": len(state["integration_checks"])})
    nxt = [f"agentkit task status {r['task']}" for r in rows
           if r.get("task") and r["status"] in ("failed", "awaiting_accept", "blocked", "paused", "interrupted",
                                                "stopped")]
    nxt += [f"agentkit task accept {r['task']} --force" for r in rows
            if r.get("task") and r["status"] == "awaiting_decision"]
    if nxt:
        out["next"] = nxt[:3]
    return out


def _shrink(data: dict) -> bool:
    """One shrink step on the largest variable part; False when nothing can shrink."""
    for row in data.get("subtasks") or []:
        if row.pop("ctx_tokens", None) is not None:      # first thing to go: it is an estimate
            return True
        for key, cap in (("files", 3), ("files", 1), ("why", 60), ("next", 45),
                         ("why", 0), ("next", 0), ("files", 0)):
            value = row.get(key)
            if isinstance(value, list) and len(value) > cap:
                value = value[:cap]
                row[key] = value
                if not value:
                    row.pop(key, None)
                return True
            if isinstance(value, str) and len(value) > cap:
                row[key] = value[:cap]
                if not row[key]:
                    row.pop(key, None)
                return True
    if data.get("next") and len(data["next"]) > 1:
        data["next"] = data["next"][:1]
        return True
    if data.get("serialized") and len(data["serialized"]) > 1:
        data["serialized"] = data["serialized"][:1]
        return True
    if data.get("decision_seats"):
        # Advisory rows shrink before anything the manager needs (status, why, next): halve, then
        # drop. The full records stay on the state file and in `group check`'s output.
        seats = data["decision_seats"]
        if len(seats) > 4:
            data["decision_seats"] = seats[:4]
            return True
        if len(seats) > 1:
            data["decision_seats"] = seats[:1]
            return True
        data.pop("decision_seats", None)
        return True
    if (data.get("budget") or {}).pop("reclaim_unmeasured", None) is not None:
        return True
    return False


def _status_reserve(state: dict) -> Optional[dict]:
    """The reserve shape shown by ``group status``/``group check``: pool split and cap totals.

    Computed from the group's own definition and the defaults in effect, so it reports what the
    scheduler enforces. ``None`` when the group has no token budget (nothing to split)."""
    try:
        shape = budget_shape(state, group_settings({}))
    except Exception:  # noqa: BLE001 - status must never fail on a display detail
        return None
    if not shape.get("token_budget"):
        return None
    return {"reserve": shape["reserve"], "pool": shape["pool"],
            "alarm_at": shape["alarm_at"],
            "caps": {sid: cap for sid, cap in list(shape["caps"].items())[:8]}}


def wait(ctx: Ctx, gid: str, timeout: float = 300, poll: float = 0.5, *, base: Optional[Path] = None) -> dict:
    """Block until the group is terminal or the timeout passes, driving the scheduler each poll."""
    from . import tasks

    deadline = time.time() + max(0.0, timeout)
    while True:
        result = step(ctx, gid, base=base)
        if result["terminal"]:
            return {"id": gid, "done": True, "status": result["status"], "summary": status(gid, base=base)}
        if result.get("manager"):
            # S1: nothing else can progress until a manager decides on a needs_review subtask.
            # Return now (not after a 600 s timeout) with the decision the manager must make.
            summary = status(gid, base=base)
            first = result["manager"][0]
            return {"id": gid, "done": False, "needs_decision": True, "status": result["status"],
                    "summary": summary,
                    "next": ctx.next_cmd("task", "accept", *([str(first["task"])] if first.get("task") else []),
                                         "--force") if first.get("task") else
                    ctx.next_cmd("group", "status", gid)}
        state = load_state(gid, base)
        for sub in state["subtasks"].values():
            if sub.get("status") == "running" and sub.get("task_id"):
                try:
                    cur = tasks.load(ctx.root, sub["task_id"])
                    if cur.get("status") == "running":
                        tasks.supervise_one(ctx.root, cur, time.time())
                except Exception:
                    pass
        if time.time() >= deadline:
            summary = status(gid, base=base)
            return {"id": gid, "done": False, "status": summary["status"], "timed_out": True,
                    "summary": summary,
                    "next": ctx.next_cmd("group", "wait", gid, "--timeout", str(int(max(timeout, 60))))}
        time.sleep(poll)


def readonly_flag(sub: dict) -> bool:
    """True for every readonly-family preset: ``readonly``, ``explore`` and ``review`` (slice 4)."""
    return _family(sub) == "readonly"


def enforce_readonly(root: Path, tid: str) -> Optional[str]:
    """For a readonly subtask: a worker that changed the worktree is a scope violation.

    Slice 4: the presets (``explore`` / ``review``, like ``readonly``) have a read/search posture,
    but a *blocking* pin (a read-only mount or a container read-only bind) exists only on an
    enforced isolation tier -- ``docker`` on a host that runs it, else none. On the policy tier the
    group does not pretend: the task runs in an ordinary worktree and this post-hoc diff refusal
    is the backstop, reported as ``readonly_violation`` rather than silently keeping writes. The
    subtask record carries ``readonly.enforced`` so a reader knows which of the two applied."""
    from . import tasks

    t = tasks.load(root, tid)
    # Defensive on purpose: this is the accept-path backstop, and a task record missing its
    # worktree/base must not raise out of a scheduler round (a diff that cannot be measured is
    # not evidence of a write). Normal records always carry both.
    wt = root / t.get("worktree", "") if t.get("worktree") else None
    if wt is None or not t.get("base") or not wt.is_dir():
        return None
    from . import verify as V  # the same change set the independent verifier re-runs

    try:
        changes = V._git_changes(wt, t["base"])
    except AKError:
        # P0-A: a rewritten `.git`/commondir is a scope violation, not a measurement failure.
        return "readonly_violation: worktree git link redirected"
    if not changes:
        return None
    return "readonly_violation: " + ", ".join(sorted(changes)[:3])


def cmd_group(ctx: Ctx, a) -> Result:
    sub = getattr(a, "group_cmd", None) or "list"
    if sub == "create":
        spec = load_definition(a.file)
        out = create(ctx, spec, allow_overlap=bool(getattr(a, "allow_overlap", False)))
        done = out["status"] in ("done", "partial", "failed")
        return Result(out, False, None if done else ctx.next_cmd("group", "wait", out["id"], "--timeout", "600"))
    if sub == "status":
        return Result(status(a.id), budget_chars=STATUS_CHARS)
    if sub == "list":
        rows = list_groups()
        return Result({"total": len(rows), "groups": rows})
    if sub == "wait":
        out = wait(ctx, a.id, timeout=float(getattr(a, "timeout", 300) or 300))
        return Result(out, budget_chars=STATUS_CHARS)
    if sub == "check":
        spec = load_definition(a.file)
        return Result(check(ctx, spec, allow_overlap=bool(getattr(a, "allow_overlap", False))),
                      budget_chars=CHECK_CHARS)
    raise AKError(f"unknown group subcommand {sub}", "create|status|wait|list|check", "agentkit manual group",
                  code="AK-USAGE")
