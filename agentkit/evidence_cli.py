# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Post-0.3.0 batch 1 (B), cross-task reuse: ``agentkit evidence export|import``.

A fresh evidence pack (an explore task's facts) or a group scratchpad should be usable somewhere
else in one command, and importing must never feed facts about code that moved:

    agentkit evidence export --group g1a2b3c [--out facts.json]     # a group's scratchpad entries
    agentkit evidence export --task  t1a2b3c [--out facts.json]     # a task's evidence_pack
    agentkit evidence import FILE --into group:g1a2b3c              # append into that group's pad
    agentkit evidence import FILE --into task:TID --doc facts.md    # carry it into a task

Export writes a portable corpus (``kind: agentkit-evidence``) whose entries keep their original
staleness stamps. Import re-checks every entry with :func:`evidence.is_stale` against the
IMPORTING repo and refuses the WHOLE corpus with ``AK-EVIDENCE-STALE`` when any cited file changed
(or an entry has no stamp) -- a half-fresh pack is never imported silently. Nothing here calls a
model; the imported facts stay advisory context.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from . import evidence as E
from .core import AKError, Ctx, Result, atomic_write

MAX_IMPORT_BYTES = 1_000_000


def _load(path: str | Path) -> tuple[dict, Path]:
    p = Path(path).expanduser()
    try:
        raw = p.read_bytes()
    except OSError as e:
        raise AKError(f"cannot read evidence file: {p}", str(e), "agentkit evidence export --group GID",
                      code="AK-EVIDENCE") from None
    if len(raw) > MAX_IMPORT_BYTES:
        raise AKError(f"evidence file is too large: {p}", f"{len(raw)} bytes (max {MAX_IMPORT_BYTES})",
                      "export a single group or task", code="AK-EVIDENCE")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise AKError(f"evidence file is not JSON: {p}", str(e)[:160], "agentkit evidence export --group GID",
                      code="AK-EVIDENCE") from None
    if not isinstance(data, dict):
        raise AKError(f"evidence file is not a corpus: {p}", "expected a JSON object", None, code="AK-EVIDENCE")
    return data, p


def export(ctx: Ctx, a) -> Result:
    from . import groups as G, scratchpad as S, snapshot  # noqa: F401  (snapshot: import cycle guard)
    from .tasks import load as task_load, tpath

    source, rows = "", []
    if getattr(a, "group", None):
        gid = a.group
        gdir = G.group_dir(gid)
        G.load_state(gid)                      # a named error for an unknown / corrupt group
        rows = list(S.load(gdir).get("entries") or [])
        source = f"group:{gid}"
        if not rows:
            raise AKError(f"group {gid} has no scratchpad findings", "nothing has been accepted with findings yet",
                          f"agentkit group status {gid}", code="AK-EVIDENCE")
    elif getattr(a, "task", None):
        t = task_load(ctx.root, a.task)
        d = tpath(ctx.root, t["id"])
        raw = None
        try:
            raw = json.loads((d / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        hand = raw.get("handover") if isinstance(raw, dict) and isinstance(raw.get("handover"), dict) else raw
        pack = hand.get("evidence_pack") if isinstance(hand, dict) else None
        rows = list((pack or {}).get("findings") or []) if isinstance(pack, dict) else []
        source = f"task:{t['id']}"
        if not rows:
            raise AKError(f"task {t['id']} has no evidence findings", "only an explore task's report carries a pack",
                          f"agentkit task report {t['id']}", code="AK-EVIDENCE")
    else:
        raise AKError("evidence export needs --group or --task", "", "agentkit evidence export --group GID",
                      code="AK-USAGE")
    # Step 3: stamp each row with the trust it holds in THIS tree before it leaves. A provisional
    # or revoked finding is exported as such; the import gate then refuses it. Legacy rows (no
    # record) are promoted history and carry no trust field, staying importable.
    from . import provenance

    known = provenance.index(ctx.root)
    for row in rows:
        if isinstance(row, dict) and row.get("record_id"):
            trust = known.get(str(row["record_id"]))
            if trust is not None:
                row["trust"] = trust
    corpus = E.export_corpus(source, rows, ctx.root)
    data = {"source": source, "entries": len(corpus["entries"]), "stale_at_export": len(E.stale_entries(corpus, ctx.root))}
    if getattr(a, "out", None):
        out = ctx.resolve(a.out)
        atomic_write(out, (json.dumps(corpus, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
        data["out"] = ctx.rel(out)
        data["next"] = f"agentkit evidence import {ctx.rel(out)} --into group:GID"
    else:
        data["corpus"] = corpus
    return Result(data)


def import_(ctx: Ctx, a) -> Result:
    from . import groups as G, scratchpad as S
    from .config import group_settings

    corpus, src = _load(a.file)
    entries, stale = E.check_corpus(corpus, ctx.root)
    if stale:
        files = sorted({s["file"] for s in stale})[:6]
        raise AKError(
            f"evidence is stale for this tree: {len(stale)}/{len(entries)} finding(s) cite changed files",
            "the facts were recorded against a different version of " + ", ".join(files),
            "re-export it from the current tree, or regenerate the evidence with a fresh explore",
            code="AK-EVIDENCE-STALE", data={"stale": stale[:12], "source": str(src.name)})
    target = str(getattr(a, "into", "") or "")
    kind, _, name = target.partition(":")
    # Step 3: the corpus source (group:<gid> or task:<tid>) is the origin of the findings it
    # carries, so a later reversal is traceable. A corpus entry is imported only when its own
    # provenance is promoted (or it predates provenance); the gate lives in check_corpus.
    origin = str(corpus.get("source") or "")
    origin_task = origin.split(":", 1)[1] if ":" in origin else (origin or None)
    if kind == "group" and name:
        gdir = G.group_dir(name)
        state = G.load_state(name)
        cap = int(group_settings(ctx.config)["scratchpad_tokens"])
        res = S.absorb(gdir, entries, cap=cap, root=ctx.root, source=f"import:{corpus.get('source') or src.name}",
                       origin_task=origin_task, origin_actor="system", ctx=ctx,
                       reason=f"evidence import into group:{name}")
        if res.get("disabled"):
            raise AKError("the group scratchpad is off ([groups] scratchpad_tokens = 0)",
                          "imported facts would go nowhere", "set [groups] scratchpad_tokens in .agentkit/config.toml",
                          code="AK-CONFIG")
        if res.get("added") or res.get("evicted"):
            state["scratchpad"] = {k: res[k] for k in ("entries", "tokens") if k in res}
            state["scratchpad"].update({"cap": cap, "stale": None})
            G.save_state(gdir, state)
            G._event(gdir, "scratchpad_import", added=res.get("added"), deduped=res.get("deduped"),
                     evicted=res.get("evicted"), source=str(corpus.get("source") or ""))
        return Result({"into": f"group:{name}", "added": res.get("added"), "deduped": res.get("deduped"),
                       "evicted": res.get("evicted"), "entries": res.get("entries"), "tokens": res.get("tokens"),
                       "cap": cap, "next": f"agentkit group status {name}"})
    if kind == "task" and name:
        from .tasks import load as task_load

        task_load(ctx.root, name)              # a named error for an unknown task id
        if not getattr(a, "doc", None):
            raise AKError("importing into a task needs --doc FILE", "the task is already created; write a doc to mount",
                          f"agentkit evidence import {ctx.rel(src)} --into task:{name} --doc facts.md",
                          code="AK-USAGE")
        doc = ctx.resolve(a.doc)
        atomic_write(doc, (E.render_corpus(corpus) + "\n").encode("utf-8"))
        return Result({"into": f"task:{name}", "findings": len(entries), "doc": ctx.rel(doc),
                       "next": f"agentkit task create GOAL --doc {ctx.rel(doc)} --check CMD"})
    raise AKError(f"unknown import target '{target[:40]}'", "use --into group:GID or --into task:TID",
                  "agentkit evidence import FILE --into group:g1a2b3c", code="AK-USAGE")


def cmd_evidence(ctx: Ctx, a) -> Result:
    action = getattr(a, "evidence_cmd", None)
    if action == "export":
        return export(ctx, a)
    if action == "import":
        return import_(ctx, a)
    raise AKError(f"unknown evidence subcommand {action!r}", "choose export|import", "agentkit manual evidence",
                  code="AK-USAGE")
