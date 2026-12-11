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

* a subtask dispatches only when its parent is ACCEPTED -- the independent verifier's
  ``pass`` (or a ``needs_review`` the manager force-accepted), never merely process exit;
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
    return {"title": title.strip(), "budget": budget,
            "subtasks": {sid: subtasks[sid] for sid in order}}, warnings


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
    gate. This is the brief's "accepted, not merely finished" rule made concrete."""
    return bool(record.get("accepted")) and record.get("verdict") in ("pass", "needs_review")


def _task_tokens(record: dict) -> int:
    try:
        return max(0, int(record.get("tokens") or 0))
    except (TypeError, ValueError):
        return 0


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
    if record.get("verdict") in ("pass", "needs_review"):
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


def next_actions(state: dict, task_records: dict, envelope: dict, settings: Optional[dict] = None) -> dict:
    """The pure scheduling decision: what to dispatch, accept, block or conclude. No I/O, no clock.

    ``task_records`` maps subtask id -> its task record (or None). ``envelope`` is
    ``isolation.envelope(...)``. Inputs are never mutated; the returned dict is fresh.
    """
    s = dict(group_settings({})) if settings is None else settings
    subs = state["subtasks"]
    order = [sid for sid in (state.get("order") or []) if sid in subs] or list(subs)
    if not order:  # a hand-edited or half-created group: nothing can ever run, so it is not live
        return {"group": state.get("id"), "status": "failed", "terminal": True, "subtasks": {},
                "actions": [], "pending": [],
                "budget": {"token_budget": 0, "tokens_used": 0, "spent": False},
                "slots": {"cap": 1, "running_write": 0, "running_readonly": 0,
                          "free_write": 0, "free_readonly": 0}}
    records = task_records or {}
    guards = envelope.get("limits", {}).get("max_parallel", s["max_parallel"])
    cap = max(1, min(int(state["budget"].get("max_parallel", s["max_parallel"])), int(guards)))

    status = {sid: _status_of(records.get(sid), blocked=False) for sid in order}
    # A subtask that already ended without a task (a dispatch that failed, a readonly violation)
    # must not be retried: its own stored terminal status outranks what the task record alone
    # implies. That includes "awaiting_accept" -- a refused readonly helper's record can still
    # read pass-and-unaccepted, and without this it would be re-offered every round (slice 4).
    for sid in order:
        stored = subs[sid].get("status")
        if stored in TERMINAL_SUB and status[sid] in ("pending", "dispatching", "awaiting_accept"):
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
    spent = token_budget > 0 and used_tokens >= token_budget

    actions, pending = [], []
    for sid in order:
        if status[sid] in TERMINAL_SUB or status[sid] in ("running", "paused", "interrupted", "stopped", "blocked"):
            if status[sid] == "blocked":
                actions.append({"action": "block", "subtask": sid,
                                "by": [a for a in subs[sid]["after"]
                                       if status.get(a) in ("failed", "cancelled", "blocked")]})
            continue
        if status[sid] == "awaiting_accept":
            actions.append({"action": "accept", "subtask": sid, "task": (records.get(sid) or {}).get("id")})
            continue
        if not all(status.get(a) == "accepted" for a in subs[sid]["after"]):
            pending.append(sid)
            continue
        kind = _family(subs[sid])
        if spent or free_total <= 0 or not _fits(shared, kind, s):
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
    return {"group": state.get("id"), "status": group_status, "terminal": terminal,
            "subtasks": detail, "actions": actions, "pending": pending,
            "budget": {"token_budget": token_budget, "tokens_used": used_tokens, "spent": bool(spent)},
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
        r = subprocess.run(["git", "-C", str(wt), "diff", "--no-ext-diff", base, "--"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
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
    return PRESETS.get(sub.get("kind") or "", PRESETS["write"])["goal_hint"]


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
    if sub.get("supplier_alias"):
        argv += ["--model", sub["supplier_alias"]]
    args = build_parser().parse_args(argv)
    packs, stale = _routed_evidence(state, sid, ctx.root, gdir, settings)
    dctx = D.context(subtask_id=sid, attempt=int(sub.get("attempts") or 0) + 1, role=sub.get("role") or "write",
                     declared_paths=sub.get("paths") or [],
                     upstream_handovers=[(parent, handover)] if handover else [],
                     evidence_packs=packs,
                     pinned_channel=sub.get("model") or "", supplier_alias=sub.get("supplier_alias") or "",
                     hard_token_cap=int(settings["handover_tokens"]),
                     required=("commands_run", "checks") if handover else ())
    pack = D.prepare_dispatch(dctx, evidence_cap=int(settings["evidence_tokens"]))
    applied = {}
    if pack["text"]:
        applied = {"dispatch_context": pack["text"],
                   "dispatch_estimate": D.estimate_record(pack)}
    out = tasks.create(ctx, args, **applied)
    sub["task_id"] = out["id"]
    sub["attempts"] = int(sub.get("attempts") or 0) + 1
    if pack.get("evidence") or stale:
        sub["evidence"] = {"routed": [e["source"] for e in pack.get("evidence") or []],
                           "stale": [s["source"] for s in stale],
                           "tokens": sum(int(e.get("tokens") or 0) for e in pack.get("evidence") or []),
                           "cap": int(settings["evidence_tokens"])}
    if pack["handovers"] or pack["dropped_items"] or pack.get("evidence"):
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


def _settled(state: dict, decision: dict) -> dict:
    """Fold a subtask's own terminal state into this round's decision view (never the group's).

    A subtask that already finished -- including one whose dispatch failed this round -- keeps
    its outcome even when the fresh decision cannot derive it (no task record, no report)."""
    out = {**decision, "subtasks": {sid: dict(detail) for sid, detail in decision["subtasks"].items()}}
    for sid, sub in state["subtasks"].items():
        if sub.get("status") in TERMINAL_SUB and out["subtasks"].get(sid, {}).get("status") in ("pending", "dispatching"):
            out["subtasks"][sid]["status"] = sub["status"]
    if all(d["status"] in TERMINAL_SUB for d in out["subtasks"].values()):
        ok = [sid for sid, d in out["subtasks"].items() if d["status"] == "accepted"]
        out["terminal"] = True
        out["status"] = "done" if len(ok) == len(out["subtasks"]) else "failed" if not ok else "partial"
    return out


def _record(state: dict, sid: str, detail: dict) -> None:
    sub = state["subtasks"][sid]
    sub["verdict"] = detail.get("verdict")
    sub["tokens"] = detail.get("tokens") or 0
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
        records = task_records(state, ctx.root)
        decision = next_actions(state, records, envelope_for(ctx.config), settings)
        applied, failed_sids = [], set()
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
                    tasks.decide(ctx.root, action["task"], True, force=True)
                except AKError as e:
                    _event(gdir, "accept_failed", subtask=sid, error_code=e.code)
                    continue
                state["subtasks"][sid]["status"] = "accepted"
                state["subtasks"][sid]["ended"] = _now()
                if state["subtasks"][sid].get("kind") == "write":
                    # a review may pre-screen this branch later, possibly after the worktree is
                    # cleaned: keep the exact accepted diff on the group record.
                    _store_diff(state, sid, ctx.root, gdir)
                save_state(gdir, state)
                applied.append({"action": "accepted", "subtask": sid, "task": action["task"]})
        # This round's outcomes are recorded from the round-start decision; the fresh decision
        # below (which re-reads the task records) is what reports and persists the group status.
        settled = _settled(state, decision)["subtasks"]
        for failed in failed_sids:
            settled[failed] = {**settled.get(failed, {}), "status": "failed"}
        # a subtask whose task is still queued/starting/verifying is "running" for the group,
        # which is exactly what _status_of reports; a task id recorded here survives a restart.
        for sid, detail in settled.items():
            _record(state, sid, detail)
        for event, sid, status in state.pop("_events", []):
            _event(gdir, event, subtask=sid, status=status)
        for sub_id, sub in state["subtasks"].items():
            if sub.get("task_id") and sub.get("status") in TERMINAL_SUB and not sub.get("handover"):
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
        final = _settled(state, next_actions(state, task_records(state, ctx.root),
                                             envelope_for(ctx.config), settings))
        state["status"] = final["status"]
        save_state(gdir, state)
        if final["terminal"]:
            _event(gdir, "terminal", status=final["status"])
        return {"id": gid, "status": final["status"], "terminal": final["terminal"], "actions": applied,
                "decision": final}


def _schedule(spec: dict, settings: dict, allow_overlap: bool) -> tuple:
    """Validate + auto-serialize: exactly what ``create`` lands on disk. Returns
    ``(definition, subtasks, edges, warnings)`` and raises the same named errors ``create`` would."""
    definition, warnings = validate(spec, settings)
    subtasks, edges = auto_serialize(definition["subtasks"], allow_overlap=allow_overlap)
    warnings = list(warnings) + [{"code": "AK-GROUP-PATHS", "subtask": e["before"], "paths": e["paths"],
                                  "why": f"paths overlap {e['after']}; serialized to run after it"} for e in edges]
    return definition, subtasks, edges, warnings


def create(ctx: Ctx, spec: dict, *, allow_overlap: bool = False, base: Optional[Path] = None) -> dict:
    """Validate, auto-serialize overlapping paths, persist the definition and state, dispatch once."""
    settings = group_settings(ctx.config)
    definition, subtasks, edges, warnings = _schedule(spec, settings, allow_overlap)
    gid = _new_gid(base)
    gdir = group_dir(gid, base)
    gdir.mkdir(parents=True, exist_ok=True)
    # group.json stays the DEFINITION, but records the schedule the group actually runs
    # (auto-serialized edges included), so a reader who loses state.json can still see them.
    definition_file = {**spec, "subtasks": [{**sub_spec, "after": list(subtasks[str(sub_spec.get("id"))]["after"])}
                                           for sub_spec in spec["subtasks"]]}
    atomic_write(gdir / "group.json", json.dumps(redact(definition_file), ensure_ascii=False,
                                                  indent=1).encode("utf-8"))
    state = new_state(gid, {"title": definition["title"], "budget": definition["budget"]},
                      {sid: subtasks[sid] for sid in _topo(subtasks)}, edges, warnings)
    save_state(gdir, state)
    _event(gdir, "created", title=definition["title"], subtasks=len(state["subtasks"]),
           auto_serialized=len(edges))
    result = step(ctx, gid, base=base)
    return {"id": gid, "status": result["status"], "subtasks": len(state["subtasks"]),
            "auto_serialized": edges, "warnings": warnings, "actions": result["actions"],
            "next": f"agentkit group wait {gid} --timeout 600" if not result["terminal"] else None}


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
    """What the owner-approved trigger WOULD add at dispatch (reported, never inserted this slice).

    Pure: for every write subtask, :func:`evidence.needs_explore` with no evidence present. The
    explore subtask itself belongs to slice 5; here the report names the candidates and why, so a
    reviewer can pre-add a declared explore by hand if they want it."""
    from . import evidence as E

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


def check(ctx: Ctx, spec: dict, *, allow_overlap: bool = False) -> dict:
    """Validate and REPORT a definition without creating state or dispatching anything.

    Same validator, same auto-serialisation and the same named errors as ``create`` (the test
    corpus proves parity), but no group directory, no task and no event is written: the output is
    a projection on this host -- normalised subtasks, the schedule edits and why, envelope fit
    under the joint allocator, the explore trigger's WOULD-BE insertions (slice 5 inserts them)
    and the budget shape as configured. Read-only by construction (cache-only isolation probe)."""
    from . import isolation

    settings = group_settings(ctx.config)
    definition, subtasks, edges, warnings = _schedule(spec, settings, allow_overlap)
    envelope = isolation.envelope(isolation.host_mem_mib(), isolation.host_cpus(), ctx.config.get("groups"))
    now, queued = _simulate(subtasks, envelope, settings)
    rows = []
    for sid, sub in subtasks.items():
        row = {"id": sid, "kind": sub["kind"], "after": list(sub["after"])}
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
    out = {"valid": True, "title": definition["title"], "subtasks": rows,
           "serialized": [{"after": e["after"], "before": e["before"], "reason": e["reason"],
                           "paths": e["paths"]} for e in edges],
           "warnings": warnings,
           "fit": {"now": now, "queued": queued,
                   "why": ("readonly workers are allocated before write workers out of one joint budget; "
                           "the rest wait for a free slot") if queued else "everything fits at once"},
           "explore_would_insert": _check_explores(subtasks, settings),
           "budget": budget}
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
        rows.append(row)
    out = {"id": gid, "title": state.get("title"), "status": state.get("status"),
           "budget": {"max_parallel": (state.get("budget") or {}).get("max_parallel"),
                      "token_budget": (state.get("budget") or {}).get("token_budget")},
           "counts": _counts({r["id"]: r["status"] for r in rows}), "subtasks": rows}
    if state.get("auto_serialized"):
        out["serialized"] = [f"{e['after']}->{e['before']}" for e in state["auto_serialized"]]
    nxt = [f"agentkit task status {r['task']}" for r in rows
           if r.get("task") and r["status"] in ("failed", "awaiting_accept", "blocked", "paused", "interrupted",
                                                "stopped")]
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
    return False


def wait(ctx: Ctx, gid: str, timeout: float = 300, poll: float = 0.5, *, base: Optional[Path] = None) -> dict:
    """Block until the group is terminal or the timeout passes, driving the scheduler each poll."""
    from . import tasks

    deadline = time.time() + max(0.0, timeout)
    while True:
        result = step(ctx, gid, base=base)
        if result["terminal"]:
            return {"id": gid, "done": True, "status": result["status"], "summary": status(gid, base=base)}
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

    changes = V._git_changes(wt, t["base"])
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
