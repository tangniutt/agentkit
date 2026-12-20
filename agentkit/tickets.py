# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 4: to-spec -> to-tickets contract graph + deterministic precheck.

Input is a CONFIRMED intent (``intake.verified``: status confirmed, sha256 intact), referenced by
``{id, version, sha256}``. Nothing here ever writes the intent: spec and tickets live beside it in
``.agentkit/specs/<intent id>/`` and point back at the exact intent version they were made from.

  spec     triggered by complexity: the intent's routed tier is in ``[intake] spec_tiers``
           (default ``["plan", "design"]``) or the caller forces it. Requirements + acceptance
           checks; strong-model step (``[intake] strong_model``) with a deterministic fallback.
           Versioned ``spec-v<N>.json``, sha256 over the canonical record.
  tickets  contract graph: each ticket = ``{id, goal, paths (write set), checks, depends_on}``, plus
           group-level ``integration_checks``. Source: a manager-supplied JSON file, the strong
           model, or the deterministic fallback (one ticket). Every graph passes ``precheck`` before
           it is written; a graph that fails is refused and nothing is written (fail closed).

Precheck (deterministic, pure; fails closed with a named code):
  AK-TICKETS-NOCHECK   a ticket without acceptance checks, or 2+ tickets with no integration checks
  AK-GROUP-PARENT      depends_on names an unknown ticket
  AK-TICKETS-CYCLE     the dependency graph has a cycle (self-loops included)
  AK-TICKETS-CONFLICT  two tickets that could run concurrently (neither an ancestor of the other)
                       have overlapping write sets (``groups.paths_overlap``), or a ticket declares
                       no write set at all (it cannot be proven conflict-free)
  AK-GROUP-*           the exported group.json must pass ``groups.validate`` (single-parent deps,
                       size, schema) and need no paths-overlap serialisation

Export: ``group-v<N>.json`` is a valid group definition (write subtasks, ``after`` =
``depends_on``) carrying ``integration_checks``, which gate the group's final ``done``.

Off by default: ``[intake] spec = false`` -> spec/tickets refuse (AK-CONFIG) and write nothing.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Optional

from .core import AKError, Ctx, Result, atomic_write

SPEC_SCHEMA = "agentkit-spec/v1"
TICKETS_SCHEMA = "agentkit-tickets/v1"
DEFAULT_SPEC_TIERS = ["plan", "design"]
_CMD = re.compile(r"`([^`]+)`")
_RUNNERS = ("pytest", "python", "npm", "make", "cargo", "go ", "node", "sh ", "bash ", "ruff", "mypy")
_TEST_FILE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*test_[\w-]+\.py|(?:[\w.-]+/)*[\w-]+_test\.py)\b")


# ---------------------------------------------------------------- config + store

def settings(cfg: dict) -> dict:
    raw = (cfg or {}).get("intake")
    raw = raw if isinstance(raw, dict) else {}
    tiers = raw.get("spec_tiers")
    return {"spec": raw.get("spec") is True and raw.get("enabled") is True,
            "spec_tiers": list(tiers) if isinstance(tiers, list) else list(DEFAULT_SPEC_TIERS)}


def require_enabled(cfg: dict) -> dict:
    s = settings(cfg)
    if not s["spec"]:
        raise AKError("spec/tickets are off", "to-spec and to-tickets are opt-in",
                      "set [intake] enabled = true and spec = true in .agentkit/config.toml", code="AK-CONFIG")
    return s


def digest(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _dir(root: Path, iid: str) -> Path:
    from . import intake as IN

    IN._dir(root, iid)  # id validation (AK-INTENT-UNKNOWN)
    return Path(root) / ".agentkit" / "specs" / iid


def _versions(root: Path, iid: str, kind: str) -> list:
    d = _dir(root, iid)
    pre = f"{kind}-v"
    return sorted(int(p.stem[len(pre):]) for p in d.glob(f"{pre}*.json")
                  if p.stem[len(pre):].isdigit()) if d.is_dir() else []


def load(root: Path, iid: str, kind: str, version: Optional[int] = None) -> Optional[dict]:
    vs = _versions(root, iid, kind)
    if not vs or (version is not None and version not in vs):
        return None
    return json.loads((_dir(root, iid) / f"{kind}-v{version or vs[-1]}.json").read_text(encoding="utf-8"))


def _save(root: Path, iid: str, kind: str, rec: dict) -> Path:
    vs = _versions(root, iid, kind)
    rec["version"] = (vs[-1] + 1) if vs else 1
    rec["sha256"] = digest(rec)
    p = _dir(root, iid) / f"{kind}-v{rec['version']}.json"
    atomic_write(p, (json.dumps(rec, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8"))
    return p


def _intent_ref(rec: dict) -> dict:
    return {"id": rec["id"], "version": rec["version"], "sha256": rec["sha256"]}


def _model_json(cfg: dict, prompt: str, key: str) -> tuple:
    """Ask the strong model for a JSON object; ``(obj|None, step_meta)``. Never raises."""
    from . import intake as IN

    alias = IN.settings(cfg)["strong_model"]
    client, spec = IN._model_client(cfg, alias)
    if client is None:
        return None, {"source": "deterministic", "model": None, "tokens": None, "requested_model": alias or None}
    try:
        resp = client.chat([{"role": "user", "content": prompt}])
    except Exception as e:  # noqa: BLE001 -- the deterministic fallback must always produce a result
        return None, {"source": "deterministic", "model": None, "tokens": None, "requested_model": alias,
                      "error": type(e).__name__}
    meta = {"source": "model", "model": spec.name, "tokens": IN._measured(resp)}
    try:
        content = str(resp["choices"][0]["message"].get("content") or "")
        obj = json.loads(content[content.index("{"):content.rindex("}") + 1])
        if not isinstance(obj, dict) or key not in obj:
            raise ValueError
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        return None, {**meta, "source": "deterministic", "model_reply": "unparsable"}
    return obj, meta


def _strs(xs, limit: int = 32) -> list:
    if not isinstance(xs, list):
        return []
    return list(dict.fromkeys(" ".join(str(x).split())[:300] for x in xs if str(x).strip()))[:limit]


# ---------------------------------------------------------------- to-spec

def triggered(intent: dict, cfg: dict, force: bool = False) -> tuple:
    tier = (intent.get("route") or {}).get("tier")
    if force:
        return True, "forced"
    if tier in settings(cfg)["spec_tiers"]:
        return True, f"tier {tier}"
    return False, f"tier {tier} not in [intake] spec_tiers"


def derive_checks(text: str) -> list:
    """Deterministic acceptance commands named in owner words: backticked commands, test files."""
    out = [c.strip() for c in _CMD.findall(text or "") if c.strip().startswith(_RUNNERS)]
    out += [f"python -m pytest -q {p}" for p in _TEST_FILE.findall(text or "")]
    return list(dict.fromkeys(out))


def _owner_text(intent: dict) -> str:
    return "\n".join([intent.get("brief") or ""] + [str(q.get("answer") or "") for q in intent.get("questions") or []])


def spec(ctx: Ctx, iid: str, *, version: Optional[int] = None, force: bool = False) -> dict:
    """to-spec. Returns ``{"spec": record|None, "skipped": why|None}``; writes only ``spec-v<N>``."""
    from . import intake as IN

    require_enabled(ctx.config)
    intent = IN.verified(ctx.root, iid, version)
    ok, why = triggered(intent, ctx.config, force)
    if not ok:
        return {"spec": None, "skipped": why}
    reqs = [f"Goal: {intent['brief']}"]
    reqs += [f"{q['text']} -> {q['answer']}" for q in intent.get("questions") or [] if q.get("answer")]
    reqs += list(intent.get("added_by_sharpen") or [])
    acceptance = derive_checks(_owner_text(intent))
    prompt = ("Write a short engineering spec for this owner-confirmed intent. Reply with a JSON object "
              '{"requirements": [...], "acceptance": [shell commands that prove it is done]}.\n'
              "Do not change the goal.\nIntent:\n" + str(intent.get("restatement") or intent["brief"]))
    obj, meta = _model_json(ctx.config, prompt, "requirements")
    if obj is not None:
        reqs += [r for r in _strs(obj.get("requirements"), 12) if r not in reqs]
        acceptance += [c for c in _strs(obj.get("acceptance"), 8) if c not in acceptance]
    rec = {"schema": SPEC_SCHEMA, "intent": _intent_ref(intent), "trigger": why,
           "goal": intent["brief"], "requirements": reqs, "acceptance": acceptance,
           "step": {"step": "spec", "strong": "spec" in IN.STRONG_STEPS, "at": round(time.time(), 3), **meta}}
    _save(ctx.root, iid, "spec", rec)
    return {"spec": rec, "skipped": None}


# ---------------------------------------------------------------- precheck

def _fail(code: str, what: str, why: str = "") -> AKError:
    return AKError(what, why, "fix the tickets graph (agentkit manual intake)", code=code)


def normalise(graph: dict) -> dict:
    from . import groups as G

    if not isinstance(graph, dict) or not isinstance(graph.get("tickets"), list) or not graph["tickets"]:
        raise _fail("AK-GROUP-SCHEMA", "a tickets graph is an object with a non-empty 'tickets' list")
    out, seen = [], set()
    for t in graph["tickets"]:
        if not isinstance(t, dict):
            raise _fail("AK-GROUP-SCHEMA", "every ticket must be an object")
        tid = t.get("id")
        if not isinstance(tid, str) or not G._SUB_RE.match(tid) or tid in seen:
            raise _fail("AK-GROUP-SCHEMA", f"bad or duplicate ticket id {tid!r}")
        seen.add(tid)
        goal = " ".join(str(t.get("goal") or "").split())
        if not goal:
            raise _fail("AK-GROUP-SCHEMA", f"ticket '{tid}' needs a goal")
        lists = {}
        for key in ("paths", "checks", "depends_on"):
            v = t.get(key) or []
            if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
                raise _fail("AK-GROUP-SCHEMA", f"ticket '{tid}': '{key}' must be a list of non-empty strings")
            lists[key] = list(dict.fromkeys(x.strip() for x in v))
        out.append({"id": tid, "goal": goal, **lists})
    ichecks = graph.get("integration_checks") or []
    if not isinstance(ichecks, list) or not all(isinstance(x, str) and x.strip() for x in ichecks):
        raise _fail("AK-GROUP-SCHEMA", "'integration_checks' must be a list of non-empty strings")
    return {"tickets": out, "integration_checks": list(dict.fromkeys(x.strip() for x in ichecks))}


def _cycle(deps: dict) -> list:
    """One dependency cycle as a list of ids (deterministic), or []."""
    color, stack = {}, []

    def visit(n):
        color[n] = 1
        stack.append(n)
        for m in deps[n]:
            if color.get(m) == 1:
                return stack[stack.index(m):] + [m]
            if color.get(m) is None:
                found = visit(m)
                if found:
                    return found
        color[n] = 2
        stack.pop()
        return []

    for n in deps:
        if color.get(n) is None:
            found = visit(n)
            if found:
                return found
    return []


def _ancestors(deps: dict, tid: str) -> set:
    out, todo = set(), list(deps[tid])
    while todo:
        p = todo.pop()
        if p not in out:
            out.add(p)
            todo.extend(deps[p])
    return out


def precheck(graph: dict, title: str = "tickets") -> dict:
    """Deterministic contract-graph precheck. Returns the normalised graph plus its group export;
    raises the first failing rule's named error (fail closed)."""
    from . import groups as G

    g = normalise(graph)
    tickets = g["tickets"]
    nocheck = [t["id"] for t in tickets if not t["checks"]]
    if nocheck:
        raise _fail("AK-TICKETS-NOCHECK", f"ticket(s) without acceptance checks: {', '.join(nocheck)}",
                    "every ticket is accepted by its own checks")
    if len(tickets) > 1 and not g["integration_checks"]:
        raise _fail("AK-TICKETS-NOCHECK", "a multi-ticket graph needs group-level integration_checks",
                    "the tickets must also be proven together after all of them are accepted")
    deps = {t["id"]: t["depends_on"] for t in tickets}
    for t in tickets:
        for d in t["depends_on"]:
            if d not in deps:
                raise _fail("AK-GROUP-PARENT", f"ticket '{t['id']}' depends on unknown ticket '{d}'")
    loop = _cycle(deps)
    if loop:
        raise _fail("AK-TICKETS-CYCLE", f"dependency cycle: {' -> '.join(loop)}", "dependencies must form a DAG")
    for t in tickets:
        if not t["paths"]:
            raise _fail("AK-TICKETS-CONFLICT", f"ticket '{t['id']}' declares no write set (paths)",
                        "an undeclared write set cannot be proven conflict-free")
    for i, a in enumerate(tickets):
        for b in tickets[i + 1:]:
            if a["id"] in _ancestors(deps, b["id"]) or b["id"] in _ancestors(deps, a["id"]):
                continue  # ordered by the graph: never concurrent
            hit = sorted({f"{pa}~{pb}" for pa in a["paths"] for pb in b["paths"] if G.paths_overlap(pa, pb)})
            if hit:
                raise _fail("AK-TICKETS-CONFLICT",
                            f"tickets '{a['id']}' and '{b['id']}' may run concurrently and both write {hit[0]}",
                            "make one depend on the other, or split the write sets")
    group = export_group(g, title)
    definition, _warnings = G.validate(group)  # single-parent, size, schema: the group's own rules
    _subs, edges = G.auto_serialize(definition["subtasks"])
    if edges:  # unreachable after the conflict rule; kept so the export can never be re-scheduled
        raise _fail("AK-TICKETS-CONFLICT", "the export would need paths-overlap serialisation")
    return {**g, "group": group}


def export_group(graph: dict, title: str) -> dict:
    subs = []
    for t in graph["tickets"]:
        sub = {"id": t["id"], "kind": "write", "goal": t["goal"], "paths": t["paths"], "checks": t["checks"]}
        if t["depends_on"]:
            sub["after"] = list(t["depends_on"])
        subs.append(sub)
    out = {"title": title[:120] or "tickets", "subtasks": subs}
    if graph.get("integration_checks"):
        out["integration_checks"] = list(graph["integration_checks"])
    return out


# ---------------------------------------------------------------- to-tickets

def _fallback(intent: dict, spec_rec: Optional[dict]) -> dict:
    """Deterministic planner: one ticket over the files the repo step located."""
    paths = []
    for f in intent.get("repo_facts") or []:
        for ev in f.get("evidence") or []:
            p = str(ev).split(":", 1)[0].strip()
            if p and p not in paths:
                paths.append(p)
    checks = list((spec_rec or {}).get("acceptance") or derive_checks(_owner_text(intent)))
    goal = str(intent.get("restatement") or intent["brief"])
    return {"tickets": [{"id": "t1", "goal": goal, "paths": paths[:8], "checks": checks, "depends_on": []}],
            "integration_checks": list(checks)}


def tickets(ctx: Ctx, iid: str, *, version: Optional[int] = None, graph_file: str = "",
            force: bool = False) -> dict:
    """to-tickets: plan, precheck (fail closed), write ``tickets-v<N>`` + ``group-v<N>``."""
    from . import intake as IN

    require_enabled(ctx.config)
    intent = IN.verified(ctx.root, iid, version)
    spec_rec = load(ctx.root, iid, "spec")
    if spec_rec is not None and spec_rec.get("intent") != _intent_ref(intent):
        spec_rec = None  # a spec of another intent version is never reused
    need, why = triggered(intent, ctx.config, force)
    if need and spec_rec is None:
        raise AKError(f"intent {iid} needs a spec first ({why})", "to-tickets plans from the spec",
                      f"agentkit intake spec {iid}", code="AK-USAGE")
    if spec_rec is not None and spec_rec.get("sha256") != digest(spec_rec):
        raise AKError(f"spec of intent {iid} changed after it was written", "sha256 mismatch",
                      f"agentkit intake spec {iid}", code="AK-INTENT-IMMUTABLE")
    meta: dict = {"source": "deterministic", "model": None, "tokens": None}
    if graph_file:
        p = ctx.resolve(graph_file)
        try:
            raw = json.loads(Path(p).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise AKError(f"cannot read tickets file {graph_file}", str(e)[:200], "agentkit manual intake",
                          code="AK-GROUP-SCHEMA") from None
        meta = {"source": "file", "model": None, "tokens": None, "file": ctx.rel(p)}
    else:
        src = json.dumps({"goal": intent["brief"], "restatement": intent.get("restatement"),
                          "spec": {k: (spec_rec or {}).get(k) for k in ("requirements", "acceptance")},
                          "repo_facts": [f["answer"] for f in intent.get("repo_facts") or []]},
                         ensure_ascii=False)
        prompt = ("Split this owner-confirmed work into at most 8 tickets. Reply with one JSON object "
                  '{"tickets": [{"id", "goal", "paths" (files it writes), "checks" (shell commands), '
                  '"depends_on" (at most one id)}], "integration_checks": [...]}. Tickets that can run at '
                  "the same time must not write the same files.\n" + src)
        raw, meta = _model_json(ctx.config, prompt, "tickets")
        if raw is None:
            raw = _fallback(intent, spec_rec)
        else:
            try:
                precheck(raw, intent["brief"])
            except AKError as e:  # an invalid model graph falls back; the reason is recorded
                meta = {**meta, "source": "deterministic", "model_graph_rejected": e.code}
                raw = _fallback(intent, spec_rec)
    checked = precheck(raw, intent["brief"])  # fail closed: nothing is written on error
    rec = {"schema": TICKETS_SCHEMA, "intent": _intent_ref(intent),
           "spec": {"version": spec_rec["version"], "sha256": spec_rec["sha256"]} if spec_rec else None,
           "tickets": checked["tickets"], "integration_checks": checked["integration_checks"],
           "precheck": {"ok": True, "rules": ["checks", "parents", "acyclic", "write-sets", "group"]},
           "step": {"step": "tickets", "at": round(time.time(), 3), **meta}}
    path = _save(ctx.root, iid, "tickets", rec)
    group = {**checked["group"], "intent": _intent_ref(intent),
             "tickets": {"version": rec["version"], "sha256": rec["sha256"]}}
    gpath = path.with_name(f"group-v{rec['version']}.json")
    atomic_write(gpath, (json.dumps(group, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
    return {"tickets": rec, "group_file": gpath}


# ---------------------------------------------------------------- CLI (intake spec|tickets)

def cmd(ctx: Ctx, a, act: str, rest: list) -> Result:
    if not rest:
        raise AKError(f"intake {act} needs an intent ID", "", "agentkit manual intake", code="AK-USAGE")
    force = bool(getattr(a, "force", False))
    if act == "spec":
        out = spec(ctx, rest[0], force=force)
        if out["spec"] is None:
            return Result({"id": rest[0], "spec": None, "skipped": out["skipped"]},
                          next=f"agentkit intake tickets {rest[0]}")
        s = out["spec"]
        return Result({"id": rest[0], "spec": s["version"], "sha256": s["sha256"],
                       "requirements": len(s["requirements"]), "acceptance": s["acceptance"]},
                      next=f"agentkit intake tickets {rest[0]}")
    out = tickets(ctx, rest[0], graph_file=rest[1] if len(rest) > 1 else "", force=force)
    t = out["tickets"]
    gfile = ctx.rel(out["group_file"])
    return Result({"id": rest[0], "tickets": t["version"], "sha256": t["sha256"],
                   "graph": [x["id"] + (f"<-{','.join(x['depends_on'])}" if x["depends_on"] else "") for x in t["tickets"]],
                   "integration_checks": len(t["integration_checks"]), "group": gfile},
                  next=f"agentkit group check --file {gfile}")
