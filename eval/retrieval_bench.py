# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Smoothness acceptance: retrieval eval set, hybrid vs BM25-only, plus a sabotage control.

  python -m eval.retrieval_bench [--json OUT]

Memory surface: 32 entries written from this project's real history (lessons, decisions, conventions,
with the files they bind as anchors) and 24 task-style queries with known-relevant entries.
Code surface: 24 queries against agentkit's own source with the known-relevant file:symbol.
Arms: BM25-only (FTS / chunk BM25) vs hybrid (RRF k=60: memory = FTS + anchor hits + recency; code =
BM25 + symbol hits + path hits). Sabotage: the hybrid with its structural arm scrambled (anchors
shuffled across entries / symbol names shuffled across chunks) must score strictly worse than the
real hybrid, or the comparison proves nothing. Exit 0 only when every gate holds.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agentkit import evidence, memory  # noqa: E402
from agentkit.core import Ctx  # noqa: E402

FIX = HERE / "fixtures" / "retrieval"


def metrics(ranked: list, relevant: list, k: int = 5) -> tuple:
    top = ranked[:k]
    recall = len([r for r in relevant if r in top]) / len(relevant)
    rr = 0.0
    for i, x in enumerate(ranked):
        if x in relevant:
            rr = 1.0 / (i + 1)
            break
    return recall, rr


def _avg(rows: list) -> dict:
    n = len(rows) or 1
    return {"recall@5": round(sum(r[0] for r in rows) / n, 3), "mrr": round(sum(r[1] for r in rows) / n, 3)}


def _seed(root: Path, entries: list) -> Ctx:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    ctx = Ctx(root=root, cwd=root)
    for e in entries:
        memory._write(ctx, {"id": e["id"], "title": e["title"], "category": e["category"], "pinned": False,
                            "related": [], "anchors": e["anchors"], "source": "host", "created": e["updated"],
                            "updated": e["updated"], "body": e["body"]})
    return ctx


def memory_surface() -> dict:
    data = json.loads((FIX / "memory.json").read_text(encoding="utf-8"))
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = _seed(Path(tmp) / "real", data["entries"])
        mems = memory.load_all(ctx)
        bm, hy = [], []
        for q in data["queries"]:
            rows = memory._fts_search(ctx, mems, q["q"]) or []
            bm.append(metrics([r[0] for r in rows], q["relevant"]))
            hy.append(metrics([m["id"] for m in memory.select_for_task(ctx, q["q"], limit=50)], q["relevant"]))
        rng = random.Random(7)
        anchors = [e["anchors"] for e in data["entries"]]
        rng.shuffle(anchors)
        broken = [{**e, "anchors": a} for e, a in zip(data["entries"], anchors)]
        bctx = _seed(Path(tmp) / "sabotage", broken)
        sb = [metrics([m["id"] for m in memory.select_for_task(bctx, q["q"], limit=50)], q["relevant"])
              for q in data["queries"]]
    out = {"queries": len(data["queries"]), "entries": len(data["entries"]),
           "bm25": _avg(bm), "hybrid": _avg(hy), "sabotage": _avg(sb)}
    return out


def code_surface() -> dict:
    data = json.loads((FIX / "code.json").read_text(encoding="utf-8"))
    root = HERE.parent
    ctx = Ctx(root=root, cwd=root)
    files = sorted(str(p.relative_to(root)) for p in (root / "agentkit").rglob("*.py"))
    chunks = evidence.index(ctx, files)
    keys = [f"{c['path']}:{c['symbol'].split('.')[-1]}" if c["symbol"] else f"{c['path']}:" for c in chunks]

    def run(chs, arms):
        res = []
        for q in data["queries"]:
            order = evidence.rank(q["q"], chs, arms)
            ranked = list(dict.fromkeys(keys[i] for i in order))
            res.append(metrics(ranked, q["relevant"]))
        return res

    bm = run(chunks, ("bm25",))
    hy = run(chunks, ("bm25", "symbol", "path"))
    rng = random.Random(7)
    names = [c["symbol"] for c in chunks]
    rng.shuffle(names)
    broken = [{**c, "symbol": s} for c, s in zip(chunks, names)]
    sb = run(broken, ("bm25", "symbol", "path"))
    return {"queries": len(data["queries"]), "chunks": len(chunks), "bm25": _avg(bm), "hybrid": _avg(hy),
            "sabotage": _avg(sb)}


def gates(s: dict) -> list:
    fails = []
    for name, r in s.items():
        if not (r["hybrid"]["recall@5"] > r["bm25"]["recall@5"] and r["hybrid"]["mrr"] > r["bm25"]["mrr"]):
            fails.append(f"{name}: hybrid does not beat BM25-only on recall@5 and MRR")
        if not (r["sabotage"]["mrr"] < r["hybrid"]["mrr"] and r["sabotage"]["recall@5"] <= r["hybrid"]["recall@5"]):
            fails.append(f"{name}: the sabotaged hybrid is not strictly worse")
    return fails


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    s = {"memory": memory_surface(), "code": code_surface()}
    print("| surface | queries | arm | recall@5 | MRR |")
    print("|---|---|---|---|---|")
    for name, r in s.items():
        for arm in ("bm25", "hybrid", "sabotage"):
            print(f"| {name} | {r['queries']} | {arm} | {r[arm]['recall@5']:.3f} | {r[arm]['mrr']:.3f} |")
    fails = gates(s)
    print("gates: " + ("PASS" if not fails else "FAIL - " + "; ".join(fails)))
    if a.json:
        Path(a.json).write_text(json.dumps({"surfaces": s, "fails": fails}, indent=1))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
