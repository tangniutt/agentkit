# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 6: the retro loop. Both halves are off by default.

(a) ``correct`` -- an error-class tracker. A class is a stable key read from the task records
    that already exist (``events-<tid>.jsonl``, ``task.json``, ``report.json``):

      * ``code:<AK-CODE>@<component>``  an error code and where it fired (step numbers dropped)
      * ``flag:<name>``                 an anti-cheat / suspicious flag on the verifier's report
      * ``brake:<name>``                a brake fired (``core_edit_brake``, ``stalled``, ``stuck``)

    When one class shows up on two or more DISTINCT tasks, ONE structural-guard task brief is
    drafted under ``.agentkit/corrections/cp_<hash>.json`` with the evidence task ids. The brief's
    order is fixed: guard/test first, code fix second, docs last. It is a draft only: never
    dispatched, never accepted, never rewritten (a class proposes once; dedupe is by its key).
    Transient infra codes (rate limits, timeouts, budget, cancellation, turn-limit checkpoints)
    are not structural and never form a class. Switch: ``[retro] correct = true``.

(b) ``hypotheses`` -- a finished task (or a group's tasks) becomes a list of falsifiable
    hypotheses ``{claim, evidence, how_to_test, status: "untested"}``. A retro produces
    hypotheses, not memory: this path is read-only and never writes memory, provenance,
    scratchpad or anything else. Switch: ``[retro] hypotheses = true``.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Optional

from .core import AKError, atomic_write

PROPOSAL_SCHEMA = "correction-proposal/v1"
HYPOTHESES_SCHEMA = "retro-hypotheses/v1"
MIN_TASKS = 2
ORDER = ("guard", "fix", "docs")
# Not structural: infra / quota / budget / operator stops. They never form a class.
TRANSIENT = frozenset({
    "AK-MODEL-429", "AK-MODEL-TIMEOUT", "AK-MODEL-NETWORK", "AK-MODEL-UNAVAILABLE", "AK-MODEL-KEYENV",
    "AK-MODEL-AUTH", "AK-TASK-CANCELLED", "AK-TURN-LIMIT", "AK-BUDGET", "AK-DISK-FULL",
    "AK-SANDBOX-UNAVAILABLE",
})
BRAKE_EVENTS = ("core_edit_brake", "stalled")
PROSE_ZONES = ("docs", "decisions", "procedures")
MAX_HYPOTHESES = 12


def settings(cfg: Optional[dict]) -> dict:
    raw = (cfg or {}).get("retro") if isinstance((cfg or {}).get("retro"), dict) else {}
    return {"correct": raw.get("correct") is True, "hypotheses": raw.get("hypotheses") is True}


# ---------------------------------------------------------------- task records (read-only)


def _json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _events(root: Path, tid: str) -> list:
    out = []
    try:
        with open(root / ".agentkit" / "logs" / f"events-{tid}.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("run_id") == tid:
                    out.append(rec)
    except OSError:
        pass
    return out


def _component(c) -> str:
    """Stable 'where': the component without step numbers (``tool:edit#12`` -> ``tool:edit``)."""
    s = str(c or "-").split("#", 1)[0].strip()
    return re.sub(r"\d+$", "", s) or "-"


def task_ids(root: Path) -> list:
    d = Path(root) / ".agentkit" / "tasks"
    try:
        return sorted(p.name for p in d.iterdir() if (p / "task.json").is_file())
    except OSError:
        return []


def task_classes(root: Path, tid: str) -> dict:
    """class key -> list of evidence refs for one task. Pure read of existing records."""
    root = Path(root)
    d = root / ".agentkit" / "tasks" / tid
    t, rep = _json(d / "task.json"), _json(d / "report.json")
    out: dict = {}

    def add(key: str, ref: str) -> None:
        refs = out.setdefault(key, [])
        if ref not in refs:
            refs.append(ref)

    for e in _events(root, tid):
        code = e.get("error_code")
        if code and code not in TRANSIENT:
            add(f"code:{code}@{_component(e.get('component'))}", f"events:{tid}#{e.get('step', '-')}")
        if e.get("event") in BRAKE_EVENTS:
            add(f"brake:{e['event']}", f"events:{tid}#{e.get('step', '-')}")
    code = t.get("error_code")
    if code and code not in TRANSIENT:
        add(f"code:{code}@{_component(t.get('component'))}", f"task:{tid}")
    if t.get("stopped") == "stuck":
        add("brake:stuck", f"task:{tid}")
    for f in rep.get("suspicious") or []:
        if isinstance(f, dict) and f.get("flag"):
            add(f"flag:{f['flag']}", f"report:{tid}")
    return out


def error_classes(root: Path) -> dict:
    """class key -> sorted distinct task ids it occurred on, over every task record."""
    seen: dict = {}
    for tid in task_ids(root):
        for key in task_classes(root, tid):
            seen.setdefault(key, set()).add(tid)
    return {k: sorted(v) for k, v in sorted(seen.items())}


# ---------------------------------------------------------------- (a) correct: guard proposals


def corrections_dir(root: Path) -> Path:
    return Path(root) / ".agentkit" / "corrections"


def proposal_path(root: Path, key: str) -> Path:
    return corrections_dir(root) / f"cp_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]}.json"


def _brief(key: str, tids: list) -> dict:
    kind, _, what = key.partition(":")
    label = {"code": "error", "flag": "anti-cheat flag", "brake": "brake"}.get(kind, kind)
    goal = (f"Structural guard for the recurring {label} class {what} (seen on {len(tids)} tasks: "
            f"{', '.join(tids[:8])}). Do the steps in order: (1) add a regression test or structural "
            f"guard that fails on this class today; (2) fix the code until the guard passes; "
            f"(3) update docs last.")
    steps = [
        {"order": 1, "kind": "guard", "do": f"add a test/structural guard that reproduces {what} and fails before the fix"},
        {"order": 2, "kind": "fix", "do": "change the code so the new guard passes; do not weaken the guard"},
        {"order": 3, "kind": "docs", "do": "document the guard (errors.md / CHANGELOG) only after the fix is green"},
    ]
    return {"goal": goal, "order": list(ORDER), "steps": steps}


def correct_scan(root: Path, cfg: Optional[dict] = None, *, force: bool = False) -> dict:
    """Draft one proposal per class seen on >= MIN_TASKS distinct tasks. Off -> writes nothing.

    A class that already has a proposal file is never proposed again (dedupe by key hash)."""
    root = Path(root)
    if not force and not settings(cfg)["correct"]:
        return {"enabled": False, "proposed": [], "existing": []}
    proposed, existing = [], []
    for key, tids in error_classes(root).items():
        if len(tids) < MIN_TASKS:
            continue
        p = proposal_path(root, key)
        if p.exists():
            existing.append(p.stem)
            continue
        rec = {"schema": PROPOSAL_SCHEMA, "id": p.stem, "class": key, "evidence": {"tasks": tids},
               "brief": _brief(key, tids), "status": "draft", "dispatched": False, "accepted": False,
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(p, (json.dumps(rec, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8"))
        proposed.append(p.stem)
    return {"enabled": True, "proposed": proposed, "existing": existing}


def after_task(root: Path, cfg: Optional[dict]) -> None:
    """Hook at the end of a task's verification. Off (default) = a no-op; never raises."""
    try:
        if settings(cfg)["correct"]:
            correct_scan(root, cfg)
    except Exception:  # noqa: BLE001 -- a retro draft must never break verification
        pass


# ---------------------------------------------------------------- (b) retro: hypotheses only


def _group_tasks(gid: str) -> list:
    from . import groups

    try:
        state = groups.load_state(gid)
    except AKError:
        return []
    return [s.get("task_id") for s in (state.get("subtasks") or {}).values() if s.get("task_id")]


def _prose_tokens(root: Path, tid: str) -> int:
    man = _json(root / ".agentkit" / "tasks" / tid / "pack.json")
    return sum(int(k.get("tokens") or 0) for k in man.get("kept") or []
               if isinstance(k, dict) and k.get("zone") in PROSE_ZONES and not k.get("must"))


def _task_hypotheses(root: Path, tid: str) -> list:
    d = root / ".agentkit" / "tasks" / tid
    t, rep = _json(d / "task.json"), _json(d / "report.json")
    base = [f"task:{tid}"]
    if (rep.get("receipt") or {}).get("id"):
        base.append(f"receipt:{rep['receipt']['id']}")
    if (root / ".agentkit" / "retrospectives" / f"rp_{tid}.json").is_file():
        base.append(f"retrospective:rp_{tid}")
    verdict = rep.get("verdict") or t.get("verdict") or t.get("status") or "unknown"
    out = []
    for key, refs in task_classes(root, tid).items():
        kind, _, what = key.partition(":")
        if kind == "code":
            out.append({"claim": f"{what} is structural, not chance: a guard at its component removes it",
                        "evidence": refs, "how_to_test": {
                            "kind": "ablation", "do": "add the guard on a branch; replay the same tasks with and without it",
                            "metric": f"{what.split('@')[0]} count per run; resolve rate at equal compute"}})
        elif kind == "brake":
            out.append({"claim": f"brake {what} fired because the pack lacked task-ranked code context",
                        "evidence": refs, "how_to_test": {
                            "kind": "benchmark_arm", "arm_config": "[pack]\ncode_tokens = 400",
                            "metric": "rounds to first core edit; resolve rate vs baseline arm"}})
        elif kind == "flag":
            out.append({"claim": f"anti-cheat flag {what} marked a real shortcut, not a false alarm",
                        "evidence": refs, "how_to_test": {
                            "kind": "ablation", "do": "disable the rule on accepted tasks and on eval/cheats.py cases",
                            "metric": "false-positive vs caught-cheat counts"}})
    prose = _prose_tokens(root, tid)
    if prose:
        out.append({"claim": f"the {prose} tok of prose zones (docs/decisions/procedures) did not change the outcome ({verdict})",
                    "evidence": base + [f"pack:{tid}"], "how_to_test": {
                        "kind": "benchmark_arm", "arm_preset": "no-prose", "blind": True,
                        "metric": "resolve rate and tokens vs baseline arm (eval.swebench_lite_bench compare)"}})
    for h in out:
        h["evidence"] = list(dict.fromkeys(list(h["evidence"]) + base))
    return out


def hypotheses(root: Path, rid: str) -> dict:
    """Falsifiable hypotheses for one finished task or a group's tasks. Never writes anything."""
    root = Path(root)
    if rid.startswith("t") and (root / ".agentkit" / "tasks" / rid / "task.json").is_file():
        kind, tids = "task", [rid]
    else:
        kind, tids = "group", _group_tasks(rid)
    if not tids:
        raise AKError(f"no task records for '{rid[:40]}'", "retro reads finished task/group records",
                      "agentkit task status", code="AK-RETRO")
    merged: dict = {}
    for tid in tids:
        for h in _task_hypotheses(root, tid):
            cur = merged.get(h["claim"])
            if cur:
                cur["evidence"] = list(dict.fromkeys(cur["evidence"] + h["evidence"]))
            else:
                merged[h["claim"]] = h
    hs = []
    for i, h in enumerate(list(merged.values())[:MAX_HYPOTHESES], 1):
        hs.append({"id": f"h{i}", "claim": h["claim"], "evidence": h["evidence"],
                   "how_to_test": h["how_to_test"], "status": "untested"})
    return {"schema": HYPOTHESES_SCHEMA, "id": rid, "kind": kind, "tasks": tids, "hypotheses": hs}
