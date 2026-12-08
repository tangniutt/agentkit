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
import re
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


def rank(query: str, chunks: list, arms=("bm25", "symbol", "path")) -> list:
    """Chunk indices by fused rank. arms=('bm25',) is the BM25-only baseline."""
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
    return sorted(score, key=lambda i: (-score[i], i))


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
