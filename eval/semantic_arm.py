# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline semantic recall arm: char 3-5gram TF-IDF cosine, ablated as a 4th RRF arm.

Recall is a lexical three-arm RRF fusion (FTS bm25, anchor hits, recency; k=60). The semantic
arm stays behind an eval gate because it once needed an embedding service, which this project
does not allow (free/offline). A char n-gram TF-IDF cosine needs no network, no model, no
download: it is the offline stand-in for "semantic" recall.

This module is measurement only. It scores entries against a brief with char 3-5gram TF-IDF
cosine, fuses that as a fourth RRF arm at two weights (0.5 and 1.0), and reports the deltas
against the current three-arm fusion on the real corpus.

Usage::

    python -m eval.semantic_arm --root . --corpus eval/corpus_real.json [--json]

The ship decision is by measurement, recorded in CHANGELOG.md: a weight is only "promoted" when
it strictly raises coverage and never drops a baseline id out of the fused top-k. No promotion
means ``agentkit/memory.py`` is left byte-unchanged.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
from pathlib import Path

from agentkit import memory
from agentkit.core import Ctx

NGRAM_MIN = 3
NGRAM_MAX = 5
WEIGHTS = (0.5, 1.0)
# Below this many briefs a delta is reported but never read as a ship verdict.
SMALL_N = 10
_WORD = re.compile(r"\w+", flags=re.UNICODE)


def ngrams(text: str) -> list:
    """Char 3-5grams of a string, lowercased, in first-seen order (deterministic).

    ``"abcd"`` -> ``["abc", "bcd", "abcd"]``: a 3-gram window and the 4-gram, no padding.
    Short strings yield the n-grams they can hold; the empty string yields none."""
    s = str(text or "").lower()
    out = []
    seen = set()
    for n in range(NGRAM_MIN, NGRAM_MAX + 1):
        for i in range(0, len(s) - n + 1):
            g = s[i:i + n]
            if g not in seen:
                seen.add(g)
                out.append(g)
    return out


def _vectors(entries: list) -> list:
    """One TF-IDF cosine ranking helper: per-entry n-gram term vectors and their norms."""
    docs = [ngrams(str(e.get("title") or "") + " " + str(e.get("body") or "")) for e in entries]
    n = len(docs) or 1
    df: dict = {}
    for grams in docs:
        for g in set(grams):
            df[g] = df.get(g, 0) + 1
    idf = {g: math.log(1.0 + n / c) for g, c in df.items()}
    vecs = []
    for grams in docs:
        tf: dict = {}
        for g in grams:
            tf[g] = tf.get(g, 0) + 1
        vec = {g: (1.0 + math.log(c)) * idf[g] for g, c in tf.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        vecs.append((vec, norm))
    return vecs


def rank(entries: list, query: str, *, min_score: float = 0.05) -> list:
    """``[(entry id, cosine)]`` for entries whose char-ngram cosine clears ``min_score``.

    Deterministic tie-break: higher score, then entry id. An empty query returns ``[]`` --
    cosine against a zero vector is undefined, and an arm must not invent evidence."""
    if not entries or not ngrams(query):
        return []
    vecs = _vectors(entries)
    qtf: dict = {}
    for g in ngrams(query):
        qtf[g] = qtf.get(g, 0) + 1
    # the query is not a store document: reuse the corpus IDF, 1.0 for unseen n-grams
    n = len(entries) or 1
    qvec = {g: (1.0 + math.log(c)) * math.log(1.0 + n / 1) for g, c in qtf.items()}
    qnorm = math.sqrt(sum(v * v for v in qvec.values())) or 1.0
    out = []
    for e, (vec, norm) in zip(entries, vecs):
        dot = sum(w * vec[g] for g, w in qvec.items() if g in vec)
        if dot <= 0:
            continue
        sc = dot / (norm * qnorm)
        if sc >= min_score:
            out.append((e["id"], round(sc, 6)))
    out.sort(key=lambda x: (-x[1], x[0]))
    return out


def fuse(arms: dict, semantic: list, weight: float, *, k: int = None) -> list:
    """Three-arm RRF plus optionally the semantic arm; ``[(id, score)]`` in fused order.

    The semantic arm's contribution is ``weight / (k + r + 1)`` -- RRF like the others, so a
    weight of 0.0 reproduces the baseline ranking exactly. Each arm is capped at the same
    ``limit`` the real fusion uses so a long arm cannot outvote a short one by length."""
    kk = memory.RRF_K if k is None else k
    score: dict = {}
    for arm, ranking in arms.items():
        w = memory.RRF_WEIGHTS.get(arm, 0.0)
        for r, (mid, _sc) in enumerate(ranking):
            score[mid] = score.get(mid, 0.0) + w / (kk + r + 1)
    if weight:
        for r, (mid, _sc) in enumerate(semantic):
            score[mid] = score.get(mid, 0.0) + weight / (kk + r + 1)
    return sorted(score.items(), key=lambda x: (-x[1], x[0]))


def _overlap(a: list, b: list, k: int) -> float:
    """Fraction of the top-k two rankings share in [0, 1] (``recall_measure`` reports the count)."""
    return len(set(a[:k]) & set(b[:k])) / k if k else 0.0


def _block(per_brief: list, store_ids: list, floor: float, limit: int) -> dict:
    """Roll a fused ranking over every brief up into the ablation metrics."""
    briefs = len(per_brief)
    recalled: dict = {}
    for r in per_brief:
        for mid in r["fused"]:
            recalled[mid] = recalled.get(mid, 0) + 1
    covered = sum(1 for r in per_brief if any(sc >= floor for sc in r["scores"].values()))
    over_half = [mid for mid in store_ids if briefs and recalled.get(mid, 0) > briefs / 2]
    never = [mid for mid in store_ids if not recalled.get(mid)]
    return {
        "coverage": {"briefs": briefs, "briefs_covered": covered,
                     "rate": round(covered / briefs, 6) if briefs else 0.0},
        "noise": over_half,
        "dead_weight": never,
        "recall_counts": {mid: recalled.get(mid, 0) for mid in store_ids},
        "promoted": [], "demoted": [],
        "limit": limit,
    }


def ablate(root, corpus_path, *, limit: int = 5, entries: list = None, corpus: list = None) -> dict:
    """Measure the semantic arm at weights 0.5 and 1.0 against the current three-arm fusion.

    ``entries`` / ``corpus`` short-circuit the store and corpus file (tests and the synthetic
    paraphrase set). Otherwise the live store under ``root`` and ``corpus_path`` are read."""
    root = Path(root).resolve()
    ctx = Ctx(root=root, cwd=root)
    from agentkit import pack

    if entries is None:
        entries = [m for m in memory.load_all(ctx) if not m.get("superseded_by")]
    if corpus is None:
        raw = json.loads(Path(corpus_path).read_text(encoding="utf-8"))
        rows = raw.get("entries", []) if isinstance(raw, dict) else raw
        corpus = [{"brief_id": str(e.get("id") or f"corpus-{i}"), "brief": str(e.get("brief") or "")}
                  for i, e in enumerate(rows)]
    floor = float(pack.MEMORY_FLOOR)
    store_ids = sorted(m["id"] for m in entries)

    base_rows, sem_rows = [], []
    agree = {str(w): [] for w in WEIGHTS}
    for item in corpus:
        brief = item["brief"]
        arms = _arms(ctx, entries, brief, limit)
        semantic = rank(entries, brief)
        base = fuse(arms, [], 0.0, k=memory.RRF_K)[:limit]
        # per the real fusion only ids any arm produced can come back; the semantic arm adds its own
        base_ids = [mid for mid, _ in base]
        base_scores = dict(base)
        base_rows.append({"brief_id": item["brief_id"], "fused": base_ids, "scores": base_scores})
        for w in WEIGHTS:
            fused = fuse(arms, semantic, w, k=memory.RRF_K)[:limit]
            ids = [mid for mid, _ in fused]
            sem_rows.append({"weight": w, "brief_id": item["brief_id"], "fused": ids,
                             "scores": dict(fused)})
            agree[str(w)].append(_overlap(base_ids, ids, limit))

    base_block = _block(base_rows, store_ids, floor, limit)
    arms_out = {}
    for w in WEIGHTS:
        rows = [r for r in sem_rows if r["weight"] == w]
        block = _block(rows, store_ids, floor, limit)
        base_recall = base_block["recall_counts"]
        block["promoted"] = [mid for mid in store_ids
                             if block["recall_counts"].get(mid, 0) > base_recall.get(mid, 0)]
        block["demoted"] = [mid for mid in store_ids
                            if block["recall_counts"].get(mid, 0) < base_recall.get(mid, 0)]
        block["agreement"] = round(statistics.mean(agree[str(w)]), 6) if agree[str(w)] else 0.0
        block["coverage_delta"] = round(block["coverage"]["rate"] - base_block["coverage"]["rate"], 6)
        gain = block["coverage"]["rate"] > base_block["coverage"]["rate"]
        block["ship"] = bool(gain and not block["demoted"])
        arms_out[str(w)] = block

    base_block["agreement"] = 1.0
    base_block["coverage_delta"] = 0.0
    return {
        "briefs": len(corpus),
        "store_entries": len(store_ids),
        "store_state": memory.store_state(ctx),
        "floor": floor,
        "k": memory.RRF_K,
        "weights": list(WEIGHTS),
        "baseline": base_block,
        "arms": arms_out,
        "verdict": _verdict(arms_out, len(corpus)),
        "limits": [
            "Char n-gram cosine measures shared substrings, not meaning: a true paraphrase with "
            "no shared 3-gram scores 0. Do not read a hit as relevance.",
            "The corpus carries no relevance labels: coverage is a floor-passing rate, not recall@k.",
            f"Store is {len(store_ids)} entries over {len(corpus)} briefs; a one-brief flip moves "
            "a coverage rate by " + (f"{1 / len(corpus):.3f}" if corpus else "n/a") + ".",
            "Weight is fixed (0.5, 1.0); tuning it on the same corpus is not measured here.",
        ],
    }


def _verdict(arms_out: dict, briefs: int) -> dict:
    """Ship only on a clear, weight-consistent improvement; otherwise keep the default off."""
    shipped = [w for w, b in arms_out.items() if b["ship"]]
    if briefs < SMALL_N:
        return {"ship": False, "weights": shipped,
                "note": f"{briefs} brief(s): too few to ship or reject; measurement only"}
    if shipped:
        return {"ship": True, "weights": shipped,
                "note": "coverage rose and no baseline hit was demoted at weight " + ", ".join(shipped)}
    return {"ship": False, "weights": [],
            "note": "no weight raised coverage without demoting a baseline hit: default stays off"}


def _arms(ctx: Ctx, entries: list, query: str, limit: int) -> dict:
    """The three existing arm rankings, built exactly as ``memory.select_for_task`` builds them."""
    mems = [m for m in entries if not m.get("superseded_by")]
    rows = memory._fts_search(ctx, mems, query)
    if rows is None:
        rows = memory._grep_search(mems, query)
    by_id = {m["id"]: m for m in mems}
    fts = [mid for mid, _ in rows if mid in by_id]
    paths = set(memory._QPATH.findall(str(query or "")))
    words = {w.lower() for w in memory._WORD.findall(str(query or ""))}
    unique = memory._unique_stems(mems)

    def hits(m):
        return memory.anchor_hits(m.get("anchors"), paths, words, unique)

    anchored = sorted([m["id"] for m in mems if hits(m)], key=lambda i: -hits(by_id[i]))
    cands = list(dict.fromkeys(fts + anchored))
    recent = sorted(cands, key=lambda i: str(by_id[i].get("updated") or ""), reverse=True)
    out = {}
    for arm, ranking in (("fts", fts), ("anchor", anchored), ("recency", recent)):
        out[arm] = [(mid, memory.RRF_WEIGHTS[arm] / (memory.RRF_K + r + 1))
                    for r, mid in enumerate(ranking[:limit])]
    return out


def synthetic_paraphrase_set() -> list:
    """retrieval_bench-style paraphrase briefs with no shared words, from its memory fixture.

    Each row is ``{brief_id, brief, relevant}``; the brief is a hand-written paraphrase of a
    fixture entry's title+body that shares no word with it, so only substring structure can
    match. The set is synthetic and small -- a wiring smoke test, not a quality claim."""
    fix = Path(__file__).resolve().parent / "fixtures" / "retrieval" / "memory.json"
    try:
        data = json.loads(fix.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = []
    for q in data.get("queries") or []:
        relevant = list(q.get("relevant") or [])
        if not relevant:
            continue
        entry = next((e for e in data.get("entries") or [] if e["id"] == relevant[0]), None)
        if entry is None:
            continue
        rows.append({"brief_id": "para-" + entry["id"], "brief": str(q.get("q") or ""),
                     "relevant": relevant})
    return rows


def result_json(result: dict) -> str:
    return json.dumps(result, indent=2, sort_keys=True)


def summary_line(result: dict) -> str:
    rows = ["weight\tcoverage\tcoverage_delta\tagreement@k\tnoise\tdead_weight\tpromoted\tdemoted\tship"]
    rows.append(f"0.0(baseline)\t{result['baseline']['coverage']['briefs_covered']}"
                f"/{result['baseline']['coverage']['briefs']}\t0.0000\t1.0000"
                f"\t{len(result['baseline']['noise'])}\t{len(result['baseline']['dead_weight'])}"
                "\t-\t-\t-")
    for w in result["weights"]:
        b = result["arms"][str(w)]
        rows.append(f"{w}\t{b['coverage']['briefs_covered']}/{b['coverage']['briefs']}"
                    f"\t{b['coverage_delta']:+.4f}\t{b['agreement']:.4f}"
                    f"\t{len(b['noise'])}\t{len(b['dead_weight'])}"
                    f"\t{len(b['promoted'])}\t{len(b['demoted'])}\t{'yes' if b['ship'] else 'no'}")
    rows.append("verdict\t" + ("ship " + ",".join(result["verdict"]["weights"])
                               if result["verdict"]["ship"] else "keep default off")
                + "\t" + result["verdict"]["note"])
    for lim in result.get("limits") or []:
        rows.append("# " + lim)
    return "\n".join(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="offline char-ngram semantic arm ablation")
    ap.add_argument("--root", default=".")
    ap.add_argument("--corpus", default="eval/corpus_real.json")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--synthetic", action="store_true", help="use the retrieval_bench paraphrase set")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    corpus = synthetic_paraphrase_set() if a.synthetic else None
    result = ablate(a.root, a.corpus, limit=a.limit, corpus=corpus)
    print(result_json(result) if a.json else summary_line(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
