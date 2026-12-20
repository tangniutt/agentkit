# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 3: the intake chain and the immutable intent record.

Chain (fixed order; each run is one entry in the record's ``steps`` log):

  repo      查仓库 -- deterministic repo search (``evidence`` index/rank + file checks) answers what
            the code can answer; every answer is a ``repo_facts`` entry with file:line evidence
  grill     盘问 -- only the questions the repo could NOT answer become owner ``questions``
  sharpen   深入理解 -- may add requirements (``added_by_sharpen``); runs before confirmation and
            every addition is listed in the restatement for the owner to approve. Strong-model step
  reframe   对齐术语 -- maps brief words onto the repo's own identifiers (``terms``)
  restate   复述 -- one plain restatement: goal, facts, answers, terms, assumptions, additions
  confirm   owner 确认门 -- human only (a worker process is refused, P0-B pattern); freezes the version

Small briefs skip the chain (graded routing via ``tiers.route``: tiers in ``[intake] skip_tiers``,
default ``["direct"]``): the record goes straight to a restatement of the brief, still behind the
confirmation gate.

Store: ``.agentkit/intents/<id>/v<N>.json``; ``sha256`` covers the canonical record without itself.
A confirmed version is immutable: answer/restate/save on it fail ``AK-INTENT-IMMUTABLE``; a change
is a new version (``intake start --from ID``) whose ``parent`` names the old version and sha256.
Downstream (``task create --intent ID``) stores ``{id, version, sha256}`` and never rewrites it.

Tokens: a step that calls a model records the client's reported ``usage`` (prompt/completion);
a deterministic step, or a model reply without usage, records ``tokens: null`` -- never 0.
Off by default (``[intake] enabled = false``): the commands refuse and nothing is written.
The chain shape follows pstack (Lauren Tan) and mattpocock/skills (both MIT); ideas only, no code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Callable, Optional

from .core import AKError, Ctx, Result, atomic_write

SCHEMA = "agentkit-intent/v1"
CHAIN = ("repo", "grill", "sharpen", "reframe", "restate", "confirm")
STRONG_STEPS = ("sharpen", "spec")  # spec belongs to queue item 4; flagged here so both share one rule
MAX_QUESTIONS = 5
_ID = re.compile(r"^i[0-9a-f]{6}$")
_DONE = re.compile(r"\b(test|tests|pytest|check|assert|passes|fails)\b|测试|验收|断言", re.I)
_CLI = re.compile(r"(?<!\w)--[a-z][\w-]+|\bcommand\b|\bcli\b|命令", re.I)
_WORD = re.compile(r"[A-Za-z]{4,}")
_STOP = {"that", "this", "with", "from", "when", "into", "make", "should", "would", "there", "their",
         "then", "than", "also", "only", "each", "every", "have", "does", "file", "files", "code",
         "fix", "add", "the", "and", "for", "where", "which", "after", "before", "about", "used"}

# Test seam: a callable ``(spec) -> client`` with ``.chat(messages) -> dict``. None = models.ChatClient.
CLIENT_FACTORY: Optional[Callable] = None


# ---------------------------------------------------------------- config

def settings(cfg: dict) -> dict:
    raw = (cfg or {}).get("intake")
    raw = raw if isinstance(raw, dict) else {}
    skip = raw.get("skip_tiers")
    return {"enabled": raw.get("enabled") is True,
            "strong_model": str(raw.get("strong_model") or ""),
            "skip_tiers": list(skip) if isinstance(skip, list) else ["direct"]}


def require_enabled(cfg: dict) -> dict:
    s = settings(cfg)
    if not s["enabled"]:
        raise AKError("intake is off", "the intake chain is opt-in",
                      "set [intake] enabled = true in .agentkit/config.toml", code="AK-CONFIG")
    return s


# ---------------------------------------------------------------- store

def _dir(root: Path, iid: str) -> Path:
    if not _ID.match(str(iid or "")):
        raise AKError(f"unknown intent '{iid}'", "intent ids look like i1a2b3c", "agentkit intake start 'brief'",
                      code="AK-INTENT-UNKNOWN")
    return Path(root) / ".agentkit" / "intents" / iid


def digest(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def versions(root: Path, iid: str) -> list:
    d = _dir(root, iid)
    return sorted(int(p.stem[1:]) for p in d.glob("v*.json") if p.stem[1:].isdigit()) if d.is_dir() else []


def load(root: Path, iid: str, version: Optional[int] = None) -> dict:
    vs = versions(root, iid)
    if not vs or (version is not None and version not in vs):
        raise AKError(f"unknown intent '{iid}'" + (f" v{version}" if version else ""), "",
                      "agentkit intake start 'brief'", code="AK-INTENT-UNKNOWN")
    return json.loads((_dir(root, iid) / f"v{version or vs[-1]}.json").read_text(encoding="utf-8"))


def _write(root: Path, rec: dict) -> dict:
    p = _dir(root, rec["id"]) / f"v{rec['version']}.json"
    if p.exists() and json.loads(p.read_text(encoding="utf-8")).get("status") == "confirmed":
        raise AKError(f"intent {rec['id']} v{rec['version']} is confirmed and immutable",
                      "confirmed intents are never rewritten; a change is a new version",
                      f"agentkit intake start --from {rec['id']} 'changed brief'", code="AK-INTENT-IMMUTABLE")
    rec["sha256"] = digest(rec)
    atomic_write(p, (json.dumps(rec, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8"))
    return rec


def _editable(rec: dict) -> None:
    if rec.get("status") == "confirmed":
        raise AKError(f"intent {rec['id']} v{rec['version']} is confirmed and immutable",
                      "confirmed intents are never rewritten; a change is a new version",
                      f"agentkit intake start --from {rec['id']} 'changed brief'", code="AK-INTENT-IMMUTABLE")


def verified(root: Path, iid: str, version: Optional[int] = None) -> dict:
    """The confirmed record downstream may reference: status confirmed and sha256 intact."""
    rec = load(root, iid, version)
    if rec.get("status") != "confirmed":
        raise AKError(f"intent {iid} v{rec['version']} is not confirmed", "only an owner-confirmed intent "
                      "can feed a task", f"agentkit intake restate {iid}; then the owner runs agentkit intake "
                      f"confirm {iid}", code="AK-INTENT-UNCONFIRMED")
    if rec.get("sha256") != digest(rec):
        raise AKError(f"intent {iid} v{rec['version']} changed after confirmation", "sha256 mismatch",
                      f"agentkit intake start --from {iid}", code="AK-INTENT-IMMUTABLE")
    return rec


def ref(rec: dict) -> dict:
    return {"id": rec["id"], "version": rec["version"], "sha256": rec["sha256"]}


# ---------------------------------------------------------------- steps

def _step(rec: dict, name: str, *, model: Optional[str] = None, tokens=None, **extra) -> None:
    row = {"step": name, "at": round(time.time(), 3), "strong": name in STRONG_STEPS,
           "model": model, "tokens": tokens}
    row.update(extra)
    rec["steps"].append(row)


def repo_step(ctx: Ctx, brief: str) -> tuple:
    """查仓库: answer what the repository can. Returns ``(facts, unanswered)``; both deterministic."""
    from . import evidence as EV, tiers as TR

    bare = TR._URL.sub(" ", brief)
    facts, open_qs = [], []
    chunks = EV.index(ctx)
    for p in sorted({p for p in TR._PATH.findall(bare) if "." in p.rsplit("/", 1)[-1]}):
        if (ctx.root / p).is_file():
            facts.append({"question": f"Does {p} exist?", "answer": f"yes: {p}", "evidence": [p]})
        else:
            open_qs.append(f"{p} is not in the repository: which file do you mean, or is it new?")
    for raw in sorted(set(TR._IDENT.findall(bare))):
        name = raw.strip("`").rstrip("()")
        if not name or "/" in name or TR._PATH.fullmatch(name):
            continue  # a path: the path loop above owns it
        hit = next((c for c in chunks if c["symbol"].split(".")[-1] == name), None)
        if hit is None:
            rx = re.compile(r"\b" + re.escape(name) + r"\b")
            hit = next((c for c in chunks if rx.search(c["text"])), None)
        if hit is not None:
            loc = f"{hit['path']}:{hit['start']}-{hit['end']}"
            facts.append({"question": f"Where is {name}?", "answer": loc, "evidence": [loc]})
        else:
            open_qs.append(f"`{name}` is not in the repository: what is it, or should it be created?")
    strong = EV.rank_with_scores(brief, chunks, arms=("symbol", "path"))
    if strong:
        locs = [f"{chunks[i]['path']}:{chunks[i]['start']}-{chunks[i]['end']}" for i, _ in strong[:3]]
        facts.append({"question": "Where in the code does this live?", "answer": ", ".join(locs), "evidence": locs})
    elif not any(f["question"].startswith("Where is") for f in facts):
        open_qs.append("Where in the code should this change live (file, module or command)?")
    return facts, open_qs


def grill_step(brief: str, route: dict, unanswered: list) -> tuple:
    """盘问: owner questions = what the repo left open + what only the owner can decide."""
    qs = list(unanswered)
    assumptions = []
    if route.get("signals", {}).get("clarify"):
        qs.insert(0, f"The brief says {route['signals']['clarify']!r}: which concrete behaviour do you want?")
    if _DONE.search(brief):
        assumptions.append("done = the named test/check passes")
    else:
        qs.append("What observable result means done (a test, a command, an output)?")
    return [{"id": f"q{i + 1}", "text": t, "answer": None} for i, t in enumerate(qs[:MAX_QUESTIONS])], assumptions


def _sharpen_rules(brief: str, route: dict, answers: str) -> list:
    text = brief + "\n" + answers  # owner words only: question templates must not trigger a rule
    out = []
    if not _DONE.search(text):
        out.append("Add a regression test that fails before the change and passes after it.")
    if _CLI.search(text):
        out.append("Update the CLI manual/docs for the changed command or flag.")
    if route.get("tier") in ("plan", "design"):
        out.append("Deliver in slices, each independently verifiable.")
    return out


def _model_client(cfg: dict, alias: str):
    if not alias:
        return None, None
    from . import models as M

    spec = M.all_models(cfg).get(alias)
    if spec is None:
        return None, None
    if CLIENT_FACTORY is not None:
        return CLIENT_FACTORY(spec), spec
    if spec.key_env and not os.environ.get(spec.key_env):
        return None, None
    return M.ChatClient(spec, retries=0), spec


def _measured(resp: dict):
    u = resp.get("usage") if isinstance(resp, dict) else None
    if not isinstance(u, dict) or u.get("prompt_tokens") is None or u.get("completion_tokens") is None:
        return None
    tin, tout = int(u["prompt_tokens"]), int(u["completion_tokens"])
    return {"in": tin, "out": tout, "total": tin + tout}


def sharpen_step(cfg: dict, rec: dict) -> None:
    """深入理解 (strong model when configured). Additions are listed for owner approval at restate."""
    answers = "\n".join(f"{q['text']} -> {q['answer']}" for q in rec["questions"])
    added = _sharpen_rules(rec["brief"], rec["route"], "\n".join(str(q["answer"]) for q in rec["questions"]))
    alias = settings(cfg)["strong_model"]
    client, spec = _model_client(cfg, alias)
    if client is None:
        rec["added_by_sharpen"] = added
        _step(rec, "sharpen", source="deterministic", requested_model=alias or None)
        return
    prompt = ("Sharpen this coding brief. Reply with a JSON list (max 3) of short extra requirements the "
              "owner has not stated but likely needs; [] if none.\nBrief: " + rec["brief"] +
              "\nOwner answers:\n" + answers + "\nRepo facts: " +
              "; ".join(f"{f['question']} {f['answer']}" for f in rec["repo_facts"]))
    try:
        resp = client.chat([{"role": "user", "content": prompt}])
    except Exception as e:  # noqa: BLE001 -- the deterministic fallback must always produce a result
        rec["added_by_sharpen"] = added
        _step(rec, "sharpen", source="deterministic", requested_model=alias, error=type(e).__name__)
        return
    tokens = _measured(resp)
    try:
        content = str(resp["choices"][0]["message"].get("content") or "")
        extra = json.loads(content[content.index("["):content.rindex("]") + 1])
        extra = [" ".join(str(x).split())[:200] for x in extra if str(x).strip()][:3]
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        extra = []
    rec["added_by_sharpen"] = added + [x for x in extra if x not in added]
    _step(rec, "sharpen", source="model", model=spec.name, tokens=tokens)


def reframe_step(ctx: Ctx, rec: dict) -> None:
    """对齐术语: brief words -> the repo's own identifiers (by symbol-name parts)."""
    from . import evidence as EV

    syms = sorted({c["symbol"].split(".")[-1] for c in EV.index(ctx) if c["symbol"]})
    exact = {x.lower() for x in syms}
    terms = []
    for w in dict.fromkeys(x.lower() for x in _WORD.findall(rec["brief"])):
        if w in _STOP or w in exact:  # already the repo's own word
            continue
        hit = next((s for s in syms if w in EV._split_ident(s) and s.lower() != w), None)
        if hit:
            terms.append({"term": w, "repo_term": hit})
        if len(terms) >= 5:
            break
    rec["terms"] = terms
    _step(rec, "reframe", source="deterministic")


def restatement(rec: dict) -> str:
    lines = [f"Goal: {rec['brief']}"]
    lines += [f"Repo: {f['question']} {f['answer']}" for f in rec["repo_facts"]]
    lines += [f"Owner: {q['text']} -> {q['answer']}" for q in rec["questions"]]
    lines += [f"Term: '{t['term']}' = {t['repo_term']}" for t in rec.get("terms") or []]
    lines += [f"Assume: {x}" for x in rec["assumptions"]]
    if rec["added_by_sharpen"]:
        lines.append("Added by sharpen (approve by confirming):")
        lines += [f"+ {x}" for x in rec["added_by_sharpen"]]
    return "\n".join(lines)


# ---------------------------------------------------------------- chain operations

def start(ctx: Ctx, brief: str, *, from_id: str = "") -> dict:
    from . import tiers as TR

    s = require_enabled(ctx.config)
    brief = str(brief or "").strip()
    root = ctx.root
    parent, old_answers = None, {}
    if from_id:
        prev = verified(root, from_id)
        brief = brief or prev["brief"]
        iid, version = from_id, prev["version"] + 1
        parent = {"version": prev["version"], "sha256": prev["sha256"]}
        old_answers = {q["text"]: q["answer"] for q in prev["questions"]}
    else:
        iid = "i" + secrets.token_hex(3)
        while (root / ".agentkit" / "intents" / iid).exists():
            iid = "i" + secrets.token_hex(3)
        version = 1
    if not brief:
        raise AKError("intake needs a brief", "", "agentkit intake start 'add --dry-run to sync'", code="AK-USAGE")
    route = TR.route(brief)
    rec = {"schema": SCHEMA, "id": iid, "version": version, "status": "draft", "parent": parent,
           "brief": brief, "route": {"tier": route["tier"], "rule": route["rule"]}, "chain": "full",
           "steps": [], "repo_facts": [], "questions": [], "assumptions": [], "added_by_sharpen": [],
           "terms": [], "restatement": None, "confirmed": None, "created": round(time.time(), 3)}
    if route["tier"] in s["skip_tiers"]:
        rec["chain"] = "skipped"
        rec["restatement"] = f"Goal: {brief}"
        _step(rec, "restate", source="deterministic", skipped_by_tier=route["tier"])
        return _write(root, rec)
    facts, unanswered = repo_step(ctx, brief)
    rec["repo_facts"] = facts
    _step(rec, "repo", source="deterministic", answered=len(facts))
    rec["questions"], rec["assumptions"] = grill_step(brief, route, unanswered)
    for q in rec["questions"]:
        if old_answers.get(q["text"]):
            q["answer"] = old_answers[q["text"]]
    _step(rec, "grill", source="deterministic", asked=len(rec["questions"]))
    return _write(root, rec)


def answer(ctx: Ctx, iid: str, qid: str, text: str) -> dict:
    require_enabled(ctx.config)
    rec = load(ctx.root, iid)
    _editable(rec)
    q = next((q for q in rec["questions"] if q["id"] == qid), None)
    if q is None or not str(text or "").strip():
        raise AKError(f"no question {qid!r} on intent {iid}" if q is None else "answer needs text",
                      "", f"agentkit intake show {iid}", code="AK-USAGE")
    q["answer"] = " ".join(str(text).split())
    rec["restatement"] = None  # an answer invalidates any earlier restatement
    return _write(ctx.root, rec)


def restate(ctx: Ctx, iid: str) -> dict:
    require_enabled(ctx.config)
    rec = load(ctx.root, iid)
    _editable(rec)
    if rec["chain"] == "skipped":
        return rec
    open_qs = [q["id"] for q in rec["questions"] if not q["answer"]]
    if open_qs:
        raise AKError(f"intent {iid} has open questions: {', '.join(open_qs)}", "the owner answers first",
                      f"agentkit intake answer {iid} {open_qs[0]} '...'", code="AK-INTENT-UNCONFIRMED")
    sharpen_step(ctx.config, rec)
    reframe_step(ctx, rec)
    rec["restatement"] = restatement(rec)
    _step(rec, "restate", source="deterministic")
    return _write(ctx.root, rec)


def confirm(ctx: Ctx, iid: str, *, actor: str) -> dict:
    """The owner confirmation gate. Human only; a worker process is refused whatever it claims."""
    from .tasks import WORKER_TASK_ENV

    require_enabled(ctx.config)
    if os.environ.get(WORKER_TASK_ENV):
        raise AKError(f"intent {iid} cannot be confirmed from a worker process",
                      "only the owner confirms an intent (a same-uid worker could unset "
                      f"{WORKER_TASK_ENV}; this is a deliberate-act barrier)", None, code="AK-SELF-ACCEPT")
    if actor != "human":
        raise AKError("intent confirmation is human-only", f"actor {actor!r} may not confirm",
                      f"the owner runs agentkit intake confirm {iid}", code="AK-SELF-ACCEPT")
    rec = load(ctx.root, iid)
    _editable(rec)
    if not rec.get("restatement"):
        raise AKError(f"intent {iid} has no current restatement", "the owner confirms what was restated",
                      f"agentkit intake restate {iid}", code="AK-INTENT-UNCONFIRMED")
    _step(rec, "confirm", source="human")
    rec["status"] = "confirmed"
    rec["confirmed"] = {"actor": "human", "at": round(time.time(), 3)}
    # Written directly: _write() refuses to overwrite a confirmed file, and this is the draft.
    rec["sha256"] = digest(rec)
    atomic_write(_dir(ctx.root, iid) / f"v{rec['version']}.json",
                 (json.dumps(rec, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8"))
    return rec


# ---------------------------------------------------------------- CLI

def _brief_view(rec: dict) -> dict:
    out = {"id": rec["id"], "version": rec["version"], "status": rec["status"], "chain": rec["chain"],
           "tier": rec["route"]["tier"], "sha256": rec["sha256"]}
    open_qs = [{"id": q["id"], "q": q["text"]} for q in rec["questions"] if not q["answer"]]
    if open_qs:
        out["questions"] = open_qs
    if rec["repo_facts"]:
        out["repo_facts"] = len(rec["repo_facts"])
    if rec.get("restatement") and rec["status"] == "draft":
        out["restatement"] = rec["restatement"]
    return out


def cmd_intake(ctx: Ctx, a) -> Result:
    act = a.action
    if act != "show":
        require_enabled(ctx.config)
    rest = list(getattr(a, "rest", None) or [])
    need = {"answer": 3, "restate": 1, "confirm": 1, "show": 1, "spec": 1, "tickets": 1}.get(act, 0)
    if len(rest) < need:
        raise AKError(f"intake {act} needs {need} argument(s)", "", "agentkit manual intake", code="AK-USAGE")
    if act in ("spec", "tickets"):  # queue item 4: to-spec / to-tickets (agentkit/tickets.py)
        from . import tickets as TK

        return TK.cmd(ctx, a, act, rest)
    if act == "start":
        rec = start(ctx, " ".join(rest), from_id=getattr(a, "from_id", None) or "")
        nxt = (f"agentkit intake answer {rec['id']} {rec['questions'][0]['id']} '...'"
               if rec["questions"] else f"agentkit intake restate {rec['id']}")
        if rec["chain"] == "skipped":
            nxt = f"owner: agentkit intake confirm {rec['id']}"
        return Result(_brief_view(rec), next=nxt)
    if act == "answer":
        rec = answer(ctx, rest[0], rest[1], " ".join(rest[2:]))
        return Result(_brief_view(rec), next=f"agentkit intake restate {rec['id']}")
    if act == "restate":
        rec = restate(ctx, rest[0])
        return Result(_brief_view(rec), next=f"owner: agentkit intake confirm {rec['id']}")
    if act == "confirm":
        rec = confirm(ctx, rest[0], actor="human")
        return Result(_brief_view(rec), next=f"agentkit task create '...' --intent {rec['id']}")
    if len(rest) > 1 and not rest[1].lstrip("v").isdigit():
        raise AKError("intake show takes ID [VERSION]", "", "agentkit intake show i1a2b3c 2", code="AK-USAGE")
    rec = load(ctx.root, rest[0], int(rest[1].lstrip("v")) if len(rest) > 1 else None)
    rec["sha256_ok"] = rec.get("sha256") == digest(rec)
    return Result(rec)
