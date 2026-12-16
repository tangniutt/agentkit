# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline recall-quality measurement over the real corpus briefs.

Memory retrieval is a lexical three-arm RRF fusion (FTS bm25, anchor hits, recency; k=60,
weights 1.0/1.0/0.1, top 5). The semantic and "helped" arms stay behind an eval ablation, but
no recall baseline exists to ablate against -- this harness is that baseline. For every corpus
brief it runs the real ``memory.select_for_task`` and records the top-k ids and scores of each
arm and of the fused ranking, then rolls up:

* ``coverage`` -- briefs with at least one fused hit at or above ``pack.MEMORY_FLOOR``,
* ``score_distribution`` -- min / median / mean / max of the fused scores actually returned,
  plus how many sit below the floor,
* ``arm_agreement`` -- overlap@5 between each pair of arm rankings, mean over briefs,
* ``never_recalled`` -- recallable entries no brief ever put in its fused top-k (dead-weight
  candidates), and ``over_half`` -- entries recalled for more than half the briefs (noise
  candidates).

No network, no model, no wall clock: two runs over the same store and corpus give the same JSON.

Limits, stated in the output itself: the corpus carries no relevance labels, so this measures
retrieval *behaviour* (what comes back, how often, how the arms agree), never quality -- a hit
here is only "the lexical fusion returned this entry", not "this entry was right".

Usage::

    python -m eval.recall_measure --root . --corpus eval/corpus_real.json [--out FILE]
"""
from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

from agentkit import memory, pack
from agentkit.core import Ctx

LIMIT = 5
# Below this many verified tasks a helped signal is reported but never read as a ranking verdict.
SMALL_N = 10

LIMITS = [
    "No relevance labels exist for the corpus briefs: a hit below is 'the lexical fusion "
    "returned this entry', not 'this entry was relevant'. This measures behaviour, not quality.",
    "The corpus is real landed slices (26-30 briefs) and the store is the live memory; neither "
    "was built for retrieval evaluation, so coverage is a keyword-match rate, not recall@k.",
    "The store is small (17 entries): dead-weight and noise candidate lists are hints to "
    "inspect, not verdicts -- one recalled brief flips an entry across the 50% line.",
]


def load_corpus(path) -> list:
    """The corpus ``entries`` list, or a bare list, as ``[{id, brief}, ...]`` (deterministic order)."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = raw.get("entries", []) if isinstance(raw, dict) else raw
    out = []
    for i, e in enumerate(entries):
        out.append({"brief_id": str(e.get("id") or f"corpus-{i}"), "brief": str(e.get("brief") or "")})
    return out


def _arms(ctx: Ctx, query: str) -> dict:
    """The three arm rankings exactly as ``memory.select_for_task`` builds them.

    Returns ``{arm: [(mid, arm_score), ...]}`` with each arm's own RRF contribution as score.
    This mirrors the implementation on purpose: the fusion is the thing under measurement.
    """
    mems = [m for m in memory.load_all(ctx) if not m.get("superseded_by") and memory.recallable(m, ctx)]
    rows = memory._fts_search(ctx, mems, query)
    if rows is None:
        rows = memory._grep_search(mems, query)
    by_id = {m["id"]: m for m in mems}
    fts = [mid for mid, _ in rows if mid in by_id]
    paths = set(memory._QPATH.findall(str(query or "")))
    words = {w.lower() for w in memory._WORD.findall(str(query or ""))}
    unique = memory._unique_stems(mems)

    def hits(m):
        # the real matcher, not a path-only copy: a pathless brief naming a distinctive
        # file stem must count exactly as it does in ``memory.select_for_task``
        return memory.anchor_hits(m.get("anchors"), paths, words, unique)

    anchored = sorted([m["id"] for m in mems if hits(m)], key=lambda i: -hits(by_id[i]))
    cands = list(dict.fromkeys(fts + anchored))
    recent = sorted(cands, key=lambda i: str(by_id[i].get("updated") or ""), reverse=True)
    arms = {}
    for arm, ranking in (("fts", fts), ("anchor", anchored), ("recency", recent)):
        w = memory.RRF_WEIGHTS[arm]
        arms[arm] = [(mid, w / (memory.RRF_K + r + 1)) for r, mid in enumerate(ranking)]
    return arms


def _overlap(a: list, b: list, k: int = LIMIT) -> float:
    return float(len(set(a[:k]) & set(b[:k])))


def helped_counts(root) -> dict:
    """Roll up ``helped_candidates`` over the task store: how many verified tasks each entry helped.

    The signal is written by ``tasks.record_helped_candidates`` (done + verified acceptance). A
    store with no such record reports zeros; nothing is invented from the corpus. Counting is per
    TASK, not per occurrence, so one task lists an entry at most once.
    """
    root = Path(root)
    counts: dict = {}
    tasks_with = 0
    tasks = 0
    base = root / ".agentkit" / "tasks"
    for td in sorted(base.iterdir()) if base.is_dir() else []:
        p = td / "task.json"
        if not p.is_file():
            continue
        tasks += 1
        try:
            t = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = t.get("helped_candidates")
        if not isinstance(rows, list):
            continue
        tasks_with += 1
        seen = set()
        for row in rows:
            mid = str((row or {}).get("id") or "") if isinstance(row, dict) else str(row or "")
            if mid and mid not in seen:
                seen.add(mid)
                counts[mid] = counts.get(mid, 0) + 1
    return {"tasks": tasks, "tasks_with_candidates": tasks_with,
            "counts": {mid: counts[mid] for mid in sorted(counts)}}


def helped_cross_tab(root, store_ids: list, never_recalled: list) -> dict:
    """Dead-weight vs helped: entries a brief never recalled, split by whether a task kept one.

    A "helped" entry is one any verified task's pack carried; "never_helped" is store entries no
    pack carried. ``small_n`` states the obvious when the sample is tiny, so a reader does not
    read a verdict into a handful of tasks.
    """
    counts = helped_counts(root)["counts"]
    store_ids = list(store_ids)
    helped = [mid for mid in store_ids if counts.get(mid)]
    never_helped = [mid for mid in store_ids if not counts.get(mid)]
    dead = [mid for mid in never_recalled if mid in set(store_ids)]
    dead_helped = [mid for mid in dead if counts.get(mid)]
    n_tasks = helped_counts(root)["tasks_with_candidates"]
    return {
        "helped": helped,
        "never_helped": never_helped,
        "dead_weight": dead,
        "dead_weight_helped": dead_helped,
        "counts": counts,
        "tasks_with_candidates": n_tasks,
        "small_n": n_tasks < SMALL_N,
        "note": f"{n_tasks} verified task(s) recorded a helped signal"
                + (" -- too few to rank or demote an entry" if n_tasks < SMALL_N else ""),
    }


def measure(root, corpus_path, *, limit: int = LIMIT) -> dict:
    """Run the three-arm recall over every corpus brief and roll the behaviour up."""
    root = Path(root).resolve()
    ctx = Ctx(root=root, cwd=root)
    corpus = load_corpus(corpus_path)
    floor = float(pack.MEMORY_FLOOR)

    per_brief = []
    recalled: dict = {}
    all_scores: list = []
    agree_pairs = {"fts_anchor": [], "fts_recency": [], "anchor_recency": []}
    for item in corpus:
        brief = item["brief"]
        ranked = memory.select_for_task(ctx, brief, limit=limit)
        fused = [m["id"] for m in ranked]
        # fused scores come from the same arms: add every arm contribution per recalled id
        arms = _arms(ctx, brief)
        contrib: dict = {}
        for ranking in arms.values():
            for mid, sc in ranking:
                contrib[mid] = contrib.get(mid, 0.0) + sc
        fused_scores = {mid: round(contrib.get(mid, 0.0), 6) for mid in fused}
        all_scores.extend(fused_scores.values())
        for mid in fused:
            recalled[mid] = recalled.get(mid, 0) + 1
        arm_ids = {arm: [mid for mid, _ in ranking[:limit]] for arm, ranking in arms.items()}
        arm_scores = {arm: {mid: round(sc, 6) for mid, sc in ranking[:limit]}
                      for arm, ranking in arms.items()}
        for pair, (x, y) in (("fts_anchor", ("fts", "anchor")),
                             ("fts_recency", ("fts", "recency")),
                             ("anchor_recency", ("anchor", "recency"))):
            agree_pairs[pair].append(_overlap(arm_ids[x], arm_ids[y]))
        per_brief.append({
            "brief_id": item["brief_id"],
            "brief": brief,
            "fused": fused,
            "fused_scores": fused_scores,
            "arms": arm_ids,
            "arm_scores": arm_scores,
            "covered": any(sc >= floor for sc in fused_scores.values()),
        })

    briefs = len(per_brief)
    covered = sum(1 for r in per_brief if r["covered"])
    store_state = memory.store_state(ctx)
    limits = list(LIMITS)
    if store_state != "ok":
        limits.append(f"The memory store under {root} is {store_state!r}: every brief reports no "
                      "hit. Run from the checkout that holds .agentkit/memory, or pass --root there.")
    mems = [m for m in memory.load_all(ctx) if not m.get("superseded_by") and memory.recallable(m, ctx)]
    store_ids = sorted(m["id"] for m in mems)
    counts = {mid: recalled.get(mid, 0) for mid in store_ids}
    never = [mid for mid in store_ids if counts[mid] == 0]
    over_half = [mid for mid in store_ids if briefs and counts[mid] > briefs / 2]
    helped = helped_cross_tab(root, store_ids, never)

    dist = {"count": len(all_scores), "min": 0.0, "median": 0.0, "max": 0.0, "mean": 0.0,
            "below_floor": 0}
    if all_scores:
        dist.update({
            "min": round(min(all_scores), 6),
            "median": round(statistics.median(all_scores), 6),
            "max": round(max(all_scores), 6),
            "mean": round(statistics.fmean(all_scores), 6),
            "below_floor": sum(1 for sc in all_scores if sc < floor),
        })

    return {
        "briefs": briefs,
        "limit": limit,
        "arms": ["fts", "anchor", "recency"],
        "store_state": store_state,
        "store_entries": len(store_ids),
        "floor": floor,
        "coverage": {
            "briefs": briefs,
            "briefs_covered": covered,
            "rate": covered / briefs if briefs else 0.0,
            "floor": floor,
        },
        "score_distribution": dist,
        "arm_agreement": {pair: round(statistics.fmean(v), 6) if v else 0.0
                          for pair, v in agree_pairs.items()},
        "recall_counts": {mid: counts[mid] for mid in store_ids},
        "never_recalled": never,
        "over_half": over_half,
        "helped": helped,
        "per_brief": per_brief,
        "limits": limits,
    }


def result_json(result: dict) -> str:
    return json.dumps(result, indent=2, sort_keys=True)


def summary_line(result: dict) -> str:
    """A header line plus one tab-separated row per brief (deterministic order)."""
    rows = ["brief\tfused_top1\tfused_score\tcovered\tfts\tanchor\trecency"]
    for r in result.get("per_brief") or []:
        top = r["fused"][0] if r["fused"] else "-"
        score = r["fused_scores"].get(top, 0.0) if top != "-" else 0.0
        rows.append("\t".join([
            r["brief_id"], top, f"{score:.4f}", "yes" if r["covered"] else "no",
            ",".join(r["arms"]["fts"]) or "-",
            ",".join(r["arms"]["anchor"]) or "-",
            ",".join(r["arms"]["recency"]) or "-",
        ]))
    cov = result["coverage"]
    rows.append(f"coverage\t{cov['briefs_covered']}/{cov['briefs']}\t{cov['rate']:.2f}"
                f"\tfloor={cov['floor']}")
    dist = result["score_distribution"]
    rows.append(f"scores\tcount={dist['count']}\tmin={dist['min']:.4f}"
                f"\tmedian={dist['median']:.4f}\tmean={dist['mean']:.4f}"
                f"\tmax={dist['max']:.4f}\tbelow_floor={dist['below_floor']}")
    agree = result["arm_agreement"]
    rows.append("agreement@" + str(result["limit"]) + "\t"
                + "\t".join(f"{pair}={agree[pair]:.2f}"
                            for pair in ("fts_anchor", "fts_recency", "anchor_recency")))
    rows.append("dead_weight\t" + (",".join(result["never_recalled"]) or "-"))
    rows.append("noise_candidates\t" + (",".join(result["over_half"]) or "-"))
    helped = result.get("helped") or {}
    rows.append("helped\t" + (",".join(helped.get("helped") or []) or "-")
                + f"\ttasks={helped.get('tasks_with_candidates', 0)}"
                + ("\tsmall_n" if helped.get("small_n") else ""))
    rows.append("never_helped\t" + (",".join(helped.get("never_helped") or []) or "-"))
    rows.append("store\t" + f"{result['store_state']}\tentries={result['store_entries']}")
    for lim in result.get("limits") or []:
        rows.append("# " + lim)
    return "\n".join(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="offline recall-quality baseline over corpus briefs")
    ap.add_argument("--root", default=".")
    ap.add_argument("--corpus", default="eval/corpus_real.json")
    ap.add_argument("--out", default="")
    ap.add_argument("--json", action="store_true", help="print JSON instead of the summary table")
    a = ap.parse_args(argv)
    result = measure(a.root, a.corpus)
    if a.out:
        Path(a.out).write_text(result_json(result), encoding="utf-8")
    print(result_json(result) if a.json else summary_line(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
