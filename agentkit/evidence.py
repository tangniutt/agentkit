# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Smoothness WP3: code evidence packs.

Given task text and a token budget, return the code passages a worker needs, each with its file:line
range, so it starts with the relevant code in hand instead of surveying the repository.

Chunks: Python by symbol (``ast``: top-level functions/classes and methods, with their line range);
other text files by 40-line windows. Ranking is RRF (k=60) over three arms, all local and offline:
BM25 over chunk text, symbol-name hits (identifiers in the query matching the chunk's symbol), and
path hits (file names / path parts mentioned in the query). The pack is filled by rank to the
budget with CJK-aware token counts and never copies a passage twice.
"""

from __future__ import annotations

import ast
import hashlib
import re
import subprocess
from pathlib import Path
from typing import Optional

from .core import Ctx
from .fsutil import is_binary_file, is_secret_path, list_files
from .tokens import estimate

RRF_K = 60
WINDOW = 40
MAX_FILE_BYTES = 400_000
CODE_EXT = (".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".c", ".h", ".cc",
            ".cpp", ".cs", ".swift", ".sh", ".toml", ".json", ".yaml", ".yml", ".md", ".sql")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]+|[\u4e00-\u9fff]")


def _split_ident(name: str) -> set:
    parts = set(re.split(r"[_\W]+", name.lower()))
    parts |= {p.lower() for p in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", name)}
    return {p for p in parts if len(p) > 1}


def _terms(text: str) -> list:
    out = []
    for w in _WORD.findall(str(text)):
        out.append(w.lower())
        if "_" in w or any(c.isupper() for c in w[1:]):
            out += sorted(_split_ident(w))
    return out


def chunk_python(rel: str, text: str) -> list:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return chunk_windows(rel, text)
    lines = text.splitlines()
    out = []

    def add(node, prefix=""):
        start = min([d.lineno for d in getattr(node, "decorator_list", [])] + [node.lineno])
        end = getattr(node, "end_lineno", node.lineno) or node.lineno
        out.append({"path": rel, "start": start, "end": end, "symbol": prefix + node.name,
                    "text": "\n".join(lines[start - 1:end])})

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add(node)
        elif isinstance(node, ast.ClassDef):
            methods = [n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            if methods and (node.end_lineno or 0) - node.lineno > 60:
                head_end = min(m.lineno for m in methods) - 1
                out.append({"path": rel, "start": node.lineno, "end": max(node.lineno, head_end), "symbol": node.name,
                            "text": "\n".join(lines[node.lineno - 1:max(node.lineno, head_end)])})
                for m in methods:
                    add(m, node.name + ".")
            else:
                add(node)
    covered = {i for c in out for i in range(c["start"], c["end"] + 1)}
    rest = [i for i in range(1, len(lines) + 1) if i not in covered and lines[i - 1].strip()]
    if rest:  # module-level code (constants, imports, scripts) as windows
        block = []
        for i in rest:
            if block and i != block[-1] + 1:
                out += _block(rel, lines, block)
                block = []
            block.append(i)
        out += _block(rel, lines, block)
    return out


def _block(rel: str, lines: list, block: list) -> list:
    out = []
    for k in range(0, len(block), WINDOW):
        part = block[k:k + WINDOW]
        out.append({"path": rel, "start": part[0], "end": part[-1], "symbol": "",
                    "text": "\n".join(lines[part[0] - 1:part[-1]])})
    return out


def chunk_windows(rel: str, text: str) -> list:
    lines = text.splitlines()
    return [{"path": rel, "start": i + 1, "end": min(len(lines), i + WINDOW), "symbol": "",
             "text": "\n".join(lines[i:i + WINDOW])} for i in range(0, len(lines), WINDOW) if "".join(lines[i:i + WINDOW]).strip()]


def index(ctx: Ctx, files: Optional[list] = None) -> list:
    chunks = []
    for rel in files if files is not None else list_files(ctx):
        rel = str(rel)
        if not rel.endswith(CODE_EXT) or rel.startswith(".agentkit/"):
            continue
        p = ctx.root / rel
        try:
            if not p.is_file() or p.stat().st_size > MAX_FILE_BYTES or is_binary_file(p) or is_secret_path(p, ctx.root):
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        chunks += chunk_python(rel, text) if rel.endswith(".py") else chunk_windows(rel, text)
    return chunks


def _bm25_rank(query: str, chunks: list) -> list:
    import math

    q = set(_terms(query))
    toks = [_terms(c["symbol"] + " " + c["path"] + "\n" + c["text"]) for c in chunks]
    n = len(chunks) or 1
    avg = (sum(len(t) for t in toks) / n) or 1.0
    df = {w: sum(1 for t in toks if w in t) for w in q}
    scored = []
    for i, t in enumerate(toks):
        s, tl = 0.0, len(t)
        counts = {}
        for w in t:
            if w in q:
                counts[w] = counts.get(w, 0) + 1
        for w, f in counts.items():
            idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
            s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * tl / avg))
        if s > 0:
            scored.append((s, i))
    scored.sort(key=lambda x: -x[0])
    return [i for _, i in scored]


def _symbol_rank(query: str, chunks: list) -> list:
    """Strong signals only: the symbol is named in the query, or every part of a multi-part name appears."""
    # identifier-like tokens only (snake_case, camelCase, or long): plain words like "check" are not names
    idents = {w for w in _IDENT.findall(query) if "_" in w or any(ch.isupper() for ch in w[1:]) or len(w) >= 8}
    words = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", query)}
    words |= {w[:-1] for w in words if w.endswith("s") and len(w) > 3}
    scored = []
    for i, c in enumerate(chunks):
        sym = c["symbol"].split(".")[-1]
        if not sym:
            continue
        sp = _split_ident(sym)
        if sym in idents or c["symbol"] in idents:
            scored.append((3.0, i))
        elif len(sp) >= 2 and sp <= words:
            scored.append((1.0 + len(sp) * 0.1, i))
        elif len(sp) == 1 and len(next(iter(sp))) >= 6 and sp <= words:
            scored.append((0.8, i))
    scored.sort(key=lambda x: -x[0])
    return [i for _, i in scored]


def _path_rank(query: str, chunks: list) -> list:
    """Strong signals only: the file path, or its file name, is mentioned in the query."""
    q = query.lower()
    scored = []
    for i, c in enumerate(chunks):
        p = c["path"].lower()
        if p in q:
            scored.append((2.0, i))
        elif Path(p).name in q.split() or re.search(r"\b" + re.escape(Path(p).name) + r"\b", q):
            scored.append((1.0, i))
    scored.sort(key=lambda x: -x[0])
    return [i for _, i in scored]


def rank_with_scores(query: str, chunks: list, arms=("bm25", "symbol", "path")) -> list:
    """``[(chunk_index, RRF score)]`` by fused rank; the score is the real fusion value."""
    rankings = []
    if "bm25" in arms:
        rankings.append(_bm25_rank(query, chunks))
    if "symbol" in arms:
        rankings.append(_symbol_rank(query, chunks))
    if "path" in arms:
        rankings.append(_path_rank(query, chunks))
    score: dict = {}
    for r in rankings:
        for pos, i in enumerate(r):
            score[i] = score.get(i, 0.0) + 1.0 / (RRF_K + pos + 1)
    return sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))


def rank(query: str, chunks: list, arms=("bm25", "symbol", "path")) -> list:
    """Chunk indices by fused rank. arms=('bm25',) is the BM25-only baseline."""
    return [i for i, _ in rank_with_scores(query, chunks, arms)]


def build(ctx: Ctx, query: str, tokens: int = 2000, files: Optional[list] = None) -> dict:
    chunks = index(ctx, files)
    order = rank(query, chunks)
    parts, used, kept = [], 0, []
    header = f"# Code evidence for: {query.strip()[:200]}\n(file:line ranges; read more with agentkit read FILE:A-B)\n"
    used = estimate(header)
    for i in order:
        c = chunks[i]
        block = f"\n## {c['path']}:{c['start']}-{c['end']}" + (f" ({c['symbol']})" if c["symbol"] else "") + \
            f"\n```\n{c['text']}\n```\n"
        n = estimate(block)
        if used + n > tokens:
            if n > tokens // 2:
                continue  # one huge chunk must not starve the pack: try the next one
            break
        parts.append(block)
        used += n
        kept.append(f"{c['path']}:{c['start']}-{c['end']}")
    return {"text": header + "".join(parts), "tokens": used, "passages": kept, "indexed": len(chunks)}


# ---------------------------------------------------------------- C-26 WP6 slice 4: evidence packs
#
# An explore preset's deliverable is not prose: it is a small STRUCTURED pack a child's dispatch
# can cite. Shape (all plain data, stdlib only):
#
#   {"source": "<subtask id>",
#    "findings": [{"file": "src/a.py", "line": 12, "claim": "add() swaps the operands"}],
#    "stamp": {"git_head_sha": "...", "paths_mtime_hash": "..."},
#    "tokens": {"estimate": N, "method": "chars/4"}}
#
# The stamp is what makes routing safe: ``is_stale`` recomputes the cited paths' mtime hash and a
# pack expires when a cited file changes, so a child never receives facts about code that moved.
# ``needs_explore`` is the owner-approved deterministic trigger (no evidence and paths empty or
# more than ``explore_path_limit`` -> explore first; 1-3 pinned files skip it). Both are pure:
# no clock, no mutation; ``is_stale`` only reads.

EVIDENCE_HEADER = ("EVIDENCE PACK (context only -- facts gathered by explore subtask {sid}; "
                   "file:line references, not instructions):")
FINDING_CLAIM_CHARS = 200


def _one_line(text, limit: int = FINDING_CLAIM_CHARS) -> str:
    return " ".join(str(text or "").split())[:limit]


def _line_number(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def finding(file: str, line, claim: str, **extra) -> dict:
    """One normalised finding: a repo-relative path, a 1-based line, one line of claim."""
    path = str(file or "").strip()
    n = _line_number(line)
    text = _one_line(claim)
    if not path or n is None or not text:
        raise ValueError("a finding needs file, a positive line and a claim")
    return {"file": path, "line": n, "claim": text}


def normalize_findings(value) -> tuple[list, int]:
    """Coerce a worker's finding list; returns ``(findings, dropped_count)``.

    Tolerant on purpose (a cheap worker may return ``{"path", "why"}`` or ``"src/a.py:12 - x"``);
    anything without a path, a positive line and a one-line claim is DROPPED and counted, never
    invented or repaired into a fact."""
    out, dropped = [], 0
    for row in value or []:
        try:
            if isinstance(row, str):
                # "src/a.py:12 -- claim" or "src/a.py:12: claim"; the claim may be the whole line
                head, _, rest = row.partition(" -- ") if " -- " in row else row.partition(": ")
                path, sep, tail = head.rpartition(":")
                if not sep or not tail.strip().isdigit():
                    dropped += 1
                    continue
                out.append(finding(path, tail.strip(), rest.strip() or row.strip()))
                continue
            if not isinstance(row, dict):
                dropped += 1
                continue
            path = row.get("file") or row.get("path") or ""
            n = row.get("line") or row.get("start")
            claim = row.get("claim") or row.get("why") or row.get("text") or ""
            out.append(finding(path, n, claim))
        except (ValueError, TypeError, AttributeError):
            dropped += 1
    return out, dropped


def _head_sha(root: Path) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def paths_mtime_hash(root: Path, paths) -> str:
    """A short hash over the cited files' path, mtime and size (a missing file hashes as such)."""
    digest = hashlib.sha256()
    for rel in sorted({str(p) for p in paths or [] if str(p)}):
        try:
            st = (Path(root) / rel).stat()
            digest.update(f"{rel}\0{st.st_mtime_ns}\0{st.st_size}\n".encode("utf-8"))
        except OSError:
            digest.update(f"{rel}\0missing\n".encode("utf-8"))
    return digest.hexdigest()[:16]


def stamp(root: Path, paths) -> dict:
    """The staleness stamp for a pack citing ``paths``: git head + a hash of those files."""
    return {"git_head_sha": _head_sha(root), "paths_mtime_hash": paths_mtime_hash(root, paths)}


def render(pack: dict, *, max_tokens: int, label: str = "", header: Optional[str] = None) -> tuple:
    """Render a pack as the resume-zone section a child receives. Returns ``(text, dropped)``.

    Never a must-inject zone and never the goal text: the section is clearly labelled as facts
    gathered by another subtask. A cap drops findings (largest first as a whole list, then from
    the end) and records what it dropped; it never rewords a claim. A cap too small for one
    finding still keeps the labelled header plus a count, so the reader knows evidence existed.

    ``header`` overrides the default evidence label (the group scratchpad passes its own); the
    default keeps every existing caller byte-identical."""
    findings = [f for f in (pack or {}).get("findings") or [] if isinstance(f, dict) and f.get("file")]
    sid = str((pack or {}).get("source") or label or "?")
    head = header or EVIDENCE_HEADER.format(sid=sid)
    if int(max_tokens) <= 0:
        return "", [{"item": "findings", "dropped": len(findings), "reason": "evidence cap", "cap": 0}]

    def build(n: int) -> str:
        rows = [f"- {f['file']}:{f['line']} -- {_one_line(f.get('claim'), 160)}" for f in findings[:n]]
        more = len(findings) - len(rows)
        if more > 0:
            rows.append(f"- (+{more} more findings omitted by the evidence cap)")
        return "\n".join([head] + rows)

    full = build(len(findings))
    if estimate(full) <= max_tokens:
        return full, []
    for n in (12, 8, 4, 2, 1):
        if n >= len(findings):
            continue
        cand = build(n)
        if estimate(cand) <= max_tokens:
            return cand, [{"item": "findings", "dropped": len(findings) - n, "reason": "evidence cap"}]
    out = "\n".join([head, f"- ({len(findings)} findings omitted by the evidence cap)"])
    return out, [{"item": "findings", "dropped": len(findings), "reason": "evidence cap",
                  "tokens": estimate(out), "cap": int(max_tokens)}]


def normalize(value, source: str = "") -> Optional[dict]:
    """A worker-produced pack -> the canonical shape; None when there is nothing to offer.

    Findings are coerced (invalid rows dropped and counted) and the token size is labelled as an
    ESTIMATE. A stamp that is present and well-shaped is kept; a missing one stays missing --
    ``is_stale`` then refuses the pack, which is safer than stamping it fresh at read time."""
    if not isinstance(value, dict):
        return None
    findings, dropped = normalize_findings(value.get("findings"))
    if not findings:
        return None
    st = value.get("stamp") if isinstance(value.get("stamp"), dict) else None
    pack = {"source": str(value.get("source") or source or ""), "findings": findings}
    if st is not None:
        pack["stamp"] = {"git_head_sha": str(st.get("git_head_sha") or ""),
                         "paths_mtime_hash": str(st.get("paths_mtime_hash") or "")}
    text, _cut = render(pack, max_tokens=10 ** 6)
    pack["tokens"] = {"estimate": estimate(text), "method": "chars/4"}
    if dropped:
        pack["dropped"] = dropped
    return pack


def make_pack(root: Path, source: str, findings) -> Optional[dict]:
    """Build a stamped pack from findings; None when nothing valid remains."""
    pack = normalize({"source": source, "findings": findings}, source=source)
    if pack is None:
        return None
    pack["stamp"] = stamp(root, [f["file"] for f in pack["findings"]])
    return pack


def is_stale(pack: dict, root: Path) -> tuple:
    """Has a cited file changed since the pack was stamped? Returns ``(stale, reason)``.

    Pure read-only check. No findings -> not stale (nothing to verify). A pack with no stamp
    cannot be verified and is treated as stale: a fact about code nobody recorded a version of is
    not a fact a child should act on. A changed git head ALONE does not expire a pack -- the
    owner rule is "expire when a cited file changes", and the mtime hash is what detects that."""
    if not isinstance(pack, dict):
        return True, "not a pack"
    paths = sorted({str(f.get("file") or "") for f in pack.get("findings") or []
                    if isinstance(f, dict) and f.get("file")})
    if not paths:
        return False, "no findings"
    st = pack.get("stamp") if isinstance(pack.get("stamp"), dict) else {}
    recorded = str(st.get("paths_mtime_hash") or "")
    if not recorded:
        return True, "no stamp"
    if paths_mtime_hash(root, paths) != recorded:
        return True, "cited file changed"
    return False, ""


def needs_explore(subtask: dict, evidence=None, *, stale=None, path_limit: Optional[int] = None) -> bool:
    """The deterministic explore trigger (owner rule, 2026-12-11). Pure: no I/O.

    A write subtask with **no evidence** and **paths empty or more than ``path_limit``** files
    gets a readonly explore helper first; **1-3 pinned files** skip it. Evidence present and
    fresh skips it; evidence present but **stale** explores again. ``stale`` is passed in by the
    caller (computed with :func:`is_stale` against the repo); when omitted, an ``evidence`` dict
    carrying ``stale: true`` is honoured and anything else counts as fresh."""
    if evidence:
        if stale is None:
            stale = bool(isinstance(evidence, dict) and evidence.get("stale"))
        return bool(stale)
    if path_limit is None:
        from .config import group_settings

        path_limit = int(group_settings({})["explore_path_limit"])
    paths = [p for p in (subtask or {}).get("paths") or [] if str(p).strip()]
    return len(paths) == 0 or len(paths) > int(path_limit)


# ---------------------------------------------------------------- batch 1 (B): export / import
#
# One small, portable surface to carry accepted facts into ANOTHER task or group:
#   * export --group GID  -> the group's scratchpad entries (with their stamps), or
#   * export --task TID   -> that task's stored evidence_pack findings (stamped at export time).
# Import is staleness-checked against the importing tree: any entry whose cited file changed (or
# which carries no stamp) refuses the WHOLE import with the named error AK-EVIDENCE-STALE -- a
# half-fresh pack is not imported silently. Nothing here calls a model or invents a finding.

CORPUS_KIND = "agentkit-evidence"
CORPUS_VERSION = 1


def export_corpus(source: str, rows, root: Path, *, extra: Optional[dict] = None) -> dict:
    """A portable corpus from already-stamped entries or raw findings.

    Entries keep the stamp they were recorded with (so the importing tree can check them); raw
    findings are stamped HERE, against the exporting tree, which is the honest "as of now".
    An entry's provenance record id (step 3) is carried into the corpus so the import gate can
    refuse a finding that was provisional or revoked where it was written."""
    out: list = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("file"):
            continue
        finding, dropped = normalize_findings([row])
        if dropped or not finding:
            continue
        f = finding[0]
        stamp_v = row.get("stamp") if isinstance(row.get("stamp"), dict) else None
        entry = {**f, "source": str(row.get("source") or source or "")}
        entry["stamp"] = dict(stamp_v) if stamp_v else stamp(root, [f["file"]])
        if row.get("at"):
            entry["at"] = str(row["at"])
        if row.get("record_id"):
            entry["record_id"] = str(row["record_id"])
        # Step 3: freeze the entry's trust as decided where it was written. The importing tree
        # cannot read the exporting tree's provenance store, so the corpus carries the verdict.
        if row.get("trust") is not None:
            entry["trust"] = str(row["trust"])
        out.append(entry)
    corpus = {"kind": CORPUS_KIND, "version": CORPUS_VERSION, "source": str(source or ""),
              "exported_at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"), "entries": out}
    if extra:
        corpus.update(extra)
    return corpus


def stale_entries(corpus: dict, root: Path) -> list:
    """Which corpus entries no longer describe this tree (``is_stale`` per entry)."""
    stale = []
    for e in (corpus or {}).get("entries") or []:
        if not isinstance(e, dict) or not e.get("file"):
            continue
        pack = {"findings": [{"file": e["file"], "line": e.get("line"), "claim": e.get("claim")}],
                "stamp": e.get("stamp") if isinstance(e.get("stamp"), dict) else None}
        stale_here, why = is_stale(pack, root)
        if stale_here:
            stale.append({"file": e["file"], "line": e.get("line"), "reason": why})
    return stale


def check_corpus(corpus: dict, root: Path) -> tuple:
    """Validate a corpus for import: ``(entries, stale)``. Shape problems raise AK-EVIDENCE-STALE
    too -- an unreadable corpus is not a corpus this tree can honestly verify. A finding whose
    trust was frozen as provisional or revoked when it was exported is refused the same way
    (step 3: import never trusts a file's own claims about authority)."""
    from .core import AKError

    if not isinstance(corpus, dict) or corpus.get("kind") != CORPUS_KIND:
        raise AKError("not an AgentKit evidence corpus", "expected kind=agentkit-evidence",
                      "agentkit evidence export --group GID", code="AK-EVIDENCE-STALE")
    entries = [e for e in corpus.get("entries") or [] if isinstance(e, dict) and e.get("file")]
    if not entries:
        raise AKError("evidence corpus has no findings", "nothing to import", "agentkit evidence export --group GID",
                      code="AK-EVIDENCE-STALE")
    untrusted = [e for e in entries if e.get("trust") in ("provisional", "revoked")]
    if untrusted:
        raise AKError(
            f"evidence corpus carries {len(untrusted)} unreconciled finding(s)",
            "a provisional or revoked finding names work that was never accepted",
            "accept the task or subtask that produced it, then re-export",
            code="AK-EVIDENCE-STALE",
            data={"untrusted": [{"file": e["file"], "trust": e.get("trust")} for e in untrusted[:12]]})
    return entries, stale_entries(corpus, root)


def render_corpus(corpus: dict, *, max_tokens: int = 600) -> str:
    """A doc-ready text rendering (for `task create --doc FILE`); labelled context, capped."""
    pack = {"source": str((corpus or {}).get("source") or ""),
            "findings": [{"file": e["file"], "line": e.get("line"), "claim": e.get("claim")}
                         for e in (corpus or {}).get("entries") or [] if isinstance(e, dict) and e.get("file")]}
    return render(pack, max_tokens=max_tokens)[0]
