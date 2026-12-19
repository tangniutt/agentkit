# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Prompt condenser: slice plans + gated sequential dispatch (contract-prompt-condenser.md).

A plan is an ordered list of SLICES, each one small change: goal, evidence (file:line pointers or short
passages), boundaries (allow list), checks, kind (survey | build | integration). The manager authors
slices; nothing here calls a model.

- Every slice runs as a FRESH task (its own session, no conversation history from earlier slices).
  The only carry-over is artifacts: the files on disk (an accepted slice is merged before the next
  starts) and a RELAY CARD the runner writes from git (files changed, line counts, check results).
- Slice k is dispatched only after slice k-1 is ACCEPTED by the independent verifier (verdict pass);
  a worker's own claim never opens the gate.
- A failed slice is retried in a fresh session at most twice; then the plan HALTS for re-slicing.
- A survey slice's deliverable is an evidence map (EVIDENCE.md in its worktree); the runner stores
  it on the plan and attaches it to every later slice.
- The assembled slice prompt is measured (goal text + packed context); over the per-slice budget is
  a named lint warning, or a refusal with ``[plans] refuse_over_budget = true``.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Optional

from .core import AKError, Ctx, Result, atomic_write
from .tokens import estimate

KINDS = ("survey", "build", "integration")
MAX_RETRIES = 2
DEFAULT_SLICE_TOKENS = 3000
EVIDENCE_FILE = "EVIDENCE.md"
_PID_RE = re.compile(r"^p[0-9a-f]{6}$")


# ---------------------------------------------------------------- storage


def _dir(ctx: Ctx) -> Path:
    return ctx.state("plans")


def _path(ctx: Ctx, pid: str) -> Path:
    if not _PID_RE.match(str(pid or "")):
        raise AKError(f"invalid plan id '{str(pid)[:20]}'", "plan ids look like p1a2b3c", "agentkit plan list",
                      code="AK-PLAN")
    return _dir(ctx) / f"{pid}.json"


def load(ctx: Ctx, pid: str) -> dict:
    p = _path(ctx, pid)
    if not p.exists():
        raise AKError(f"unknown plan '{pid}'", "no such plan in this repo", "agentkit plan list", code="AK-PLAN")
    return json.loads(p.read_text(encoding="utf-8"))


def save(ctx: Ctx, plan: dict) -> None:
    plan["version"] = int(plan.get("version") or 0) + 1
    plan["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    atomic_write(_path(ctx, plan["id"]), json.dumps(plan, ensure_ascii=False, indent=1).encode("utf-8"))


def _log(plan: dict, event: str, **kw) -> None:
    plan.setdefault("history", []).append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **kw})


def create(ctx: Ctx, title: str, context: str = "") -> dict:
    lines = [ln for ln in str(context or "").splitlines() if ln.strip()]
    if len(lines) > 2:
        raise AKError("plan context is too long", "the one-line context of a plan is at most 2 lines; keep the "
                      "full contract with the manager and quote binding clauses per slice", None, code="AK-USAGE")
    pid = "p" + secrets.token_hex(3)
    plan = {"id": pid, "title": title, "context": "\n".join(lines), "status": "draft", "slices": [],
            "evidence_map": [], "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "version": 0}
    _log(plan, "created")
    save(ctx, plan)
    return plan


def add_slice(ctx: Ctx, pid: str, goal: str, kind: str = "build", evidence=None, allow=None, checks=None,
              clauses=None) -> dict:
    plan = load(ctx, pid)
    if plan["status"] not in ("draft", "halted"):
        raise AKError(f"plan {pid} is {plan['status']}", "slices are added while the plan is a draft or halted",
                      None, code="AK-PLAN")
    if kind not in KINDS:
        raise AKError(f"bad slice kind '{kind}'", f"use one of {', '.join(KINDS)}", None, code="AK-USAGE")
    if not (goal or "").strip():
        raise AKError("a slice needs a goal", "one small change per slice", None, code="AK-USAGE")
    checks = list(checks or [])
    if kind == "survey":
        checks = checks or [f"test -s {EVIDENCE_FILE}"]
    if not checks:
        raise AKError("a build slice needs a check", "pass --check CMD (the verifier runs it)", None,
                      code="AK-VERIFY-NOCHECK")
    sl = {"n": len(plan["slices"]) + 1, "kind": kind, "goal": goal.strip(), "evidence": list(evidence or []),
          "boundaries": list(allow or []), "checks": checks, "clauses": list(clauses or []),
          "status": "pending", "attempts": 0, "task_ids": []}
    plan["slices"].append(sl)
    _log(plan, "slice_added", n=sl["n"], kind=kind)
    save(ctx, plan)
    return sl


def copy(ctx: Ctx, pid: str, title: Optional[str] = None) -> dict:
    """Reuse a proven plan's slice shapes as a template (fresh state, same goals/evidence/checks)."""
    old = load(ctx, pid)
    new = create(ctx, title or f"{old['title']} (copy)", old.get("context", ""))
    for sl in old["slices"]:
        add_slice(ctx, new["id"], sl["goal"], sl["kind"], sl["evidence"], sl["boundaries"], sl["checks"],
                  sl.get("clauses"))
    plan = load(ctx, new["id"])
    plan["copied_from"] = pid
    save(ctx, plan)
    return plan


# ---------------------------------------------------------------- the condensed slice prompt


def slice_goal(plan: dict, sl: dict) -> str:
    """The task goal for one slice: only what binds this slice. No earlier conversation ever enters."""
    parts = []
    if plan.get("context"):
        parts.append(f"JOB (context only): {plan['context']}")
    parts.append(f"SLICE {sl['n']}/{len(plan['slices'])} ({sl['kind']}): {sl['goal']}")
    evidence = list(sl.get("evidence") or [])
    if sl["kind"] != "survey" and plan.get("evidence_map"):
        evidence += [e for e in plan["evidence_map"] if e not in evidence]
    if evidence:
        parts.append("EVIDENCE (start here):\n" + "\n".join(f"- {e}" for e in evidence))
    if sl.get("clauses"):
        parts.append("BINDING CLAUSES:\n" + "\n".join(f"- {c}" for c in sl["clauses"]))
    prev = [s for s in plan["slices"] if s["n"] < sl["n"] and s.get("relay")]
    if prev:
        parts.append("PREVIOUS RESULT (relay card):\n" + prev[-1]["relay"])
    if sl["kind"] == "survey":
        parts.append(f"DELIVERABLE: write {EVIDENCE_FILE} at the repo root, one line per relevant spot: "
                     "path:line - why it matters. Change no other file.")
    elif plan.get("evidence_map") or sl.get("evidence"):
        parts.append("Do not survey the repository: the evidence above is the map. Targeted lookups for the "
                     "line you are editing are fine.")
    if sl["kind"] == "integration":
        parts.append("This is the integration slice: make the whole job's checks pass together.")
    return "\n\n".join(parts)


def measure(ctx: Ctx, plan: dict, sl: dict) -> dict:
    from . import dispatch as D, pack

    budget = int(((ctx.config or {}).get("plans") or {}).get("slice_prompt_tokens", DEFAULT_SLICE_TOKENS))
    goal = slice_goal(plan, sl)
    task = {"id": "t000000", "goal": goal, "checks": sl["checks"], "allow": sl["boundaries"],
            "memory_pack": _slice_memory(ctx, sl)}
    d = ctx.state("plans", "measure")
    packed = pack.build(ctx.root, ctx.config or {}, task, "builtin", ctx.root, d)
    # Slice 3: the same seam the group dispatch calls prepares plan context too. With no upstream
    # handover it is the pack text unchanged (and costs nothing extra to measure).
    seam = _seam(ctx, plan, sl)
    tokens = estimate(goal) + estimate(packed.brief) + estimate(seam["text"]) + \
        estimate("\n".join(sl["checks"] + sl["boundaries"]))
    out = {"slice": sl["n"], "tokens": tokens, "budget": budget, "goal_tokens": estimate(goal),
           "context_tokens": estimate(packed.brief) + estimate(seam["text"])}
    if tokens > budget:
        out["lint"] = [f"AK-PLAN-BUDGET: slice {sl['n']} prompt is {tokens} tokens (budget {budget}); "
                       "split the slice or trim its evidence"]
    return out


def _slice_memory(ctx: Ctx, sl: dict) -> list:
    """Slice-relevant memory only: filtered by the slice's files and goal (never the global pack)."""
    from . import memory

    files = [e.split(":", 1)[0] for e in sl.get("evidence") or []] + list(sl.get("boundaries") or [])
    return [m["id"] for m in memory.select_for_task(ctx, sl["goal"], touched=files, limit=4)]


def _previous_accepted(plan: dict, sl: dict) -> Optional[dict]:
    """The accepted slice immediately before this one (by slice number), if any."""
    prev = [s for s in plan.get("slices") or [] if int(s.get("n") or 0) < int(sl.get("n") or 0)
            and s.get("status") == "accepted" and s.get("task_ids")]
    return prev[-1] if prev else None


def previous_handover(ctx: Ctx, plan: dict, sl: dict) -> Optional[dict]:
    """The accepted slice before this one, as its seven-field completion report (slice 3).

    A slice plan already carries a script-made relay card (files + check results). This adds the
    full WP4 structure for the dispatch seam, read from the previous slice task's report.json --
    never re-derived, and only when that slice was accepted."""
    from . import dispatch as D, tasks

    prev = _previous_accepted(plan, sl)
    if not prev:
        return None
    return D.read_handover(tasks.tpath(ctx.root, prev["task_ids"][-1]) / "report.json")


def _seam(ctx: Ctx, plan: dict, sl: dict) -> dict:
    """The context the dispatch seam prepares for this slice (the same entry every path uses).

    A plan slice is a group member of one: it goes through ``dispatch.prepare_single`` exactly as
    a single task and a group child do. ``pre_read`` is off here because a plan slice is the
    manager's own decomposition -- it declares its boundaries, and the plan is the survey. It is
    also measured on every step, so a filesystem pre-read would be paid per measurement."""
    from . import dispatch as D

    prev = _previous_accepted(plan, sl)
    handover = previous_handover(ctx, plan, sl)
    upstream = [(f"slice-{prev['n']}", handover)] if handover and prev else []
    return D.prepare_single(ctx.root, ctx.config or {}, goal=slice_goal(plan, sl),
                            declared_paths=sl.get("boundaries") or [], role="write",
                            upstream_handovers=upstream, task_id=f"slice-{sl['n']}",
                            pre_read=False)["pack"]


# ---------------------------------------------------------------- runner


def _git(root: Path, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace")


def _relay_card(ctx: Ctx, t: dict, rep: dict) -> str:
    """Script-made state card for the next slice: files changed, sizes, check results. No model."""
    stat = _git(ctx.root, "diff", "--stat", t["base"], t["branch"]).stdout.strip().splitlines()
    checks = [f"{c.get('cmd', '')[:80]}: {c.get('result')}" for c in rep.get("checks") or []]
    lines = [f"slice task {t['id']} accepted (verdict {rep.get('verdict')})"]
    if stat:
        lines += ["changed:"] + [f"  {s.strip()}" for s in stat[-12:]]
    if checks:
        lines += ["checks:"] + [f"  {c}" for c in checks]
    return "\n".join(lines)


def _dispatch(ctx: Ctx, plan: dict, sl: dict, a) -> dict:
    from . import dispatch as D, tasks
    from .cli import build_parser

    m = measure(ctx, plan, sl)
    sl["prompt_tokens"] = m["tokens"]
    if m.get("lint"):
        sl["lint"] = m["lint"]
        if ((ctx.config or {}).get("plans") or {}).get("refuse_over_budget"):
            raise AKError(m["lint"][0], "the project refuses over-budget slices ([plans] refuse_over_budget)",
                          f"agentkit plan show {plan['id']}", code="AK-PLAN")
    argv = ["task", "create", slice_goal(plan, sl), "--fresh"]
    for c in sl["checks"]:
        argv += ["--check", c]
    for p in sl["boundaries"]:
        argv += ["--allow", p]
    for mid in _slice_memory(ctx, sl):
        argv += ["--memory", mid]
    if sl["kind"] == "integration":   # the whole-job checks guard earlier slices: they may already pass
        argv += ["--allow-baseline-pass"]
    for flag in ("model", "backend", "budget_tokens", "budget_minutes"):
        v = getattr(a, flag, None)
        if v:
            argv += [f"--{flag.replace('_', '-')}", str(v)]
    args = build_parser().parse_args(argv)
    seam = _seam(ctx, plan, sl)
    applied = {}
    if seam["text"]:
        applied = {"dispatch_context": seam["text"],
                   "dispatch_estimate": D.estimate_record(seam)}
    # The same structural facts a single/group dispatch records: role and the files-first line.
    applied["dispatch_role"] = "write"
    applied["dispatch_first_edit"] = True
    out = tasks.create(ctx, args, **applied)
    if seam["handovers"]:
        sl["handover_from"] = seam["handovers"][-1]["subtask"]
    sl["attempts"] += 1
    sl["task_ids"].append(out["id"])
    sl["status"] = "running"
    plan["status"] = "running"
    _log(plan, "dispatched", n=sl["n"], task=out["id"], attempt=sl["attempts"], prompt_tokens=m["tokens"])
    return out


def step(ctx: Ctx, pid: str, a=None) -> dict:
    """Advance the plan by at most one transition: dispatch, accept+merge, retry, halt or finish."""
    from . import tasks

    a = a or type("A", (), {})()
    plan = load(ctx, pid)
    if plan["status"] in ("done", "halted"):
        return {"plan": pid, "status": plan["status"], "action": "none"}
    running = next((s for s in plan["slices"] if s["status"] == "running"), None)
    if running is None:
        nxt = next((s for s in plan["slices"] if s["status"] == "pending"), None)
        if nxt is None:
            plan["status"] = "done"
            _log(plan, "done")
            save(ctx, plan)
            return {"plan": pid, "status": "done", "action": "finished"}
        if plan["slices"] and plan["slices"][-1]["kind"] != "integration" and not plan.get("no_integration_ok"):
            plan.setdefault("warnings", [])
            w = "the last slice is not an integration slice: add one so the whole job's checks run together"
            if w not in plan["warnings"]:
                plan["warnings"].append(w)
        out = _dispatch(ctx, plan, nxt, a)
        save(ctx, plan)
        return {"plan": pid, "status": plan["status"], "action": "dispatched", "slice": nxt["n"], "task": out["id"]}
    tid = running["task_ids"][-1]
    t = tasks.load(ctx.root, tid)
    if t.get("status") not in tasks.TERMINAL:
        return {"plan": pid, "status": "running", "action": "waiting", "slice": running["n"], "task": tid,
                "task_status": t.get("status")}
    rep = {}
    rp = tasks.tpath(ctx.root, tid) / "report.json"
    if rp.exists():
        rep = json.loads(rp.read_text(encoding="utf-8"))
    verdict = rep.get("verdict") or t.get("verdict")
    flags = {f.get("flag") for f in rep.get("suspicious") or [] if isinstance(f, dict)}
    checks_ok = bool(rep.get("checks")) and all(c.get("result") == "pass" for c in rep.get("checks") or [])
    # an integration slice that only confirms earlier slices (no diff, every check green) is a pass
    confirm_only = running["kind"] == "integration" and verdict == "needs_review" and flags == {"no_diff"} and checks_ok
    if t.get("status") == "done" and (verdict == "pass" or confirm_only):
        if running["kind"] == "survey":
            shown = _git(ctx.root, "show", f"{t['branch']}:{EVIDENCE_FILE}")
            if shown.returncode != 0:
                shown = subprocess.run(["cat", str(ctx.root / t["worktree"] / EVIDENCE_FILE)], capture_output=True,
                                       text=True)
            plan["evidence_map"] = [ln.strip("- ").strip() for ln in shown.stdout.splitlines() if ln.strip()][:60]
            running.update(status="accepted", relay=f"survey stored {len(plan['evidence_map'])} evidence lines")
            tasks.decide(ctx.root, tid, False, "survey slice: evidence stored on the plan, nothing to merge",
                         actor="system")
        else:
            # A confirm-only integration slice (no diff, every check green) is the manager-class
            # decision the plan runner is trusted to make. It runs as its own `plan` seat so the
            # state-event log never claims a human accepted the record; tasks.decide rechecks
            # the narrow no_diff + all-checks-pass condition. Everything else stays a plain
            # `system` accept of a clean pass.
            tasks.decide(ctx.root, tid, True, force=confirm_only,
                         actor="plan" if confirm_only else "system")
            t = tasks.load(ctx.root, tid)
            ident = [] if _git(ctx.root, "config", "user.email").stdout.strip() else \
                ["-c", "user.name=agentkit", "-c", "user.email=agentkit@localhost"]   # same fallback as task accept
            merged = _git(ctx.root, *ident, "merge", "--no-ff", "--signoff", "-m",
                          f"plan {pid} slice {running['n']}: {running['goal'][:60]}", t["branch"])
            if merged.returncode != 0:
                _git(ctx.root, "merge", "--abort")
                running["status"] = "halted"
                plan["status"] = "halted"
                _log(plan, "halted", n=running["n"], why="merge failed: " + (merged.stderr or merged.stdout)[:200])
                save(ctx, plan)
                return {"plan": pid, "status": "halted", "action": "merge_failed", "slice": running["n"]}
            running.update(status="accepted", relay=_relay_card(ctx, t, rep))
        _log(plan, "accepted", n=running["n"], task=tid)
        save(ctx, plan)
        return {"plan": pid, "status": plan["status"], "action": "accepted", "slice": running["n"], "task": tid}
    # failed or not verified: fresh-session retry, bounded
    _log(plan, "slice_failed", n=running["n"], task=tid, verdict=verdict, status=t.get("status"))
    if running["attempts"] <= MAX_RETRIES:
        out = _dispatch(ctx, plan, running, a)
        save(ctx, plan)
        return {"plan": pid, "status": "running", "action": "retried", "slice": running["n"], "task": out["id"],
                "attempt": running["attempts"]}
    running["status"] = "halted"
    plan["status"] = "halted"
    _log(plan, "halted", n=running["n"], why=f"{running['attempts']} attempts failed; re-slice it")
    save(ctx, plan)
    return {"plan": pid, "status": "halted", "action": "halted", "slice": running["n"],
            "next": f"agentkit plan show {pid}  (split slice {running['n']}, then plan run {pid})"}


def run(ctx: Ctx, pid: str, a=None, timeout: float = 3600, poll: float = 2.0) -> dict:
    from . import tasks

    deadline = time.time() + timeout
    actions = []
    while True:
        r = step(ctx, pid, a)
        actions.append({k: r[k] for k in ("action", "slice", "task") if k in r})
        if r["status"] in ("done", "halted"):
            return {"plan": pid, "status": r["status"], "actions": actions[-20:], **({"next": r["next"]} if r.get("next") else {})}
        if r["action"] == "waiting":
            if time.time() > deadline:
                return {"plan": pid, "status": "running", "actions": actions[-20:], "timed_out": True,
                        "next": f"agentkit plan run {pid}"}
            tasks.schedule(ctx.root)
            time.sleep(poll)


# ---------------------------------------------------------------- export as a group (slice 3)


def export_group(plan: dict) -> dict:
    """Turn a slice plan into a group.json definition. Export only -- it creates and runs nothing.

    Slices become subtasks in order as a serial single-parent chain (slice N after N-1, as the
    plan runner dispatches them), ``kind`` ``write`` (survey slices included: their deliverable
    is EVIDENCE.md and the plan's own runner stores it; a group has no survey consumer). Paths,
    checks, evidence and binding clauses are carried from the slice where the slice declares
    them. The returned dict is exactly what ``groups.validate`` accepts, plus a top-level
    ``_warnings`` list that validate ignores (it only reads title/subtasks/budget)."""
    slices = plan.get("slices") or []
    if not slices:
        raise AKError(f"plan {plan['id']} has no slices", "export needs at least one slice",
                      f"agentkit plan add {plan['id']} --goal ... --check ...", code="AK-PLAN")
    subtasks, warnings = [], []
    prev = ""
    for sl in slices:
        sid = f"s{int(sl.get('n') or len(subtasks) + 1)}"
        lines = [sl.get("goal") or f"slice {sid}"]
        if plan.get("context"):
            lines.append(f"JOB (context only): {plan['context']}")
        evidence = list(sl.get("evidence") or [])
        if sl.get("kind") != "survey" and plan.get("evidence_map"):
            evidence += [e for e in plan["evidence_map"] if e not in evidence]
        if evidence:
            lines.append("EVIDENCE (start here):\n" + "\n".join(f"- {e}" for e in evidence))
        if sl.get("clauses"):
            lines.append("BINDING CLAUSES:\n" + "\n".join(f"- {c}" for c in sl["clauses"]))
        if sl.get("kind") == "survey":
            lines.append(f"DELIVERABLE: write {EVIDENCE_FILE} at the repo root, one line per relevant spot: "
                         "path:line - why it matters. Change no other file.")
        if sl.get("kind") == "integration":
            lines.append("This is the integration slice: make the whole job's checks pass together.")
        sub = {"id": sid, "goal": "\n\n".join(lines), "kind": "write",
               "paths": list(sl.get("boundaries") or []), "checks": list(sl.get("checks") or [])}
        if prev:
            sub["after"] = [prev]
        if sl.get("task_ids"):
            warnings.append(f"slice {sl['n']} already ran a task; the export carries its slice shape, not its result")
        if not sub["paths"]:
            warnings.append(f"subtask {sid} declares no paths"
                            + (" (survey slice)" if sl.get("kind") == "survey" else "")
                            + ": group overlap detection cannot protect siblings")
        subtasks.append(sub)
        prev = sid
    return {"title": f"{plan.get('title') or plan['id']} (from plan {plan['id']})", "subtasks": subtasks,
            "_warnings": warnings}


# ---------------------------------------------------------------- CLI


def _view(plan: dict) -> dict:
    return {"id": plan["id"], "title": plan["title"], "status": plan["status"], "version": plan["version"],
            "slices": [f"{s['n']} [{s['kind']}] {s['status']} x{s['attempts']} {s['goal'][:60]}"
                       + (f" tok={s['prompt_tokens']}" if s.get("prompt_tokens") else "") for s in plan["slices"]],
            "evidence_map": len(plan.get("evidence_map") or []),
            **({"warnings": plan["warnings"]} if plan.get("warnings") else {})}


def cmd_plan(ctx: Ctx, a) -> Result:
    sub = getattr(a, "plan_cmd", None) or "show"
    if sub == "create":
        if getattr(a, "from_", None):
            return Result(_view(copy(ctx, a.from_, a.title)))
        return Result(_view(create(ctx, a.title, a.context or "")))
    if sub == "add":
        sl = add_slice(ctx, a.id, a.goal, a.kind, a.evidence, a.allow, a.check, a.clause)
        return Result({"plan": a.id, "slice": sl["n"], "kind": sl["kind"], "checks": sl["checks"]})
    if sub == "show" and getattr(a, "id", None):
        plan = load(ctx, a.id)
        data = _view(plan)
        if getattr(a, "slice", None):
            sl = next((s for s in plan["slices"] if s["n"] == a.slice), None)
            if sl is None:
                raise AKError(f"no slice {a.slice}", f"plan has {len(plan['slices'])} slices", None, code="AK-PLAN")
            data["prompt"] = slice_goal(plan, sl)
            data["measure"] = measure(ctx, plan, sl)
        return Result(data)
    if sub == "show":
        rows = []
        for p in sorted(_dir(ctx).glob("p*.json")):
            try:
                pl = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rows.append(f"{pl['id']}: {pl['title'][:50]} [{pl['status']}] {len(pl['slices'])} slices")
        return Result({"total": len(rows), "plans": rows})
    if sub == "export-group":
        out = export_group(load(ctx, a.id))
        warnings = out.pop("_warnings", [])
        if getattr(a, "out", None):
            target = ctx.resolve(a.out)
            atomic_write(target, json.dumps(out, ensure_ascii=False, indent=1).encode("utf-8"))
            return Result({"plan": a.id, "file": ctx.rel(target), "subtasks": len(out["subtasks"]),
                           "warnings": warnings, "created": False,
                           "next": f"agentkit group create --file {ctx.rel(target)}"})
        return Result({"plan": a.id, "group": out, "subtasks": len(out["subtasks"]),
                       "warnings": warnings, "created": False})
    if sub == "run":
        if getattr(a, "once", False):
            return Result(step(ctx, a.id, a))
        return Result(run(ctx, a.id, a, timeout=a.timeout))
    raise AKError(f"unknown plan subcommand {sub}", "create|add|show|export-group|run", "agentkit plan show",
                  code="AK-USAGE")
