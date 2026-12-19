# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Memory curator: a proposal-only maintenance pass over the project memory store.

A dedicated model reviews task outcomes and the entries in .agentkit/memory/ and PROPOSES
add / update / delete actions. It never writes entries: proposals land in
.agentkit/curator/proposals/ and a human or manager applies one explicitly with
`agentkit memory curate --apply FILE`. The only code path that writes memory entries is
apply_proposal().
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from . import memory, tasks
from .core import AKError, Ctx, atomic_write, dumps
from .redact import redact_text
from .secretscan import scan as _secret_scan

BODY_CHARS = 400
# Reasoning models (DeepSeek-V4.1-Flash and peers) spend most of the output budget thinking before the
# JSON answer starts; 2000 starved the answer entirely (content empty, finish_reason=length), and 8000
# still starved it intermittently — reasoning length varies per run, and the installed-build check on
# 2026-12-09 saw two consecutive 8000-token generations end with empty content. 16000 gives the thinking
# plus the JSON answer real headroom (the provider accepts far more; the binding cap is time: at the
# observed ~45 tok/s a full 16000-token generation takes ~6 min, inside the gateway's 600 s relay cap).
# The ChatClient default (120 s) is far too short for that, so the curator passes its own timeout
# instead of changing the default for every caller.
MAX_TOKENS = 16000
CURATE_TIMEOUT = 480.0
SKILL_DESC_CHARS = 240
SKILL_FIELD_CHARS = 400
EVIDENCE = ("single", "verified")
CATEGORIES = memory.CATEGORIES
OBS_TYPES = ("correction", "thrashing", "repetition", "failure", "blind_spot")
CONFIDENCE = ("low", "medium", "high")
SKILL_OPS = ("add", "edit", "delete")
SKILLS_DIR = Path(__file__).resolve().parent / "skills"
# Window mode (tiered curation): the daily/weekly scheduled passes look at every task that finished
# inside a window instead of one task. The task list is capped so one busy week cannot flood the prompt.
MODES = ("light", "deep")
WINDOW_TASKS = 20

SYSTEM_PROMPT = """You are the memory curator for a coding agent's project memory store.
Review the entries and task evidence and propose maintenance actions. You also observe finished work for
skill-relevant signals and propose skill changes. You never change anything yourself: proposals only.

Memory rules:
- A failure lesson records the root-cause class [dispatch|worker-capability|harness|infrastructure|upstream],
  the exact dead end that was hit, and what not to retry.
- A success records only a REUSABLE recipe; otherwise propose nothing.
- Prefer update over add; delete entries that a newer entry supersedes.
- Every proposed entry carries evidence: "single" (seen once) or "verified" (reproduced).
- Do not invent memory ids; update/delete ids must exist in the inventory.
- Procedures: when thrashing or repetition shows a reusable sequence, propose an add with "kind": "procedure",
  "applies_to": [task types], and a body of: preconditions, numbered steps, the check that proves it worked.
  A procedure with 3+ evidence tasks may be proposed as a new skill (skill_suggestions).
- Track record (used = prompts that carried the entry, helped = of those, verified passes): used >= 5 and
  helped/used < 0.2 -> propose rewriting or deleting it; helped >= 3 -> propose pinning it.

Observation triggers (record only what the evidence shows):
(a) correction: the user or manager corrected an approach.
(b) thrashing: the same step needed 3+ tries; record the working path and the dead ends.
(c) repetition: a similar workflow succeeded a second time with no skill covering it -> new-skill candidate.
(d) failure: following an existing skill errored, was outdated, or misfired.
(e) blind_spot: the process itself missed something.

Recording principles: principles, not diary; state the why; never record one-off preferences, momentary
numbers (prices, quotas, versions) or any secret. "new: <candidate name>" is a skill that does not exist
yet and must not duplicate one in the skills inventory.
Language (C-23 rule 4): write every proposal, entry title, body, reason and note in English. Quote the
user's own words, code, error messages, paths and proper nouns instead of translating them.

Output ONLY a JSON object, no prose and no markdown fences:
{"actions": [{"op": "add|update|delete|noop", "id": "...", "category": "...", "title": "...",
  "body": "...", "evidence": "single|verified", "reason": "..."}],
 "observations": [{"skill": "<bundled name or 'new: <candidate>'>",
   "type": "correction|thrashing|repetition|failure|blind_spot", "what_happened": "...",
   "evidence": "<short excerpt or reference>", "proposed_change": "<section to add/edit/delete, and to what>",
   "scope": "<when it holds / does not hold>", "confidence": "low|medium|high",
   "evidence_grade": "single|verified"}],
 "skill_suggestions": [{"skill": "<bundled skill>", "op": "add|edit|delete", "change": "...",
   "reason": "...", "evidence": "...", "scope": "...", "confidence": "low|medium|high"}],
 "notes": "..."}"""

# One paragraph per window mode, appended to SYSTEM_PROMPT by system_prompt(). Task mode adds none.
MODE_PROMPTS = {
    "light": "Window mode (light, daily): several finished tasks are reviewed together. Focus on near-duplicates "
             "that only show across tasks (merge them), promoting today's observations into durable entries, "
             "refreshing the project pages, and flagging stale anchors. Do NOT propose deleting long-standing entries.",
    "deep": "Window mode (deep, weekly): full-library hygiene. On top of the light focus, propose demote or delete "
            "for entries with no recall evidence in this window or before it, refresh L0/L1 summaries, and suggest "
            "skills only when repeated occurrences across the window's tasks back them.",
}


def system_prompt(mode: Optional[str] = None) -> str:
    """SYSTEM_PROMPT plus the window-mode paragraph; task mode (no mode) is unchanged."""
    para = MODE_PROMPTS.get(mode or "")
    return SYSTEM_PROMPT + ("\n\n" + para if para else "")


def _utc_now() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _clip(text, n: int) -> str:
    s = str(text or "")
    return s if len(s) <= n else s[:n] + "…"


def _entry_brief(ctx: Ctx, m: dict) -> dict:
    return {
        "id": m.get("id", ""), "title": m.get("title", ""), "category": m.get("category", ""),
        "pinned": bool(m.get("pinned")), "dispatches": int(m.get("dispatches") or 0),
        "used": int(m.get("used") or 0), "helped": int(m.get("helped") or 0),
        "evidence": len(m.get("evidence") or []), "kind": m.get("kind") or "fact",
        "updated": m.get("updated"), "stale_anchors": memory.stale_anchors(ctx, m),
        "body": _clip(m.get("body", ""), BODY_CHARS),
    }


def _task_evidence(ctx: Ctx, task_id: str) -> dict:
    t = tasks.load(ctx.root, task_id)
    rep: dict = {}
    rp = tasks.tpath(ctx.root, task_id) / "report.json"
    if rp.exists():
        try:
            rep = json.loads(rp.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            rep = {}
    checks = [{"cmd": _clip(c.get("cmd", ""), 160), "result": c.get("result"), "why": _clip(c.get("why", ""), 160)}
              for c in (rep.get("checks") or []) if isinstance(c, dict)]
    report = {"verdict": rep.get("verdict"), "changed": (rep.get("changed") or [])[:20],
              "checks": checks[:12], "suspicious": rep.get("suspicious"), "cost": rep.get("cost"),
              "error": rep.get("error"), "why": _clip(rep.get("why", ""), 300), "stopped": rep.get("stopped")}
    return {
        # C-23 rule 4: the curator reads English first; the user's original stays in the task record.
        "id": task_id, "type": t.get("type"), "model": t.get("model"),
        "goal": _clip(t.get("goal_summary_en") or t.get("goal_original") or t.get("goal", ""), 800),
        "status": t.get("status"), "verdict": t.get("verdict"), "rounds": t.get("rounds"),
        "tokens": t.get("tokens"), "stopped": t.get("stopped"), "reason": _clip(t.get("reason", ""), 300),
        "report": report,
    }


def _skill_description(text: str) -> str:
    m = re.search(r"^---\s*$(.*?)^---\s*$", text, re.M | re.S)
    if m:
        dm = re.search(r"^description:\s*(.+)$", m.group(1), re.M)
        if dm:
            return _clip(dm.group(1).strip().strip('"\'')[:SKILL_DESC_CHARS], SKILL_DESC_CHARS)
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith(("#", "---")):
            return _clip(s, SKILL_DESC_CHARS)
    return ""


def _skills_inventory() -> list:
    """Bundled skills (name + first line of the description) so the curator can judge against what exists."""
    inv: list = []
    try:
        dirs = sorted(p for p in SKILLS_DIR.iterdir() if p.is_dir())
    except OSError:
        return inv
    for d in dirs:
        p = d / "SKILL.md"
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        inv.append({"name": d.name, "description": _skill_description(text)})
    return inv


_REL_RE = re.compile(r"^(\d{1,4})([mhdw])$")
_REL_SECS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
_STAMP_FMT = "%Y-%m-%dT%H:%M:%S"


def parse_since(value, now: Optional[float] = None) -> float:
    """Resolve a --since value ('30m', '24h', '7d', '2w', '2026-12-01', ISO time) to an epoch cutoff.

    Durations count back from now; a bare date means local midnight; an ISO time is used as given.
    """
    v = str(value or "").strip()
    if not v:
        raise AKError("--since needs a value", "use 30m / 24h / 7d / 2w, 2026-12-01, or an ISO time",
                      "agentkit memory curate --since 7d", code="AK-USAGE")
    m = _REL_RE.match(v.lower())
    if m:
        return (now if now is not None else time.time()) - int(m.group(1)) * _REL_SECS[m.group(2)]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        try:
            return time.mktime(time.strptime(v, "%Y-%m-%d"))
        except ValueError:
            pass
    v2 = v.replace(" ", "T").rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return time.mktime(time.strptime(v2[:19], fmt))
        except ValueError:
            continue
    raise AKError(f"invalid --since '{v}'", "use 30m / 24h / 7d / 2w, 2026-12-01, or an ISO time",
                  "agentkit memory curate --since 7d", code="AK-USAGE")


def _window_tasks(ctx: Ctx, since: float) -> tuple:
    """Task briefs for work that finished inside the window, newest first, capped at WINDOW_TASKS."""
    picked = []
    for t in tasks.all_tasks(ctx.root):
        # Ended and no longer resumable: paused/interrupted/stopped work is still in flight, not finished.
        if t.get("status") not in tasks.TERMINAL or t.get("status") in tasks.RESUMABLE:
            continue
        try:
            ended = float(t.get("ended") or 0)
        except (TypeError, ValueError):
            continue
        if ended >= since:
            picked.append((ended, t["id"]))
    picked.sort(reverse=True)
    ids = [tid for _, tid in picked]
    briefs = []
    for tid in ids[:WINDOW_TASKS]:
        try:
            briefs.append(_task_evidence(ctx, tid))
        except AKError:
            continue
    return briefs, max(0, len(ids) - WINDOW_TASKS)


def build_evidence(ctx: Ctx, task_id: Optional[str] = None, since: Optional[float] = None,
                   mode: Optional[str] = None) -> dict:
    """Entry inventory (bodies clipped), stale flags, bundled skills, and the task evidence.

    Task mode adds one task's report + outcome entry; window mode adds every task that finished
    inside the window as `window: {since, mode, tasks, truncated?}`.
    """
    entries = [_entry_brief(ctx, m) for m in memory.load_all(ctx)]
    ev: dict = {"entries": entries, "count": len(entries), "skills": _skills_inventory()}
    if since is not None:
        briefs, omitted = _window_tasks(ctx, since)
        win = {"since": time.strftime(_STAMP_FMT, time.localtime(since)), "mode": mode or "light",
               "tasks": briefs}
        if omitted:
            win["truncated"] = omitted
        ev["window"] = win
    elif task_id:
        ev["task"] = _task_evidence(ctx, task_id)
        try:
            ev["outcome"] = _entry_brief(ctx, memory.get(ctx, f"outcome-{task_id}"))
        except AKError:
            ev["outcome"] = None
    return ev


# ---------------------------------------------------------------- parsing / validation


def _parse_json(text: str):
    s = (text or "").strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else ""
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
        s = s.strip()
    try:
        return json.loads(s)
    except ValueError:
        pass
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        try:
            return json.loads(s[i:j + 1])
        except ValueError:
            pass
    return None


def _validate(entries: list, doc, skill_names=None) -> dict:
    """Split model output into executable actions and invalid ones; never raises on bad actions."""
    ids = {e.get("id") for e in entries}
    actions: list = []
    invalid: list = []
    seen_add: set = set()
    raw = doc.get("actions") if isinstance(doc, dict) else None
    for a in raw if isinstance(raw, list) else []:
        if not isinstance(a, dict):
            invalid.append({"action": a, "why": "action is not an object"})
            continue
        op = str(a.get("op") or "").strip().lower()
        reason = _clip(a.get("reason", ""), 300)
        if op == "noop":
            actions.append({"op": "noop", "id": a.get("id"), "reason": reason})
            continue
        if op not in ("add", "update", "delete"):
            invalid.append({"action": a, "why": f"unknown op '{op}'"})
            continue
        mid = a.get("id")
        if op in ("update", "delete"):
            if not isinstance(mid, str) or mid not in ids:
                invalid.append({"action": a, "why": f"no memory entry with id '{str(mid)[:60]}'"})
                continue
            if op == "delete":
                actions.append({"op": "delete", "id": mid, "reason": reason})
                continue
            if not any(a.get(k) not in (None, "") for k in ("title", "body", "category")):
                invalid.append({"action": a, "why": "update has no title, body or category"})
                continue
            if a.get("category") is not None and a.get("category") not in CATEGORIES:
                invalid.append({"action": a, "why": f"bad category '{a.get('category')}'"})
                continue
            actions.append({"op": "update", "id": mid, "title": a.get("title"), "body": a.get("body"),
                            "category": a.get("category"), "reason": reason})
            continue
        title, body = a.get("title"), a.get("body")
        if not isinstance(title, str) or not title.strip() or not isinstance(body, str) or not body.strip():
            invalid.append({"action": a, "why": "add needs a non-empty title and body"})
            continue
        cat = a.get("category") or "project-info"
        if cat not in CATEGORIES:
            invalid.append({"action": a, "why": f"bad category '{cat}'"})
            continue
        new_id = mid or memory.slugify(title)
        if new_id in ids or new_id in seen_add:
            invalid.append({"action": a, "why": f"id '{new_id}' already exists"})
            continue
        seen_add.add(new_id)
        evidence = a.get("evidence") if a.get("evidence") in EVIDENCE else "single"
        row = {"op": "add", "id": new_id, "category": cat, "title": title, "body": body,
               "evidence": evidence, "reason": reason}
        if a.get("kind") in memory.KINDS:
            row["kind"] = a["kind"]
        if isinstance(a.get("applies_to"), list):
            row["applies_to"] = [str(x)[:40] for x in a["applies_to"]][:8]
        actions.append(row)
    if skill_names is None:
        skill_names = {s["name"] for s in _skills_inventory()}
    skills, bad_skills = _validate_skill_suggestions(
        doc.get("skill_suggestions") if isinstance(doc, dict) else None, skill_names)
    observations, bad_obs = _validate_observations(doc.get("observations") if isinstance(doc, dict) else None,
                                                   skill_names)
    invalid += [{"kind": "skill", **i} for i in bad_skills] + [{"kind": "observation", **i} for i in bad_obs]
    notes = _clip(doc.get("notes", "") if isinstance(doc, dict) else "", 1000)
    return {"actions": actions, "invalid": invalid, "skill_suggestions": skills,
            "observations": observations, "notes": notes}


def _skill_field(obj: dict, key: str, n: int = SKILL_FIELD_CHARS, required: bool = False) -> Optional[str]:
    v = obj.get(key)
    if not isinstance(v, str) or (required and not v.strip()):
        return None if required else ""
    return _clip(v, n)


def _validate_skill_suggestions(raw, skill_names: set) -> tuple:
    """Full skill-change proposals. An edit/delete must name a bundled skill; an add must not collide."""
    out: list = []
    bad: list = []
    for s in raw if isinstance(raw, list) else []:
        if not isinstance(s, dict):
            bad.append({"action": s, "why": "skill proposal is not an object"})
            continue
        name = s.get("skill")
        if not isinstance(name, str) or not name.strip():
            bad.append({"action": s, "why": "skill proposal has no skill name"})
            continue
        name = name.strip()
        op = str(s.get("op") or "edit").strip().lower()
        target = name[4:].strip() if name.lower().startswith("new:") else name
        if op not in SKILL_OPS:
            bad.append({"action": s, "why": f"unknown skill op '{op}'"})
            continue
        change = _skill_field(s, "change", required=True)
        if change is None:
            bad.append({"action": s, "why": f"skill {op} proposal has no change"})
            continue
        if op in ("edit", "delete"):
            if target not in skill_names:
                bad.append({"action": s, "why": f"no bundled skill named '{_clip(target, 60)}'"})
                continue
        elif target in skill_names:
            bad.append({"action": s, "why": f"skill '{_clip(target, 60)}' already exists"})
            continue
        conf = s.get("confidence") if s.get("confidence") in CONFIDENCE else "low"
        out.append({"skill": target, "op": op, "change": change,
                    "reason": _skill_field(s, "reason"), "evidence": _skill_field(s, "evidence"),
                    "scope": _skill_field(s, "scope"), "confidence": conf})
    return out, bad


def _validate_observations(raw, skill_names: set) -> tuple:
    """Structured skill observations. Malformed ones are listed as invalid, never fatal."""
    out: list = []
    bad: list = []
    for o in raw if isinstance(raw, list) else []:
        if not isinstance(o, dict):
            bad.append({"action": o, "why": "observation is not an object"})
            continue
        name = o.get("skill")
        if not isinstance(name, str) or not name.strip():
            bad.append({"action": o, "why": "observation has no skill"})
            continue
        name = name.strip()
        otype = str(o.get("type") or "").strip().lower()
        if otype not in OBS_TYPES:
            bad.append({"action": o, "why": f"unknown observation type '{_clip(otype, 40)}'"})
            continue
        what = _skill_field(o, "what_happened", required=True)
        change = _skill_field(o, "proposed_change", required=True)
        if what is None or change is None:
            bad.append({"action": o, "why": "observation needs what_happened and proposed_change"})
            continue
        if name.lower().startswith("new:"):
            cand = name[4:].strip()
            if not cand:
                bad.append({"action": o, "why": "new: observation has no candidate name"})
                continue
            if cand in skill_names:
                bad.append({"action": o, "why": f"skill '{_clip(cand, 60)}' already exists"})
                continue
            name = f"new: {cand}"
        elif name not in skill_names:
            bad.append({"action": o, "why": f"no bundled skill named '{_clip(name, 60)}'"})
            continue
        conf = o.get("confidence") if o.get("confidence") in CONFIDENCE else "low"
        grade = o.get("evidence_grade") if o.get("evidence_grade") in EVIDENCE else "single"
        out.append({"skill": name, "type": otype, "what_happened": what,
                    "evidence": _skill_field(o, "evidence"), "proposed_change": change,
                    "scope": _skill_field(o, "scope"), "confidence": conf, "evidence_grade": grade})
    return out, bad


# ---------------------------------------------------------------- propose


def _resolve_spec(ctx: Ctx, model_name: Optional[str]):
    from .models import pick

    cfg = ctx.config or {}
    if model_name:
        return pick(cfg, model_name)
    mcfg = cfg.get("memory") if isinstance(cfg.get("memory"), dict) else {}
    name = mcfg.get("curator_model")
    return pick(cfg, str(name)) if name else pick(cfg)


def _proposal_path(ctx: Ctx, task_id: Optional[str]) -> Path:
    d = ctx.state("curator", "proposals")
    stem = _utc_now() + (f"-{task_id}" if task_id else "")
    p = d / f"{stem}.json"
    n = 1
    while p.exists():
        p = d / f"{stem}-{n}.json"
        n += 1
    return p


def propose(ctx: Ctx, task_id: Optional[str] = None, model_name: Optional[str] = None,
            client=None, since=None, mode: Optional[str] = None) -> dict:
    """Ask the curator model for maintenance actions and write them to a proposal file (never applies).

    `since` (a --since value or an epoch cutoff) switches to window mode over finished tasks;
    `mode` is the tier focus (light|deep). Without both, this is the single-task pass, unchanged.
    """
    cutoff = parse_since(since) if since is not None else None
    focus = (mode or "light") if cutoff is not None else None
    if focus is not None and focus not in MODES:
        raise AKError(f"unknown --mode '{focus}'", f"use one of {', '.join(MODES)}",
                      "agentkit memory curate --since 7d --mode light", code="AK-USAGE")
    if cutoff is not None:
        task_id = None  # window mode is authoritative; the CLI already refuses --task with --since
    ev = build_evidence(ctx, task_id, since=cutoff, mode=focus)
    spec = None
    if client is None:
        spec = _resolve_spec(ctx, model_name)
        from .models import ChatClient

        client = ChatClient(spec)
    messages = [{"role": "system", "content": system_prompt(focus)},
                {"role": "user", "content": dumps(ev)}]
    text = ""
    model_err = None
    parsed = None
    # One retry when the reply carries no parseable JSON (reasoning models occasionally return empty
    # content). An exception is a model_error and is recorded, not retried.
    for attempt in range(2):
        try:
            resp = client.chat(messages, timeout=CURATE_TIMEOUT, max_tokens=MAX_TOKENS)
            msg = (resp.get("choices") or [{}])[0].get("message") or {}
            text = str(msg.get("content") or "")
        except Exception as e:  # model failure: keep the evidence, do not crash the supervisor
            text = ""
            model_err = _clip(e, 300)
            break
        parsed = _parse_json(text)
        if parsed is not None or attempt == 1:
            break
    skill_names = {s["name"] for s in ev["skills"]}
    norm = _validate(ev["entries"], parsed, skill_names)
    by_op = {op: sum(1 for a in norm["actions"] if a["op"] == op) for op in ("add", "update", "delete", "noop")}
    doc = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "task": task_id, "model": (spec.name if spec else None),
        "actions": [_redact_action(a) for a in norm["actions"]],
        "invalid": [{"why": _clip(i["why"], 300), **({"kind": i["kind"]} if i.get("kind") else {}),
                     "action": _redact_obj(i["action"])} for i in norm["invalid"]],
        "observations": [_redact_obj(o) for o in norm["observations"]],
        "skill_suggestions": [_redact_obj(s) for s in norm["skill_suggestions"]],
        "notes": redact_text(norm["notes"]),
    }
    if cutoff is not None:
        doc["window"] = {"since": ev["window"]["since"], "mode": focus,
                         "tasks": len(ev["window"]["tasks"])}
        if ev["window"].get("truncated"):
            doc["window"]["truncated"] = ev["window"]["truncated"]
    if parsed is None:
        doc["parse_error"] = "model output was not a JSON object"
        doc["raw"] = redact_text(text)[:2000]
    if model_err:
        doc["model_error"] = redact_text(model_err)
    path = _proposal_path(ctx, task_id)
    atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"))
    out = {"proposal": ctx.rel(path), "actions": len(norm["actions"]), "invalid": len(norm["invalid"]),
           "by_op": by_op, "observations": len(norm["observations"]),
           "skill_suggestions": len(norm["skill_suggestions"]),
           "parse_error": parsed is None, "requires_apply": True}
    if model_err:
        out["model_error"] = redact_text(model_err)
    return out


# ---------------------------------------------------------------- project pages (C-22 5.1)

_CONSTRAINT_RE = re.compile(r"(hard constraint|constraint|must|never|always|only|硬约束|必须|禁止|不得|只能)", re.I)
_REJECT_RE = re.compile(r"(rejected|reject|do not use|don't use|否决|弃用|不要用|放弃)", re.I)
_VERIFY_RE = re.compile(r"(pytest|npm test|cargo test|go test|make test|--check|verify|check command|验收|测试命令)", re.I)


def _page_lines(entries: list, pick, limit_tokens: int) -> tuple:
    from .tokens import estimate

    lines, sources = [], []
    for m in entries:
        for raw in [m.get("title", "")] + str(m.get("body", "")).splitlines():
            ln = " ".join(raw.strip("-*• ").split())
            if not ln or not pick(m, ln):
                continue
            row = f"- {ln[:200]} ({m['id']})"
            if row in lines:
                continue
            if estimate("\n".join(lines + [row])) > limit_tokens:
                return lines, sources
            lines.append(row)
            if m["id"] not in sources:
                sources.append(m["id"])
    return lines, sources


def build_pages(ctx: Ctx) -> list:
    """Deterministic page drafts from the current entries; every line cites its source memory id."""
    mems = [m for m in memory.load_all(ctx) if not m.get("superseded_by") and memory.recallable(m, ctx)]
    dec = [m for m in mems if m.get("category") == "decisions" or m.get("kind") == "decision"]
    conv = [m for m in mems if m.get("category") in ("conventions", "lessons")]
    info = [m for m in mems if m.get("category") in ("project-info", "tools-models")]
    pages = []
    specs = {
        "constraints": (dec + conv, lambda m, ln: bool(_CONSTRAINT_RE.search(ln)) and not _REJECT_RE.search(ln)),
        "rejected": (dec + conv + [m for m in mems if m.get("category") == "lessons"],
                     lambda m, ln: bool(_REJECT_RE.search(ln))),
        "verification": (mems, lambda m, ln: bool(_VERIFY_RE.search(ln))),
        "architecture": (info, lambda m, ln: ln == " ".join(str(m.get("abstract") or m.get("title") or "").split())
                         or ln.startswith(("- ", "when ")) or len(ln) > 30),
    }
    for pid in memory.PAGES:
        src, pick = specs[pid]
        lines, sources = _page_lines(src, pick, memory.PAGE_TOKENS)
        if lines:
            pages.append({"id": pid, "body": f"# {pid}\n" + "\n".join(lines), "sources": sources})
    return pages


def propose_pages(ctx: Ctx) -> dict:
    pages = build_pages(ctx)
    doc = {"created_at": _utc_now(), "task": None, "model": None, "source": "pages", "actions": [], "invalid": [],
           "observations": [], "skill_suggestions": [], "pages": [_redact_obj(p) for p in pages],
           "notes": "project pages drafted from memory entries; review, then apply"}
    path = _proposal_path(ctx, "pages")
    atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"))
    from .tokens import estimate

    return {"proposal": ctx.rel(path), "source": "pages",
            "pages": {p["id"]: estimate(p["body"]) for p in pages}, "requires_apply": True,
            "next": f"agentkit memory curate --apply {ctx.rel(path)}"}


def _redact_obj(obj):
    if isinstance(obj, dict):
        return {k: _redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_obj(v) for v in obj]
    return redact_text(_secret_scan(obj)[0]) if isinstance(obj, str) else obj


def _redact_action(a: dict) -> dict:
    return _redact_obj({k: v for k, v in a.items() if v is not None})


# ---------------------------------------------------------------- apply


def _readable(ctx: Ctx, path: str) -> Path:
    p = Path(os.path.expanduser(str(path)))
    if not p.is_absolute():
        p = ctx.cwd / p
    real = Path(os.path.abspath(str(p))).resolve(strict=False)
    if real != ctx.root and ctx.root not in real.parents:
        raise AKError(f"proposal outside repo root: {path}", f"paths are limited to {ctx.root}",
                      "agentkit memory list", code="AK-MEMORY")
    return real


def _proposal_origin(ctx: Ctx, doc: dict) -> tuple:
    """The evidence task behind a proposal and whether that task was accepted."""
    def accepted(tid: str) -> bool:
        try:
            t = tasks.load(ctx.root, str(tid))
        except AKError:
            return False
        return bool(t.get("accepted"))

    tid = doc.get("task")
    if isinstance(tid, str) and tid:
        return tid, accepted(tid)
    window = doc.get("window") if isinstance(doc.get("window"), dict) else {}
    rows = window.get("tasks") if isinstance(window.get("tasks"), list) else []
    ids = [str(r.get("id")) for r in rows if isinstance(r, dict) and r.get("id")]
    if ids:
        return "curator-window", all(accepted(i) for i in ids)
    # Page drafts and other host-derived proposals have no unaccepted task behind them.
    return None, True


def apply_proposal(ctx: Ctx, path: str) -> dict:
    """Execute the valid actions of a proposal file. The only code path that writes memory entries."""
    p = _readable(ctx, path)
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AKError(f"no proposal at {path}", "run agentkit memory curate first", "agentkit memory curate",
                      code="AK-MEMORY")
    except (ValueError, UnicodeError):
        raise AKError("proposal is not valid JSON", "apply the file written by agentkit memory curate",
                      "agentkit memory curate", code="AK-MEMORY")
    if not isinstance(doc, dict):
        raise AKError("proposal is not a JSON object", "apply the file written by agentkit memory curate",
                      "agentkit memory curate", code="AK-MEMORY")
    norm = _validate([_entry_brief(ctx, m) for m in memory.load_all(ctx)], doc)
    applied, skipped = [], [{"op": i.get("action", {}).get("op") if isinstance(i.get("action"), dict) else None,
                             "why": i["why"]} for i in norm["invalid"]]
    # The guard used to live only in eval/. Wire it into the real apply path: a flagged action
    # is skipped with a named reason, never silently applied. No corpus means no evidence, which
    # is recorded on the proposal rather than guessed.
    try:
        from . import curator_guard as G

        guard = G.check_store(ctx, p)
    except Exception:  # noqa: BLE001 -- a missing/broken corpus must not corrupt a valid apply
        guard = {"available": False, "reason": "guard-error"}
    doc["guard"] = guard
    flagged = {str(f.get("id")) for f in (guard.get("findings") or [])
               if isinstance(f, dict) and f.get("id")} if guard.get("available") else set()
    origin_task, source_accepted = _proposal_origin(ctx, doc)
    for a in norm["actions"]:
        op = a["op"]
        if a.get("id") in flagged:
            kinds = [f.get("kind") for f in guard.get("findings") or []
                     if isinstance(f, dict) and f.get("id") == a.get("id")]
            skipped.append({"op": op, "id": a.get("id"), "why": "guard:" + ",".join(sorted(str(k) for k in kinds))})
            continue
        if op == "noop":
            skipped.append({"op": "noop", "id": a.get("id"), "why": "noop"})
            continue
        try:
            if op == "add":
                # A curator entry derived from an unaccepted task is worker output: it stays
                # provisional until that task is accepted. Host/page proposals stay promoted.
                provisional = not source_accepted
                m = memory.add(ctx, a["title"], a["body"], a["category"], mid=a["id"], source="curator",
                               kind=a.get("kind"), applies_to=a.get("applies_to"),
                               provisional=provisional,
                               task=(origin_task if provisional and origin_task else None),
                               evidence_task=(origin_task if source_accepted and origin_task else None))
            else:
                from . import provenance

                trusted = provenance.trust(ctx, "memory", str(a["id"])) == provenance.PROMOTED
                if not source_accepted and trusted:
                    skipped.append({"op": op, "id": a.get("id"), "why": "unaccepted-task-cannot-write-trusted-memory"})
                    continue
                if op == "update":
                    m = memory.update_entry(ctx, a["id"], title=a.get("title"), body=a.get("body"),
                                            category=a.get("category"))
                else:
                    mp = memory._memory_path(ctx, a["id"])
                    if not mp.exists():
                        raise AKError(f"no memory '{a['id']}'", "it disappeared since the proposal was written", None,
                                      code="AK-MEMORY")
                    mp.unlink()
        except (AKError, OSError) as e:
            skipped.append({"op": op, "id": a.get("id"), "why": _clip(e, 200)})
            continue
        row = {"op": op, "id": a.get("id")}
        if op in ("add", "update") and m.get("masked"):
            row["masked"] = m["masked"]
        applied.append(row)
    pages_written = []
    for pg in doc.get("pages") or []:
        if isinstance(pg, dict) and pg.get("id") in memory.PAGES and isinstance(pg.get("body"), str):
            memory.write_page(ctx, pg["id"], pg["body"], [str(x) for x in pg.get("sources") or []])
            pages_written.append(pg["id"])
    doc["applied_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    doc["applied"] = len(applied)
    doc["skipped_count"] = len(skipped)
    atomic_write(p, json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"))
    return {"proposal": ctx.rel(p), "applied": len(applied), "skipped": len(skipped),
            "actions": applied, "skipped_actions": skipped, "applied_at": doc["applied_at"],
            "guard": {"available": guard.get("available"), "verdict": guard.get("verdict")},
            **({"pages": pages_written} if pages_written else {})}
