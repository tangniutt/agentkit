# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Provenance + trust for persistent worker output (structural step 3).

Worker output is untrusted by default: a memory entry, a group scratchpad finding, an
imported evidence corpus, a sedimented script, or an AGENTS.md/CLAUDE.md edit becomes usable
only after a clean pass or a human accept promotes it. Before this module each output kind
re-implemented "provisional until accepted" by convention and each new kind leaked one; here
one record carries that fact for every kind.

The record shape::

    {"id": "memory:outcome-t123abc", "kind": "memory" | "scratchpad" | "evidence" |
                                        "script" | "agents_md",
     "key": "the id / name / path the output is stored under",
     "origin_task": "t123abc", "origin_actor": "worker" | "system" | "human",
     "trust": "provisional" | "promoted" | "revoked", "created": "...",
     "promoted_by": "system" | "human", "promoted_at": "...",
     "events": [{"from": ..., "to": ..., "actor": ..., "ts": ..., "reason": ...}]}

Birth is structural, not a caller flag: human- and system-authored output is born
``promoted``; worker-authored output is born ``provisional``. Passing a birth trust that
disagrees with the actor raises the registered ``AK-PROVENANCE`` error *before* anything is
written -- the discipline :mod:`agentkit.statemachine` applies to task states, applied here
to trust.

Trust moves through a closed table (:data:`TRANSITIONS`); every move is appended to the
record's own event log. ``promote`` and ``revoke`` are the only two movers, and the single
production call site is ``tasks.learn`` -- the acceptance gate ``tasks.decide`` invokes.
Both are idempotent and safe to re-run after a crash mid-decision: promotion re-applies the
memory flag clear even when the record was already moved.

A record is stored under ``.agentkit/state/provenance.json`` (runtime state, gitignored).
Output written before this module has no record; it is treated as ``promoted`` (legacy) and
never silently dropped.
"""

from __future__ import annotations

import importlib
import json
import secrets
import sys
import time
from pathlib import Path
from typing import Optional

from .core import AKError, Ctx, atomic_write, file_lock
from .events import EventLog
from .redact import redact

KINDS = ("memory", "scratchpad", "evidence", "script", "agents_md")
ACTORS = ("worker", "system", "human")

PROVISIONAL = "provisional"
PROMOTED = "promoted"
REVOKED = "revoked"
STATES = (PROVISIONAL, PROMOTED, REVOKED)

# (from, to) -> who may perform the move. Worker output starts provisional; only a clean
# pass (system) or a human may promote it. A human may retract an earlier human acceptance
# (promoted -> revoked); nothing may resurrect a revoked record.
TRANSITIONS: dict = {
    (PROVISIONAL, PROMOTED): frozenset({"system", "human"}),
    (PROVISIONAL, REVOKED): frozenset({"system", "human"}),
    (PROMOTED, REVOKED): frozenset({"human"}),
}

# The trust a record is born with. A caller's ``trust=`` argument can only confirm this.
BIRTH = {"worker": PROVISIONAL, "system": PROMOTED, "human": PROMOTED}

STATE_FILE = "provenance.json"
LOCK_FILE = "provenance.lock"


def _now(now: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now if now is not None else time.time()))


def _ctx(ctx_or_root) -> Ctx:
    """Accept a ``Ctx`` (preferred) or a repo root; provenance state always lives under it."""
    if isinstance(ctx_or_root, Ctx):
        return ctx_or_root
    root = Path(ctx_or_root)
    return Ctx(root=root, cwd=root)


def _dir(ctx: Ctx, *, create: bool) -> Path:
    """The provenance state dir; ``create=False`` never touches disk."""
    return ctx.state("state", create=create)


def _store_path(ctx: Ctx, *, create: bool) -> Path:
    return _dir(ctx, create=create) / STATE_FILE


def _lock_path(ctx: Ctx, *, create: bool) -> Path:
    return _dir(ctx, create=create) / LOCK_FILE


def _read(ctx: Ctx) -> dict:
    """Read the store without creating anything; a missing store is an empty one."""
    p = _store_path(ctx, create=False)
    if not p.exists():
        return {"version": 1, "records": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise AKError("provenance store is unreadable", str(e)[:160], "agentkit task status",
                      None, code="AK-PROVENANCE") from None
    if not isinstance(data, dict) or not isinstance(data.get("records"), dict):
        raise AKError("provenance store is malformed", f"{p} is not a provenance store", None,
                      code="AK-PROVENANCE")
    data.setdefault("version", 1)
    return data


def _save(ctx: Ctx, data: dict) -> None:
    data["updated"] = _now()
    atomic_write(_store_path(ctx, create=True), json.dumps(redact(data), ensure_ascii=False, indent=1).encode("utf-8"))


def _pid(kind: str, key: Optional[str]) -> str:
    return f"{kind}:{key}" if key is not None else f"{kind}:{secrets.token_hex(8)}"


def check(frm: str, to: str, actor: str) -> None:
    """Raise ``AK-PROVENANCE`` unless ``actor`` may move ``frm`` to ``to``. Pure."""
    if to not in STATES:
        raise AKError(f"unknown trust state '{to}'", f"states: {', '.join(STATES)}", None,
                      data={"to": to}, code="AK-PROVENANCE")
    if actor not in ("system", "human"):
        raise AKError(f"unknown trust actor '{actor}'", "trust moves are made by system or human only",
                      None, data={"from": frm, "to": to, "actor": actor}, code="AK-PROVENANCE")
    allowed = TRANSITIONS.get((frm, to), frozenset())
    if not allowed or actor not in allowed:
        who = ", ".join(sorted(allowed)) or "nobody"
        raise AKError(f"illegal trust transition: {frm} -> {to} as {actor}",
                      f"allowed actors for this move: {who}", "agentkit task status",
                      data={"from": frm, "to": to, "actor": actor, "allowed": sorted(allowed)},
                      code="AK-PROVENANCE")


def _apply(rec: dict, to: str, actor: str, now: Optional[float] = None, reason: str = "") -> dict:
    """Move one record's trust; the caller must have validated the edge first."""
    stamp = _now(now)
    frm = rec.get("trust")
    entry = {"from": frm, "to": to, "actor": actor, "ts": stamp, "reason": str(reason or "")[:200]}
    rec["trust"] = to
    if to == PROMOTED:
        rec["promoted_by"] = actor
        rec["promoted_at"] = stamp
    elif to == REVOKED:
        rec["revoked_at"] = stamp
    rec["events"] = (list(rec.get("events") or []) + [entry])[-100:]
    return entry


# ---------------------------------------------------------------- the one record writer


def record(ctx_or_root, kind: str, key: Optional[str] = None, *, origin_task: Optional[str] = None,
           origin_actor: str = "system", trust: Optional[str] = None, extra: Optional[dict] = None,
           now: Optional[float] = None, reason: str = "") -> dict:
    """Write the provenance record for one persistent output, returning it.

    ``origin_actor`` decides the birth trust; ``trust`` only confirms it. A worker-authored
    output can never be born promoted and a human/system output can never be born
    provisional -- either request raises ``AK-PROVENANCE`` before the store changes. Writing
    the same ``(kind, key)`` twice is idempotent: the existing record is returned unchanged,
    so a rewrite of an entry never upgrades, resurrects or downgrades its trust.
    """
    if kind not in KINDS:
        raise AKError(f"unknown provenance kind '{kind}'", f"kinds: {', '.join(KINDS)}", None,
                      data={"kind": kind}, code="AK-PROVENANCE")
    if origin_actor not in ACTORS:
        raise AKError(f"unknown provenance actor '{origin_actor}'", f"actors: {', '.join(ACTORS)}",
                      None, data={"actor": origin_actor}, code="AK-PROVENANCE")
    birth = BIRTH[origin_actor]
    if trust is not None and trust != birth:
        raise AKError(
            f"a {origin_actor}-authored output cannot be born {trust}",
            f"{origin_actor}-authored output is born {birth}; only promotion changes trust",
            "leave the birth trust to the actor, then promote after a clean pass or a human accept",
            data={"kind": kind, "key": key, "actor": origin_actor, "requested": trust, "birth": birth},
            code="AK-PROVENANCE")
    ctx = _ctx(ctx_or_root)
    with file_lock(_lock_path(ctx, create=True)):
        data = _read(ctx)
        pid = _pid(kind, key)
        existing = data["records"].get(pid)
        if existing is not None:
            return dict(existing)
        stamp = _now(now)
        rec = {"id": pid, "kind": kind, "key": key, "origin_task": origin_task,
               "origin_actor": origin_actor, "trust": birth, "created": stamp,
               "promoted_by": None, "promoted_at": None,
               "events": [{"from": None, "to": birth, "actor": origin_actor, "ts": stamp,
                           "reason": str(reason or "")[:200]}]}
        if extra:
            rec.update({k: v for k, v in extra.items() if k not in rec})
        data["records"][pid] = rec
        _save(ctx, data)
        return dict(rec)


_MUTABLE_EXTRA = frozenset({"verified_sha"})


def set_extra(ctx_or_root, kind: str, key: str, extra: dict) -> dict:
    """Update allowed non-trust fields on an existing provenance record.

    Used for the script verified hash: re-verifying or editing a script must be able to update
    its trusted hash without creating a new record or changing its trust."""
    ctx = _ctx(ctx_or_root)
    with file_lock(_lock_path(ctx, create=True)):
        data = _read(ctx)
        pid = _pid(kind, key)
        rec = data["records"].get(pid)
        if not isinstance(rec, dict):
            raise AKError(f"no provenance record for {pid}", "record the output before updating it",
                          None, data={"id": pid}, code="AK-PROVENANCE")
        rec.update({k: v for k, v in (extra or {}).items() if k in _MUTABLE_EXTRA})
        _save(ctx, data)
        return dict(rec)


# ---------------------------------------------------------------- reads / gates


def get(ctx_or_root, kind: str, key: str) -> Optional[dict]:
    """The record for one output, or ``None`` when it predates provenance (legacy)."""
    ctx = _ctx(ctx_or_root)
    if not _store_path(ctx, create=False).exists():
        return None
    with file_lock(_lock_path(ctx, create=False)):
        rec = _read(ctx)["records"].get(_pid(kind, key))
    return dict(rec) if isinstance(rec, dict) else None


def trust(ctx_or_root, kind: str, key: str) -> Optional[str]:
    """``provisional``/``promoted``/``revoked``, or ``None`` for an unrecorded legacy output."""
    rec = get(ctx_or_root, kind, key)
    return (rec or {}).get("trust")


def usable(ctx_or_root, kind: str, key: str) -> bool:
    """The one gate: may a prompt, dispatch or reuse take this output?

    An output with no record is legacy history and stays usable; a recorded output is usable
    only once promoted. Provisional and revoked output is refused everywhere.
    """
    rec = get(ctx_or_root, kind, key)
    return rec is None or rec.get("trust") == PROMOTED


def index(ctx_or_root) -> dict:
    """``{pid: trust}`` for the whole store -- one read for a caller checking many entries."""
    ctx = _ctx(ctx_or_root)
    if not _store_path(ctx, create=False).exists():
        return {}
    with file_lock(_lock_path(ctx, create=False)):
        recs = _read(ctx)["records"]
    return {pid: rec.get("trust") for pid, rec in recs.items() if isinstance(rec, dict)}


def usable_pid(ctx_or_root, pid: Optional[str], *, known: Optional[dict] = None) -> bool:
    """Gate one record id (scratchpad / evidence entries carry their record id).

    A missing id or a dangling id is legacy-like and stays usable; only a record that is
    really present and not promoted is refused. ``known`` reuses one :func:`index` read.
    """
    if not pid:
        return True
    table = known if known is not None else index(ctx_or_root)
    if pid not in table:
        return True
    return table[pid] == PROMOTED


def for_task(ctx_or_root, task_id: str) -> list:
    """Every record naming ``task_id`` as its origin, sorted by record id."""
    ctx = _ctx(ctx_or_root)
    if not _store_path(ctx, create=False).exists():
        return []
    with file_lock(_lock_path(ctx, create=False)):
        recs = _read(ctx)["records"]
    return [dict(recs[pid]) for pid in sorted(recs)
            if isinstance(recs[pid], dict) and recs[pid].get("origin_task") == task_id]


# ---------------------------------------------------------------- the single promote / revoke


def promote(ctx_or_root, task_id: str, *, actor: str = "system", now: Optional[float] = None,
            reason: str = "") -> list:
    """Promote every provisional output of one accepted task; returns the moved record ids.

    The acceptance gate (``tasks.decide`` -> ``tasks.learn``) is the only production caller.
    Every edge is validated before any write, so an illegal promotion raises ``AK-PROVENANCE``
    with the store untouched. Idempotent: a second run moves nothing, and the memory flag
    clear is re-applied every time so a crash between the two writes heals on the next run.
    """
    if actor not in ("system", "human"):
        raise AKError("promote needs actor system or human", "", None, data={"actor": actor},
                      code="AK-PROVENANCE")
    ctx = _ctx(ctx_or_root)
    moved: list = []
    if _store_path(ctx, create=False).exists():
        with file_lock(_lock_path(ctx, create=False)):
            data = _read(ctx)
            targets = [rec for rec in data["records"].values()
                       if isinstance(rec, dict) and rec.get("origin_task") == task_id
                       and rec.get("trust") == PROVISIONAL]
            for _rec in targets:                       # validate the whole batch first
                check(PROVISIONAL, PROMOTED, actor)
            for rec in targets:
                _apply(rec, PROMOTED, actor, now, reason or f"accepted task {task_id}")
                moved.append(rec["id"])
            if moved:
                _save(ctx, data)
    # Memory keeps its historical ``provisional``/``task`` front matter; clear it from the one
    # place that owns that write. Re-run unconditionally so a crash before this line heals.
    try:
        from . import memory

        memory.promote_task(ctx, task_id)
    except Exception:  # noqa: BLE001 -- a memory read must never undo an accepted promotion
        pass
    # The corpus follows acceptance: an accepted task is harvested into eval/corpus_real.json
    # through the single merge seam. Harvest failure is recorded and visible, but it must never
    # block or roll back an acceptance that already happened.
    _harvest_accepted(ctx.root, task_id)
    return moved


def _harvest_event(root: Path, task_id: str, **fields) -> None:
    """Record one acceptance-harvest outcome in the event log; never raises."""
    try:
        EventLog(root, "corpus-harvest", "eval").emit("corpus_harvest", task=task_id, **fields)
    except Exception:  # noqa: BLE001 -- logging must never break an acceptance
        pass


def _package_agate():
    """The package's own ``eval.agate``, or ``None``. Never the target repo's copy.

    The harvest used to do ``sys.path.insert(0, root); from eval import agate`` in the
    manager, so a worker-written ``eval/agate.py`` executed inside the manager process at
    accept time. Here only a module whose file lives under the installed package's own
    ``eval`` directory is accepted, and the target root is never added to ``sys.path``."""
    pkg_eval = (Path(__file__).resolve().parent.parent / "eval").resolve()
    if not (pkg_eval / "agate.py").is_file():
        return None  # installed without the eval package: nothing to feed

    def under_package(mod) -> bool:
        f = getattr(mod, "__file__", None)
        if not f:
            return False
        try:
            return Path(f).resolve().is_relative_to(pkg_eval)
        except (OSError, ValueError):
            return False

    cached = sys.modules.get("eval.agate")
    if cached is not None and under_package(cached):
        return cached
    saved = {k: sys.modules.pop(k, None) for k in ("eval", "eval.agate")}
    old_path = list(sys.path)
    sys.path.insert(0, str(pkg_eval.parent))
    mod = None
    try:
        mod = importlib.import_module("eval.agate")
    except Exception:  # noqa: BLE001 -- no usable harvest module: nothing to feed
        mod = None
    finally:
        sys.path[:] = old_path
    if mod is not None and under_package(mod):
        return mod
    sys.modules.pop("eval.agate", None)
    sys.modules.pop("eval", None)
    for k, v in saved.items():
        if v is not None:
            sys.modules[k] = v
    return None


def _harvest_accepted(root, task_id: str) -> None:
    """Best-effort auto-harvest of one accepted task; never raises into the acceptance.

    Only the package's own harvest code runs in-process; target-repo modules are never
    imported. Harvest failure is recorded and never blocks or rolls back acceptance.
    """
    root = Path(root)
    if not (root / ".agentkit" / "tasks").is_dir():  # no store: nothing to harvest, no file made
        return
    agate = _package_agate()
    if agate is None:
        return
    try:
        got = agate.auto_harvest(root)
    except Exception as e:  # noqa: BLE001 -- harvest must never block or roll back acceptance
        _harvest_event(root, task_id, ok=False, error=str(e)[:300])
        return
    _harvest_event(root, task_id, ok=True, added=got["added"], total=got["total"])


def revoke(ctx_or_root, task_id: str, *, actor: str = "system", now: Optional[float] = None,
           reason: str = "", include_promoted: bool = False) -> list:
    """Revoke every provisional output of one rejected task; returns the moved record ids.

    Provisional memory files are removed by the existing ``memory.drop_task`` internals; the
    provenance record is kept as ``revoked`` for audit. Scratchpad/evidence/script output is
    merely marked revoked -- its gates already refuse anything not promoted. Promoted output
    survives a rejection unless a human explicitly retracts it (``include_promoted=True``).
    Idempotent and safe to re-run.
    """
    if actor not in ("system", "human"):
        raise AKError("revoke needs actor system or human", "", None, data={"actor": actor},
                      code="AK-PROVENANCE")
    ctx = _ctx(ctx_or_root)
    moved: list = []
    if _store_path(ctx, create=False).exists():
        with file_lock(_lock_path(ctx, create=False)):
            data = _read(ctx)
            targets = []
            for rec in data["records"].values():
                if not isinstance(rec, dict) or rec.get("origin_task") != task_id:
                    continue
                state = rec.get("trust")
                if state == PROVISIONAL or (include_promoted and state == PROMOTED):
                    targets.append(rec)
            for rec in targets:                       # validate the whole batch first
                check(rec.get("trust"), REVOKED, actor)
            for rec in targets:
                _apply(rec, REVOKED, actor, now, reason or f"rejected task {task_id}")
                moved.append(rec["id"])
            if moved:
                _save(ctx, data)
    try:
        from . import memory

        memory.drop_task(ctx, task_id)            # removes provisional files; idempotent
    except Exception:  # noqa: BLE001 -- revocation must not fail on a memory read
        pass
    return moved
