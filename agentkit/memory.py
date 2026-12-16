# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""M-21 project memory (basic): markdown files + front matter under .agentkit/memory/.

Design follows docs/feature-sources.md section D (ideas from Qoder's public docs; no code).
Front matter values are JSON (a valid subset of YAML flow style) so parsing needs no YAML lib.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Optional

from .core import AKError, Ctx, Result, atomic_write, dumps, fill_lines, room_for, sha256_bytes
from .redact import redact_text
from .secretscan import scan as _secret_scan
from .symbols import find_symbol

CATEGORIES = ("project-info", "conventions", "lessons", "tools-models", "preferences", "decisions")
BRIEF_TOKENS = 500
KINDS = ("fact", "decision", "procedure", "observation")
# C-22 3.2: optional v2 front matter, written only when set (old files parse and round-trip unchanged)
V2_FIELDS = ("kind", "abstract", "overview", "evidence", "contradicts", "supersedes", "superseded_by", "used", "helped",
             "applies_to", "provisional", "task")
MERGE_THRESHOLD = 0.8
PROPOSE_THRESHOLD = 0.5
_ID_RE = re.compile(r"[\w-]{1,80}\Z", re.UNICODE)


def _dir(ctx: Ctx, create: bool = True) -> Path:
    return ctx.state("memory") if create else ctx.state_path("memory", create=False)


def store_state(ctx: Ctx) -> str:
    """``ok`` (entries present), ``empty`` (dir but no entry) or ``absent`` (no store here).

    Pack assembly needs this before it reads anything: :func:`load_all` would create the store
    directory as a side effect, silently turning "this host has no memory" into "empty"."""
    try:
        d = ctx.state_path("memory", create=False)
    except Exception:  # noqa: BLE001 -- a broken state path must read as "no store", not crash a pack
        return "absent"
    if not d.is_dir():
        return "absent"
    return "ok" if any(d.glob("*.md")) else "empty"


def slugify(s: str) -> str:
    s = re.sub(r"[^\w\-]+", "-", s.strip().lower(), flags=re.UNICODE).strip("-")
    return (s or "memory")[:60]


def _parse(p: Path) -> dict:
    text = p.read_text(encoding="utf-8")
    meta: dict = {}
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end > 0:
            for line in text[4:end].splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                v = v.strip()
                try:
                    meta[k.strip()] = json.loads(v)
                except ValueError:
                    meta[k.strip()] = v
            body = text[end + 4:].lstrip("\n")
    meta.setdefault("id", p.stem)
    meta["body"] = body
    return meta


def _memory_path(ctx: Ctx, mid: str, create: bool = True) -> Path:
    if not isinstance(mid, str) or not _ID_RE.fullmatch(mid) or mid in (".", ".."):
        raise AKError(f"invalid memory id '{str(mid)[:40]}'", "use letters, numbers, underscores or hyphens only", None, code="AK-MEMORY")
    return _dir(ctx, create=create) / f"{mid}.md"


def _write(ctx: Ctx, m: dict):
    keys = ["id", "title", "category", "pinned", "related", "anchors", "source", "created", "updated", "dispatches",
            *V2_FIELDS]
    lines = ["---"]
    for k in keys:
        if k in m and m[k] is not None:
            lines.append(f"{k}: {json.dumps(m[k], ensure_ascii=False)}")
    lines.append("---")
    text = "\n".join(lines) + "\n" + m.get("body", "").rstrip() + "\n"
    atomic_write(_memory_path(ctx, m["id"]), text.encode("utf-8"))
    _ensure_record(ctx, m)


def _ensure_record(ctx: Ctx, m: dict) -> None:
    """Give an entry with no provenance record its birth record (every write path, not just ``add``).

    A provisional entry names its origin task and is worker output; anything else is an owner
    or system entry. Recording is idempotent, so a rewrite never changes an existing trust.
    """
    try:
        from . import provenance

        provisional = bool(m.get("provisional"))
        provenance.record(ctx, "memory", str(m.get("id") or ""),
                          origin_task=(m.get("task") if provisional else None),
                          origin_actor=("worker" if provisional else "system"),
                          reason="memory write")
    except Exception:  # noqa: BLE001 -- a provenance read must never fail a memory write
        pass


def load_all(ctx: Ctx) -> list:
    # read-only: opening a pack on a host with no store must not create one (see store_state)
    d = _dir(ctx, create=False)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.md")):
        m = _parse(p)
        if not m.get("anchors"):
            # entries written before anchors were derived still get them, without a store rewrite
            m["anchors"] = derive_anchors(ctx, m.get("title"), m.get("body"))
        out.append(m)
    return out


# ---------------------------------------------------------------- portable snapshot
# Pack portability: a worker host with no local store must not silently lose the memory zone.
# One JSON file carries entries between hosts; ``[pack] memory_snapshot`` reads it off-host.
SNAPSHOT_VERSION = 1
_SNAPSHOT_KEYS = ("id", "title", "category", "pinned", "related", "anchors", "source", "created", "updated",
                  *V2_FIELDS)


def _snapshot_entry(m: dict) -> dict:
    out = {k: m[k] for k in _SNAPSHOT_KEYS if m.get(k) is not None}
    # canonical: a stored body keeps one trailing newline from the file format, a snapshot does not
    out["body"] = str(m.get("body") or "").rstrip()
    return out


def _same_entry(old: dict, new: dict) -> bool:
    """Whether an on-disk entry already equals a snapshot entry (import must be a no-op then)."""
    for k, v in _snapshot_entry(new).items():
        have = str(old.get(k) or "").rstrip() if k == "body" else old.get(k)
        if have != v:
            return False
    return True


def export_snapshot(ctx: Ctx, path: str) -> dict:
    """Write every entry to one JSON file (``{"version": 1, "entries": [...]}``); return the doc."""
    entries = [_snapshot_entry(m) for m in sorted(load_all(ctx), key=lambda m: str(m.get("id", "")))]
    doc = {"version": SNAPSHOT_VERSION, "entries": entries}
    atomic_write(Path(path).expanduser(), json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"))
    return doc


def load_snapshot(path: str) -> list:
    """Entries from a snapshot file, or ``[]`` when it is missing/unreadable/malformed."""
    try:
        doc = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = doc.get("entries") if isinstance(doc, dict) else doc
    if not isinstance(entries, list):
        return []
    out = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        mid = e.get("id")
        if not isinstance(mid, str) or not _ID_RE.fullmatch(mid) or not mid:
            continue
        out.append({**_snapshot_entry(e), "id": mid})
    return sorted(out, key=lambda m: m["id"])


def import_snapshot(ctx: Ctx, path: str, theirs: bool = False) -> dict:
    """Merge snapshot entries into this host's store, keyed by entry id.

    Return merge (box -> local): a missing id is added, an identical one is skipped, and an id that
    exists locally with different content is a conflict. Conflicts keep the local copy by default
    (``theirs=True`` overwrites it), so importing the same file twice changes nothing the second time.
    """
    added, replaced, conflicts, skipped = [], [], [], 0
    for m in load_snapshot(path):
        existing = _memory_path(ctx, m["id"])
        if existing.exists():
            if _same_entry(_parse(existing), m):
                skipped += 1
                continue
            if not theirs:
                conflicts.append(m["id"])
                continue
            replaced.append(m["id"])
        else:
            added.append(m["id"])
        _write(ctx, m)
    return {"added": added, "replaced": replaced, "conflicts": conflicts, "skipped": skipped,
            "counts": {"added": len(added), "replaced": len(replaced),
                       "conflicts": len(conflicts), "skipped": skipped}}


PAGES = ("architecture", "constraints", "rejected", "verification")
PAGE_TOKENS = 400


def _pages_dir(ctx: Ctx, create: bool = False) -> Path:
    # create=False for reads: reading pages must not turn "this host has no memory store"
    # into "empty", which is exactly what would hide a missing store from pack assembly.
    return ctx.state("memory", "pages") if create else ctx.state_path("memory", "pages", create=False)


def load_pages(ctx: Ctx) -> list:
    d = _pages_dir(ctx)
    if not d.is_dir():
        return []
    return [_parse(d / f"{p}.md") for p in PAGES if (d / f"{p}.md").is_file()]


def write_page(ctx: Ctx, pid: str, body: str, sources: list) -> dict:
    if pid not in PAGES:
        raise AKError(f"unknown page '{pid}'", f"pages are {', '.join(PAGES)}", None, code="AK-MEMORY")
    clean, _found = _mask(ctx, f"page:{pid}", body=body)
    d = _pages_dir(ctx, create=True)
    d.mkdir(parents=True, exist_ok=True)
    meta = {"id": pid, "kind": "page", "sources": sources, "updated": time.strftime("%Y-%m-%dT%H:%M:%S")}
    text = "---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in meta.items()) + "---\n" + \
        clean["body"].rstrip() + "\n"
    atomic_write(d / f"{pid}.md", text.encode("utf-8"))
    return {**meta, "body": clean["body"]}


def note_dispatch(ctx: Ctx, mid: str) -> int:
    """Count one dispatch that carried this entry, keeping its 'updated' stamp (content unchanged)."""
    m = get(ctx, mid)
    n = int(m.get("dispatches") or 0) + 1
    m["dispatches"] = n
    _write(ctx, m)
    return n


def pack_text(ctx: Ctx, ids, budget_tokens: int = 2000) -> str:
    """Render the given entries whole ('## <title> (<id>)' + body) within budget_tokens*4 chars.

    Stops at an entry boundary; entries left out are reported as a trailing note."""
    limit = max(0, int(budget_tokens)) * 4
    mems = []
    for mid in ids or []:
        try:
            mems.append(get(ctx, mid))
        except AKError:
            continue
    parts, used = [], 0
    for i, m in enumerate(mems):
        block = f"## {m.get('title', '')} ({m['id']})\n{m.get('body', '').rstrip()}\n"
        if used + len(block) > limit:
            parts.append(f"({len(mems) - i} more entries omitted by the pack budget)")
            break
        parts.append(block)
        used += len(block)
    return "\n".join(parts)


def get(ctx: Ctx, mid: str) -> dict:
    p = _memory_path(ctx, mid, create=False)
    if not p.exists():
        raise AKError(f"no memory '{mid}'", "id not found", ctx.next_cmd("memory", "list"))
    return _parse(p)


# ---------------------------------------------------------------- anchors


def _anchor_hash(ctx: Ctx, path: str, symbol: Optional[str]) -> Optional[str]:
    p = ctx.root / path
    if not p.is_file():
        return None
    raw = p.read_bytes()
    if not symbol:
        return sha256_bytes(raw)[:16]
    text = raw.decode("utf-8", "replace")
    hits = find_symbol(text, path, symbol)
    if not hits:
        return None
    s = hits[0]
    seg = "\n".join(text.splitlines()[s.start - 1:s.end])
    return sha256_bytes(seg.encode())[:16]


def make_anchor(ctx: Ctx, spec: str) -> dict:
    path, _, sym = spec.partition("#")
    rel = ctx.rel(ctx.resolve(path))
    h = _anchor_hash(ctx, rel, sym or None)
    if h is None:
        raise AKError(f"anchor not found: {spec}", "file or symbol does not exist", ctx.next_cmd("glob", Path(path).name))
    a = {"path": rel, "hash": h}
    if sym:
        a["symbol"] = sym
    return a


def derive_anchors(ctx: Ctx, *texts: str, limit: int = 6) -> list:
    """Anchors inferred from the file paths an entry's own text names.

    Explicit ``--anchor`` specs always win (callers only fall back to this); entries written by
    tools that never pass an anchor -- outcome records, curator entries -- otherwise carry none
    and the anchor arm is inert for them. Only paths that resolve to a real file in the repo are
    kept; anything else (versions like ``0.2.6``, ``12.5M``) is dropped. No embeddings."""
    seen, out = set(), []
    for text in texts:
        for spec in _QPATH.findall(str(text or "")):
            rel = spec.strip("./")
            if not rel or rel in seen:
                continue
            seen.add(rel)
            try:
                out.append(make_anchor(ctx, rel))
            except AKError:
                continue
            if len(out) >= limit:
                return out
    return out


def stale_anchors(ctx: Ctx, m: dict) -> list:
    out = []
    for a in m.get("anchors") or []:
        h = _anchor_hash(ctx, a["path"], a.get("symbol"))
        if h != a.get("hash"):
            out.append(a["path"] + (f"#{a['symbol']}" if a.get("symbol") else "") + (" (missing)" if h is None else ""))
    return out


# ---------------------------------------------------------------- write paths


def _mask(ctx: Ctx, mid: str, **fields) -> tuple:
    """C-22 addendum 1: scan each text field before it is written; mask hits and report them.

    Returns (masked_fields, findings). Every finding is also appended to the masking audit log so a
    write path that ignores the return value still never stores a secret silently."""
    out, found = {}, []
    for name, value in fields.items():
        if not isinstance(value, str):
            out[name] = value
            continue
        masked, hits = _secret_scan(value)
        out[name] = redact_text(masked)        # the output redactor stays as the backstop
        found += [{"field": name, **h} for h in hits]
    if found:
        log = ctx.state("logs", create=True) / "memory-masked.jsonl"
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(log, "a", encoding="utf-8") as fh:
            for f in found:
                fh.write(json.dumps({"at": stamp, "id": mid, **f}, ensure_ascii=False) + "\n")
    return out, found


def _l0(title: str, body: str) -> str:
    t = " ".join(str(title or "").split())
    if len(t) >= 12:
        return t[:80]
    first = re.split(r"(?<=[.!?。！？])\s", " ".join(str(body or "").split()), maxsplit=1)[0]
    return (first or t)[:80]


def _l1(body: str) -> str:
    lines = [ln.strip() for ln in str(body or "").splitlines() if ln.strip()]
    return "\n".join(lines[:3])[:400]


def _tokset(text: str) -> set:
    return {w.lower() for w in re.findall(r"\w+", str(text), flags=re.UNICODE) if len(w) > 1 or not w.isascii()}


def jaccard(a: str, b: str) -> float:
    x, y = _tokset(a), _tokset(b)
    if not x and not y:
        return 1.0
    return len(x & y) / len(x | y) if (x | y) else 0.0


def _anchor_set(anchors) -> set:
    out = set()
    for a in anchors or []:
        if isinstance(a, dict) and a.get("path"):
            out.add(str(a["path"]))
        elif isinstance(a, str):
            out.add(a.split("#")[0])
    return out


def similar(ctx: Ctx, title: str, body: str, category: str, top: int = 3) -> list:
    """[(jaccard, entry)] for the closest entries in the same category (FTS candidates, grep fallback)."""
    mems = [m for m in load_all(ctx) if m.get("category") == category and not m.get("superseded_by")]
    if not mems:
        return []
    rows = _fts_search(ctx, mems, title + " " + body)
    if rows is None:
        rows = _grep_search(mems, title + " " + body)
    by_id = {m["id"]: m for m in mems}
    cands = [by_id[r[0]] for r in rows if r[0] in by_id][:top]
    text = f"{title}\n{body}"
    return sorted(((jaccard(text, f"{m.get('title', '')}\n{m.get('body', '')}"), m) for m in cands),
                  key=lambda x: -x[0])


def _merge_proposal(ctx: Ctx, new_id: str, other: dict, score: float, why: str) -> str:
    from .curator import _proposal_path, _utc_now

    doc = {"created_at": _utc_now(), "task": None, "model": None, "source": "write-time-merge",
           "actions": [{"op": "update", "id": other["id"], "body": f"{other.get('body', '').rstrip()}\n\n(merged from {new_id})",
                        "reason": f"similar to {new_id} (jaccard {score:.2f}); {why}"},
                       {"op": "delete", "id": new_id, "reason": f"merge into {other['id']}"}],
           "invalid": [], "observations": [], "skill_suggestions": [],
           "notes": "write-time merge proposal: review both entries, edit the kept one, then apply"}
    path = _proposal_path(ctx, "merge")
    atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"))
    return ctx.rel(path)


def add(ctx: Ctx, title: str, body: str, category: str, pinned=False, related=None, anchors=None,
        mid: Optional[str] = None, source="host", kind: Optional[str] = None, abstract: Optional[str] = None,
        overview: Optional[str] = None, applies_to=None, evidence_task: Optional[str] = None,
        merge: bool = True, provisional: bool = False, task: Optional[str] = None) -> dict:
    if category not in CATEGORIES:
        raise AKError(f"bad category: {category}", f"use one of {', '.join(CATEGORIES)}", None)
    if kind is not None and kind not in KINDS:
        raise AKError(f"bad kind: {kind}", f"use one of {', '.join(KINDS)}", None, code="AK-USAGE")
    if kind == "decision" and not anchors:
        raise AKError("a decision needs an anchor", "pass --anchor FILE or FILE#Symbol: the code the decision binds",
                      "agentkit memory add TITLE BODY -c decisions --kind decision --anchor src/x.py", code="AK-USAGE")
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    explicit_id = mid is not None
    mid = mid or slugify(title)
    made_anchors = [make_anchor(ctx, a) for a in (anchors or [])]
    if not made_anchors:
        # no explicit anchor: keep the paths the entry itself names, so the anchor arm can fire
        made_anchors = derive_anchors(ctx, title, body)
    merged_note = None
    # C-22 4.1 write-time merge: only for new host/curator entries without an explicit id
    if merge and not explicit_id and source != "auto" and not _memory_path(ctx, mid).exists():
        thr = MERGE_THRESHOLD
        try:
            thr = float(((getattr(ctx, "config", None) or {}).get("memory") or {}).get("merge_threshold", thr))
        except (TypeError, ValueError):
            pass
        best = similar(ctx, title, body, category)
        if best:
            score, other = best[0]
            same_kind = (other.get("kind") or "fact") == (kind or "fact")
            overlap = bool(_anchor_set(other.get("anchors")) & _anchor_set(made_anchors))
            if score >= thr and same_kind and overlap:
                m = update_entry(ctx, other["id"], body=body)
                ev = list(m.get("evidence") or [])
                if evidence_task and evidence_task not in ev:
                    ev.append(evidence_task)
                m["evidence"] = ev
                m["merges"] = int(m.get("merges") or 0) + 1
                m.pop("masked", None)
                _write(ctx, {k: v for k, v in m.items() if k != "merges"})
                m["merged_into"] = other["id"]
                m["similarity"] = round(score, 2)
                return m
            if score >= PROPOSE_THRESHOLD:
                why = ("same kind and shared anchors required for an automatic merge" if score >= thr
                       else "medium similarity")
                merged_note = {"similar_to": other["id"], "similarity": round(score, 2),
                               "proposal": _merge_proposal(ctx, mid, other, score, why)}
    existing = _memory_path(ctx, mid)
    created = now
    old = None
    if existing.exists():
        old = _parse(existing)
        if not made_anchors:  # a rewrite that names no path keeps the anchors it had
            made_anchors = old.get("anchors") or []
        if old.get("title") == title or mid == old.get("id"):
            created = old.get("created", now)  # same topic: newer memory replaces older (conflict rule)
    clean, masked = _mask(ctx, mid, title=title, body=body)
    m = {
        "id": mid, "title": clean["title"], "category": category, "pinned": bool(pinned),
        "related": related or [], "anchors": made_anchors,
        "source": source, "created": created, "updated": now, "body": clean["body"],
    }
    if old:  # keep the track record of an entry that is rewritten in place (auto entries, explicit ids)
        for k in ("evidence", "contradicts", "supersedes", "superseded_by", "used", "helped", "kind", "applies_to"):
            if old.get(k) is not None:
                m[k] = old[k]
    if provisional:
        # A task-derived entry. Kept for inspection but never recalled until the task is
        # accepted (``provenance.promote``) and removed on reject (``revoke``).
        m["provisional"] = True
        if task:
            m["task"] = task
    elif old and old.get("provisional"):
        m.pop("provisional", None)
        m.pop("task", None)
    if kind is not None:
        m["kind"] = kind
    if applies_to:
        m["applies_to"] = list(applies_to)
    if evidence_task:
        m["evidence"] = list(dict.fromkeys(list(m.get("evidence") or []) + [evidence_task]))
    if abstract is not None or overview is not None or kind is not None:
        m["abstract"] = (abstract if abstract is not None else _l0(m["title"], m["body"]))[:80]
        m["overview"] = (overview if overview is not None else _l1(m["body"]))[:400]
    _write(ctx, m)
    if masked:
        m["masked"] = masked
    if merged_note:
        m["merge"] = merged_note
    return m


def record_use(ctx: Ctx, ids, passed: bool, task_id: Optional[str] = None) -> list:
    """C-22 4.3: count that a task's prompt carried these entries (used) and whether it passed (helped).

    Counters only; title/body/updated stay untouched."""
    done = []
    for mid in dict.fromkeys(ids or []):
        try:
            m = get(ctx, mid)
        except AKError:
            continue
        m["used"] = int(m.get("used") or 0) + 1
        if passed:
            m["helped"] = int(m.get("helped") or 0) + 1
            if task_id:
                m["evidence"] = list(dict.fromkeys(list(m.get("evidence") or []) + [task_id]))
        _write(ctx, m)
        done.append(mid)
    return done


_USED_RE = re.compile(r"^\s*USED_MEMORY:\s*(.+)$", re.M)


def parse_used_line(text: str) -> list:
    """External-backend fallback: 'USED_MEMORY: id1, id2' in the worker's final message."""
    out = []
    for m in _USED_RE.finditer(str(text or "")):
        out += [x.strip() for x in m.group(1).split(",") if _ID_RE.fullmatch(x.strip() or "-")]
    return list(dict.fromkeys(out))


def update_entry(ctx: Ctx, mid: str, title: Optional[str] = None, body: Optional[str] = None,
                 category: Optional[str] = None) -> dict:
    """Change title/body/category in place; pinned, dispatches, anchors, related, created are preserved."""
    m = get(ctx, mid)
    if category is not None:
        if category not in CATEGORIES:
            raise AKError(f"bad category: {category}", f"use one of {', '.join(CATEGORIES)}", None, code="AK-MEMORY")
        m["category"] = category
    clean, masked = _mask(ctx, mid, **{k: v for k, v in (("title", title), ("body", body)) if v is not None})
    m.update(clean)
    m["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _write(ctx, m)
    if masked:
        m["masked"] = masked
    return m


def upsert_auto(ctx: Ctx, mid: str, title: str, category: str, body: str, *,
                provisional: bool = False, task: Optional[str] = None):
    add(ctx, title, body, category, pinned=True, mid=mid, source="auto",
        provisional=provisional, task=task)


def recallable(m: dict, ctx: Optional[Ctx] = None) -> bool:
    """Whether a memory may reach a worker prompt.

    Step 3 reads trust, not a kind-specific flag: an entry is recallable only once its
    provenance record is ``promoted`` (or it predates provenance). The ``provisional`` front
    matter is kept as a materialised mirror so callers without a ctx still filter correctly;
    ``promote``/``revoke`` keep the two in step.
    """
    if m.get("provisional"):
        return False
    if ctx is not None:
        from . import provenance

        if not provenance.usable(ctx, "memory", str(m.get("id") or "")):
            return False
    return True


def promote_task(ctx: Ctx, task_id: str) -> list:
    """Clear the ``provisional`` mirror from the entries written for one accepted task.

    Provenance is the source of truth (``provenance.promote``); this keeps the historical
    front matter in step so a reader without a ctx still sees an accepted entry. Run
    unconditionally on acceptance so a crash between the two writers heals on the next run.
    """
    done = []
    if not task_id:
        return done
    for m in load_all(ctx):
        if not m.get("provisional"):
            continue
        origin = m.get("task")
        if origin is None:
            # the record knows the origin even if the mirror lost it
            try:
                from . import provenance

                rec = provenance.get(ctx, "memory", str(m.get("id") or ""))
                origin = (rec or {}).get("origin_task")
            except Exception:  # noqa: BLE001
                origin = None
        if origin != task_id:
            continue
        m.pop("provisional", None)
        m.pop("task", None)
        m["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write(ctx, m)
        done.append(m["id"])
    return done


def drop_task(ctx: Ctx, task_id: str) -> list:
    """Rejection removes (never promotes) the provisional entries for one rejected task."""
    removed = []
    if not task_id:
        return removed
    from . import provenance

    for p in sorted(_dir(ctx).glob("*.md")):
        try:
            m = _parse(p)
        except (OSError, ValueError):
            continue
        if not m.get("provisional"):
            continue
        origin = m.get("task")
        if origin is None:
            try:
                origin = (provenance.get(ctx, "memory", str(m.get("id") or "")) or {}).get("origin_task")
            except Exception:  # noqa: BLE001
                origin = None
        if origin != task_id:
            continue
        try:
            p.unlink()
        except OSError:
            continue
        removed.append(m["id"])
    return removed


# ---------------------------------------------------------------- search


def _index_fingerprint(mems: list) -> str:
    """Hash of the indexed entry set (ids + updated stamps) so the on-disk index can be reused."""
    h = hashlib.sha256()
    for m in sorted(mems, key=lambda m: str(m.get("id", ""))):
        h.update(json.dumps([m.get("id", ""), m.get("updated", "")], ensure_ascii=False).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _fts_search(ctx: Ctx, mems: list, query: str) -> Optional[list]:
    try:
        words = [w for w in re.findall(r"\w+", query, flags=re.UNICODE) if w]
        if not words:
            return []
        if not _dir(ctx, create=False).is_dir():
            return None  # no store here: grep fallback, never create the index (or the directory)
        db = sqlite3.connect(str(_dir(ctx) / "index.sqlite"))
        try:
            db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
            fp = _index_fingerprint(mems)
            row = db.execute("SELECT v FROM meta WHERE k = 'fingerprint'").fetchone()
            if not row or row[0] != fp:
                db.execute("DROP TABLE IF EXISTS mem")
                db.execute("CREATE VIRTUAL TABLE mem USING fts5(id UNINDEXED, title, body, category)")
                db.executemany("INSERT INTO mem VALUES (?,?,?,?)",
                               [(m["id"], m.get("title", ""), m.get("body", ""), m.get("category", "")) for m in mems])
                db.execute("INSERT OR REPLACE INTO meta VALUES ('fingerprint', ?)", (fp,))
                db.commit()
            q = " OR ".join('"' + w.replace('"', "") + '"*' for w in words)
            rows = db.execute(
                "SELECT id, snippet(mem, 2, '[', ']', '…', 12) FROM mem WHERE mem MATCH ? ORDER BY bm25(mem) LIMIT 50", (q,)
            ).fetchall()
        finally:
            db.close()
        return rows
    except sqlite3.Error:
        return None


def _grep_search(mems: list, query: str) -> list:
    words = [w.lower() for w in re.findall(r"\w+", query) if w]
    scored = []
    for m in mems:
        hay = (m.get("title", "") + " " + m.get("body", "")).lower()
        sc = sum(hay.count(w) for w in words)
        if sc:
            i = min((hay.find(w) for w in words if w in hay), default=0)
            scored.append((sc, m["id"], m["body"][max(0, i - 40): i + 80].replace("\n", " ")))
    scored.sort(key=lambda x: -x[0])
    return [(mid, snip) for _, mid, snip in scored]


RRF_K = 60
# arm weights, measured on eval/retrieval_bench: recency at full weight drowned the text and anchor arms
# (recall@5 0.77 vs 0.96 BM25-only); as a tie-breaker it helps
RRF_WEIGHTS = {"fts": 1.0, "anchor": 1.0, "recency": 0.1}
_QPATH = re.compile(r"(?<![\w/.-])(?:[\w.-]+/)*[\w.-]+\.\w{1,8}(?![\w/])")
_WORD = re.compile(r"\w+", flags=re.UNICODE)


# 0.3.24 noise demotion: measured on the live 17-entry box store (35 corpus briefs, recall_measure),
# IDF scaling did NOT reduce the >50%-recall noise set -- 2 candidates plain (release-026,
# lesson-cap-removal...) vs 3 with demotion (proc-predispatch-acceptance-resolution joined) and one
# extra entry pushed below pack.MEMORY_FLOOR -- so the measured default is OFF, not ON. Evidence in
# CHANGELOG.md 0.3.24.
IDF_DEMOTION_DEFAULT = "off"


def idf_demotion_on(ctx: Ctx) -> bool:
    """``[memory] idf_demotion``: ``on`` demotes brief-frequency noise, ``off`` (the measured
    default) restores the pre-0.3.24 plain RRF order. Invalid values read as the default; the
    config validator reports them separately."""
    cfg = getattr(ctx, "config", None) or {}
    raw = cfg.get("memory") if isinstance(cfg.get("memory"), dict) else None
    if raw is None or "idf_demotion" not in raw:
        try:
            from .config import load_config
            loaded = load_config(ctx.root).get("memory")
        except Exception:  # noqa: BLE001 -- a broken config must not break recall
            loaded = None
        raw = loaded if isinstance(loaded, dict) else {}
    value = str(raw.get("idf_demotion", IDF_DEMOTION_DEFAULT)).strip().lower()
    return value == "on"


def idf_factors(mems: list, query: str) -> dict:
    """{entry id: specificity factor in (0, 1]} from term document frequency across the store.

    Classic IDF averaged over the query terms an entry actually matches, then normalized by the
    rarest query term's IDF so the fused score scale (the one ``pack.MEMORY_FLOOR`` is derived
    from) keeps its top end: an entry matching only ubiquitous terms is scaled towards 0, one
    matching the rare terms keeps 1.0. Entries matching no query word (anchor-only candidates)
    get 1.0 -- the factor demotes brief-frequency noise, it must not invent evidence.

    Caveat, measured: averaging does depress the mid-band of the scale, so some real hits land
    under ``MEMORY_FLOOR``. That is why ``IDF_DEMOTION_DEFAULT`` is ``off``; see CHANGELOG 0.3.24."""
    words = {w.lower() for w in _WORD.findall(str(query or ""))}
    if not words or not mems:
        return {m["id"]: 1.0 for m in mems}
    hay = [(m["id"], (str(m.get("title") or "") + " " + str(m.get("body") or "")).lower()) for m in mems]
    n = len(hay)
    idf = {}
    for w in words:
        df = sum(1 for _, text in hay if re.search(r"(?<!\w)" + re.escape(w), text))
        if df:
            idf[w] = math.log(1.0 + n / df)
    top = max(idf.values()) if idf else 0.0
    if top <= 0:
        return {m["id"]: 1.0 for m in mems}
    out = {}
    for mid, text in hay:
        matched = [idf[w] for w in words if w in idf and re.search(r"(?<!\w)" + re.escape(w), text)]
        out[mid] = (sum(matched) / len(matched)) / top if matched else 1.0
    return out



def _anchor_stem(path: str) -> str:
    """The bare file stem an anchor path matches on (``agentkit/memory.py`` -> ``memory``)."""
    name = str(path).rstrip("/").rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return stem.lower()


def anchor_hits(anchors, paths, words, unique_stems=frozenset()) -> int:
    """How many of an entry's anchors the query names.

    A spelled path (the brief, or the touched files) is exact evidence and always counts. A bare
    file stem counts only when the query names no path AND the stem is distinctive in the store
    (see ``_unique_stems``): real briefs say "the handler" more often than ``widget/handler.py``,
    and without the guess the anchor arm only fired on fully spelled paths. Generic stems
    ("verify", "tasks") are shared, so guessing on them turned the arm into noise -- measured on
    eval/retrieval_bench it cost 0.10 MRR -- hence the distinctiveness requirement."""
    n = 0
    guess = not paths
    for a in _anchor_set(anchors):
        if any(a == p or a.startswith(p.rstrip("/") + "/") or p.startswith(a.rstrip("/") + "/")
               or a.endswith("/" + p) or p.endswith("/" + a) for p in paths):
            n += 1
        elif guess and _anchor_stem(a) in unique_stems and _anchor_stem(a) in words:
            n += 1
    return n


def _unique_stems(mems) -> frozenset:
    """Stems safe to guess from a pathless query: one entry is anchored to it and at most one
    *other* entry's text mentions it. "handler" is distinctive; "verify" and "tasks" are not --
    guessing on a shared stem ranked a generic entry over the right one."""
    words = [{w.lower() for w in _WORD.findall(str(m.get("title") or "") + " " + str(m.get("body") or ""))}
             for m in mems]
    owners: dict = {}
    for m in mems:
        for stem in {_anchor_stem(a) for a in _anchor_set(m.get("anchors"))}:
            owners.setdefault(stem, []).append(m["id"])
    out = set()
    for stem, ids in owners.items():
        if len(ids) != 1 or len(stem) < 3:
            continue
        if sum(1 for i, w in enumerate(words) if mems[i]["id"] != ids[0] and stem in w) <= 1:
            out.add(stem)
    return frozenset(out)


def select_for_task(ctx: Ctx, query: str, categories=None, limit: int = 5, touched=None) -> list:
    """Rank memories for a task: RRF (k=60) over FTS bm25, anchor hits and recency (C-22 4.4).

    Candidates must match the text (FTS/grep) or hit an anchor; recency only reorders them.
    Superseded entries never come back. Signature unchanged (touched is optional)."""
    mems = [m for m in load_all(ctx) if not m.get("superseded_by") and recallable(m, ctx)]
    if categories:
        wanted = set(categories)
        mems = [m for m in mems if m.get("category") in wanted]
    rows = _fts_search(ctx, mems, query)
    if rows is None:
        rows = _grep_search(mems, query)
    by_id = {m["id"]: m for m in mems}
    fts = [mid for mid, _ in rows if mid in by_id]
    paths = set(touched or []) | set(_QPATH.findall(str(query or "")))
    words = {w.lower() for w in _WORD.findall(str(query or ""))}
    unique = _unique_stems(mems)

    def hits(m):
        return anchor_hits(m.get("anchors"), paths, words, unique)

    anchored = sorted([m["id"] for m in mems if hits(m)], key=lambda i: -hits(by_id[i]))
    cands = list(dict.fromkeys(fts + anchored))
    recent = sorted(cands, key=lambda i: str(by_id[i].get("updated") or ""), reverse=True)
    score: dict = {}
    for arm, ranking in (("fts", fts), ("anchor", anchored), ("recency", recent)):
        for r, mid in enumerate(ranking):
            score[mid] = score.get(mid, 0.0) + RRF_WEIGHTS[arm] / (RRF_K + r + 1)
    if idf_demotion_on(ctx):
        # brief-frequency noise demotion: an entry matching only ubiquitous query terms sinks
        # below one matching the rare terms (classic IDF, normalized so the scale is preserved)
        for mid, factor in idf_factors(mems, query).items():
            if mid in score:
                score[mid] *= factor
    order = sorted(cands, key=lambda i: (-score[i], fts.index(i) if i in fts else 1e9, i))
    return [by_id[i] for i in order[:limit]]


def _line(ctx: Ctx, m: dict) -> str:
    st = stale_anchors(ctx, m)
    flags = (" pinned" if m.get("pinned") else "") + (" maybe_stale" if st else "")
    return f"{m['id']}: {m.get('title', '')} [{m.get('category', '')}{flags}]"


def _agents_md(ctx: Ctx) -> Optional[dict]:
    for name in ("AGENTS.md", "CLAUDE.md", ".agents.md"):
        p = ctx.root / name
        if p.is_file():
            text = redact_text(p.read_text(errors="replace"))
            return {"path": name, "lines": text.count("\n") + 1, "text": text}
    return None


# ---------------------------------------------------------------- time filter (C-22 addendum 3)

_REL_RE = re.compile(r"^(\d{1,4})([hdw])$")
_STAMP_FMT = "%Y-%m-%dT%H:%M:%S"


def parse_when(value: Optional[str], end: bool = False, now: Optional[float] = None) -> Optional[str]:
    """Normalize --since/--until to a local 'YYYY-MM-DDTHH:MM:SS' stamp (the format entries store).

    A bare date means the whole day: start of day for since, 23:59:59 for until (both inclusive).
    '7d' / '2w' / '12h' count back from now."""
    if value is None or str(value).strip() == "":
        return None
    v = str(value).strip()
    m = _REL_RE.match(v.lower())
    if m:
        secs = int(m.group(1)) * {"h": 3600, "d": 86400, "w": 7 * 86400}[m.group(2)]
        return time.strftime(_STAMP_FMT, time.localtime((now if now is not None else time.time()) - secs))
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        try:
            time.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise AKError(f"invalid date '{v}'", "use YYYY-MM-DD, an ISO time, or 7d / 2w / 12h", None, code="AK-USAGE")
        return v + ("T23:59:59" if end else "T00:00:00")
    v2 = v.replace(" ", "T").rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return time.strftime(_STAMP_FMT, time.strptime(v2[:19], fmt))
        except ValueError:
            continue
    raise AKError(f"invalid time '{v}'", "use YYYY-MM-DD, an ISO time, or 7d / 2w / 12h", None, code="AK-USAGE")


def time_window(a) -> tuple:
    since = parse_when(getattr(a, "since", None))
    until = parse_when(getattr(a, "until", None), end=True)
    if since and until and since > until:
        raise AKError("--since is after --until", f"{since} > {until}", None, code="AK-USAGE")
    return since, until


def in_window(m: dict, since: Optional[str], until: Optional[str]) -> bool:
    stamp = str(m.get("updated") or m.get("created") or "")[:19]
    if not stamp:
        return not (since or until)
    return (not since or stamp >= since) and (not until or stamp <= until)


def cmd_memory(ctx: Ctx, a) -> Result:
    sub = a.mem_cmd
    if sub == "add":
        body = a.body if a.body is not None else sys.stdin.read()
        m = add(ctx, a.title, body, a.category, a.pin, a.related or [], a.anchor or [], a.id,
                kind=getattr(a, "kind", None), abstract=getattr(a, "abstract", None),
                overview=getattr(a, "overview", None), applies_to=getattr(a, "applies_to", None),
                merge=not getattr(a, "no_merge", False))
        out = {"id": m["id"], "category": m["category"], "pinned": m["pinned"], "anchors": m["anchors"]}
        if m.get("merged_into"):
            out.update(merged_into=m["merged_into"], similarity=m["similarity"])
        if m.get("merge"):
            out["merge_proposal"] = m["merge"]
        if m.get("masked"):
            out["masked"] = m["masked"]
            out["warning"] = "secret-like text was masked before storing; keep keys in env vars, not memory"
        return Result(out)
    if sub == "forget":
        p = _memory_path(ctx, a.id)
        if not p.exists():
            raise AKError(f"no memory '{a.id}'", "id not found", ctx.next_cmd("memory", "list"))
        p.unlink()
        return Result({"forgotten": a.id})
    if sub == "show" and str(a.id).startswith("page:"):
        pid = a.id.split(":", 1)[1]
        page = next((p for p in load_pages(ctx) if p["id"] == pid), None)
        if page is None:
            raise AKError(f"no page '{pid}'", f"pages: {', '.join(PAGES)}; draft them with memory curate --pages",
                          ctx.next_cmd("memory", "curate", "--pages"), code="AK-MEMORY")
        return Result({"id": a.id, "sources": page.get("sources"), "updated": page.get("updated"), "body": page["body"]})
    if sub == "show":
        m = get(ctx, a.id)
        st = stale_anchors(ctx, m)
        data = {k: m.get(k) for k in ("id", "title", "category", "pinned", "related", "anchors", "updated")}
        for k in ("kind", "abstract", "evidence", "contradicts", "superseded_by", "used", "helped", "applies_to"):
            if m.get(k) not in (None, [], ""):
                data[k] = m[k]
        data["maybe_stale"] = bool(st)
        if st:
            data["stale_anchors"] = st
        rel_titles = []
        for r in m.get("related") or []:
            try:
                rel_titles.append(f"{r}: {get(ctx, r).get('title', '')}")
            except AKError:
                pass
        data["related_titles"] = rel_titles
        data["body"] = ""
        room = room_for(ctx, data, reserve=120)
        body = m["body"][a.offset:]
        trunc = len(dumps(body)) > room
        if trunc:
            cut = room
            while cut > 0 and len(dumps(body[:cut])) > room:
                cut = int(cut * 0.9)
            body = body[:cut]
        data["body"] = body
        return Result(data, trunc, ctx.with_args({"--offset": a.offset + len(body)}) if trunc else None)
    if sub == "list":
        since, until = time_window(a)
        mems = [m for m in load_all(ctx) if (not a.category or m.get("category") == a.category)
                and in_window(m, since, until)]
        items = [_line(ctx, m) for m in mems][a.offset:]
        sk = {"total": len(mems), "offset": a.offset, "memories": []}
        if since or until:
            sk["window"] = {"since": since, "until": until}
        taken, tr = fill_lines(items, room_for(ctx, sk, reserve=200))
        sk["memories"] = taken
        return Result(sk, tr, ctx.with_args({"--offset": a.offset + len(taken)}) if tr else None)
    if sub == "search":
        since, until = time_window(a)
        mems = load_all(ctx)
        rows = _fts_search(ctx, mems, a.query)
        engine = "fts5"
        if rows is None:
            rows, engine = _grep_search(mems, a.query), "grep"
        by_id = {m["id"]: m for m in mems if in_window(m, since, until)}
        rows = [r for r in rows if r[0] in by_id]
        items = []
        for mid, snip in rows:
            m = by_id.get(mid)
            if not m:
                continue
            rel = [r for r in (m.get("related") or []) if r in by_id]
            line = _line(ctx, m) + f" — {snip.strip()[:160]}"
            if rel:
                line += " | related: " + ", ".join(f"{r} ({by_id[r].get('title', '')[:40]})" for r in rel[:3])
            items.append(line)
        items = items[a.offset:]
        sk = {"query": a.query, "engine": engine, "total": len(rows), "offset": a.offset, "results": []}
        if since or until:
            sk["window"] = {"since": since, "until": until}
        taken, tr = fill_lines(items, room_for(ctx, sk, reserve=200))
        sk["results"] = taken
        return Result(sk, tr, ctx.with_args({"--offset": a.offset + len(taken)}) if tr else None)
    if sub == "brief":
        return brief(ctx)
    if sub == "export":
        # Pack portability: one JSON file of entries, so a worker host can be seeded.
        doc = export_snapshot(ctx, a.path)
        return Result({"path": a.path, "entries": len(doc["entries"]), "version": doc["version"]})
    if sub == "import":
        return Result({"path": a.path, **import_snapshot(ctx, a.path, theirs=getattr(a, "theirs", False))})
    if sub == "curate":
        from . import curator

        if getattr(a, "apply", None):
            return Result(curator.apply_proposal(ctx, a.apply))
        if getattr(a, "pages", False):
            return Result(curator.propose_pages(ctx))
        if getattr(a, "from_git", False):
            from . import coldstart

            return Result(coldstart.propose_from_git(ctx, max(1, int(getattr(a, "limit", 500) or 500))))
        return Result(curator.propose(ctx, getattr(a, "task", None), getattr(a, "model", None),
                                      since=getattr(a, "since", None), mode=getattr(a, "mode", "light")))
    raise AKError(f"unknown memory subcommand {sub}", "", "agentkit memory list")


def brief(ctx: Ctx) -> Result:
    """Core (pinned) memories + titles index, ≤500 tokens total (envelope included)."""
    limit = min(ctx.budget, BRIEF_TOKENS) * 4
    mems = [m for m in load_all(ctx) if recallable(m, ctx)]
    pinned = [m for m in mems if m.get("pinned")]
    others = [m for m in mems if not m.get("pinned")]
    data: dict = {"agents_md": None, "core": [], "index": [], "total": len(mems)}
    am = _agents_md(ctx)
    truncated = False
    nxt_parts = []
    reserve = 160
    if am:
        data["agents_md"] = {"path": am["path"], "lines": am["lines"], "head": ""}
    # 1) pinned bodies (clip each), 2) titles of the rest, 3) AGENTS.md head with leftovers
    for m in pinned:
        st = stale_anchors(ctx, m)
        entry = f"{m.get('title', '')}: " + " ".join(m["body"].split())[:220] + (" [maybe_stale]" if st else "")
        if len(dumps(data)) + len(dumps(entry)) + reserve > limit:
            truncated = True
            nxt_parts.append("core")
            break
        data["core"].append(entry)
    for m in others:
        entry = _line(ctx, m)
        if len(dumps(data)) + len(dumps(entry)) + reserve > limit:
            truncated = True
            nxt_parts.append("index")
            break
        data["index"].append(entry)
    if am:
        room = limit - len(dumps(data)) - reserve
        head = " ".join(am["text"].split())
        if room > 40:
            if len(dumps(head)) > room:
                cut = room
                while cut > 0 and len(dumps(head[:cut])) + 2 > room:
                    cut = int(cut * 0.9)
                data["agents_md"]["head"] = head[:cut] + "…"
                truncated = True
                nxt_parts.append("agents")
            else:
                data["agents_md"]["head"] = head
        else:
            truncated = True
            nxt_parts.append("agents")
    nxt = None
    if truncated:
        if "index" in nxt_parts or "core" in nxt_parts:
            nxt = ctx.next_cmd("memory", "list")
        else:
            nxt = ctx.next_cmd("read", am["path"]) if am else ctx.next_cmd("memory", "list")
    return Result(data, truncated, nxt, budget_chars=limit)
