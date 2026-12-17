# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline helped-boost ablation over the real corpus briefs.

0.3.37 made the ``helped_candidates`` signal usable (10 verified tasks, precision proxy 1.00),
so the next question is what ranking by it would actually do. Like the zone and semantic arms,
this is settled offline and by measurement: for every corpus brief it takes the current
three-arm RRF fusion as the baseline, re-ranks those *already recalled* entries with a
helped-count boost at weights 0 / 0.5 / 1.0, and reports per weight:

* ``top5_churn`` -- how many briefs changed their top-5 and how many baseline ids were replaced,
* ``must_loss`` -- briefs whose baseline top-1 fell out of the variant's top-5 (the must-anchor
  reading: the strongest hit must not be displaced),
* ``helped_promoted`` / ``helped_demoted`` -- helped entries whose rank moved up / down,
* ``noise`` -- movement among the noise candidates (``recall_measure``'s over-half-recall list).

The boost is a re-rank, not a new recall arm: an entry no arm produced cannot enter. It is
normalized by the largest helped count and scaled to the baseline's top score, so ``weight=1.0``
on the most-helped entry is worth one top score and ``weight=0`` reproduces the baseline exactly.

This module never changes ``agentkit/memory.py``. The ship decision is recorded in
``CHANGELOG.md``; the gate decision stays with the manager.

Usage::

    python -m eval.helped_ablation --root . --corpus eval/corpus_real.json [--json]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from agentkit import memory
from agentkit.core import Ctx

WEIGHTS = (0.0, 0.5, 1.0)
LIMIT = 5
# Below this many verified tasks with a helped record, no ship verdict is issued.
SMALL_N = 10

LIMITS = [
    "The corpus has no relevance labels: a surviving top-1 is 'the lexical fusion still ranks "
    "this first', not 'this entry was right'. Churn measures movement, not quality.",
    "Helped counts come from 10 verified tasks and one pack each; a single task flips whether an "
    "entry is helped at all, so promoted/demoted lists are hints to inspect, not verdicts.",
    "The boost is a re-rank of entries the arms already recalled; a helped entry no arm produced "
    "still cannot enter, so this arm adds ranking weight, never recall weight.",
]


def _counts(tasks: list) -> tuple:
    """``(counts, tasks_with)`` -- helped count per memory id, from task records."""
    from eval import helped_analysis

    counts: dict = {}
    tasks_with = 0
    for task in tasks:
        if isinstance(task, dict) and isinstance(task.get("helped_candidates"), list):
            tasks_with += 1
        for mid in helped_analysis._task_ids(task):
            counts[mid] = counts.get(mid, 0) + 1
    return {mid: counts[mid] for mid in sorted(counts)}, tasks_with


def _fused(arms: dict) -> list:
    """Sum every arm's contribution per id and sort: ``[(id, score)]``, ties by id."""
    score: dict = {}
    for ranking in (arms or {}).values():
        for mid, sc in ranking:
            score[mid] = score.get(mid, 0.0) + sc
    return sorted(((mid, round(sc, 6)) for mid, sc in score.items()),
                  key=lambda x: (-x[1], x[0]))


def boost(base: list, helped: dict, weight: float) -> list:
    """Re-rank ``[(id, score)]`` by a normalized helped-count boost; ``weight=0`` is identity.

    An entry's boost is ``weight * (count / max_count) * top_score``, so the most-helped entry at
    weight 1.0 gains one baseline top score and the counts' scale does not matter. Unhelped
    entries keep their score and therefore their relative order; membership never changes.
    """
    out = list(base)
    if not weight or not helped or not base:
        return out
    top = max((sc for _mid, sc in base), default=0.0) or 1.0
    mx = max(helped.values()) or 1
    boosted = []
    for mid, sc in base:
        h = helped.get(mid, 0)
        if h:
            sc = sc + weight * (h / mx) * top
        boosted.append((mid, round(sc, 6)))
    boosted.sort(key=lambda x: (-x[1], x[0]))
    return boosted


def must_lost(base_ids: list, variant_ids: list) -> bool:
    """True when the baseline's top-1 is absent from the variant's (top-k) list."""
    return bool(base_ids) and base_ids[0] not in variant_ids


def _positions(ids: list) -> dict:
    return {mid: i for i, mid in enumerate(ids)}


def _over_half(recalled: dict, briefs: int) -> list:
    return sorted(mid for mid, n in recalled.items() if briefs and n > briefs / 2)


def ablate(root, corpus_path, *, limit: int = LIMIT, helped: dict = None, corpus: list = None,
           tasks: list = None) -> dict:
    """Run the helped-boost ablation and roll the per-brief results up per weight.

    ``helped`` / ``corpus`` / ``tasks`` short-circuit the store reads (tests, synthetic sets).
    ``helped`` is ``{memory_id: count}``; when omitted the task store under ``root`` is read.
    """
    from eval import helped_analysis, recall_measure

    root = Path(root).resolve()
    ctx = Ctx(root=root, cwd=root)
    if corpus is None:
        corpus = recall_measure.load_corpus(corpus_path)
    if tasks is None:
        tasks = helped_analysis.load_tasks(root)
    tasks_with = 0
    if helped is None:
        helped, tasks_with = _counts(tasks)
    else:
        _c, tasks_with = _counts(tasks)
        helped = {str(mid): int(n) for mid, n in (helped or {}).items()}

    per_brief = []
    base_recalled: dict = {}
    var_recalled = {str(w): {} for w in WEIGHTS}
    base_pos, var_pos = [], {str(w): [] for w in WEIGHTS}
    must_loss = {str(w): [] for w in WEIGHTS}
    for item in corpus:
        brief = item["brief"]
        base_full = _fused(recall_measure._arms(ctx, brief))
        base_ids = [mid for mid, _ in base_full][:limit]
        for mid in base_ids:
            base_recalled[mid] = base_recalled.get(mid, 0) + 1
        base_pos.append(_positions([mid for mid, _ in base_full]))
        row = {"brief_id": item["brief_id"], "baseline": base_ids, "variants": {}}
        for w in WEIGHTS:
            ranked = boost(base_full, helped, w)
            all_ids = [mid for mid, _ in ranked]
            top = all_ids[:limit]
            for mid in top:
                var_recalled[str(w)][mid] = var_recalled[str(w)].get(mid, 0) + 1
            var_pos[str(w)].append(_positions(all_ids))
            if must_lost(base_ids, top):
                must_loss[str(w)].append(item["brief_id"])
            row["variants"][str(w)] = top
        per_brief.append(row)

    briefs = len(corpus)
    baseline_noise = _over_half(base_recalled, briefs)
    helped_ids = sorted(mid for mid, n in helped.items() if n)
    arms_out = {}
    for w in WEIGHTS:
        key = str(w)
        ids_replaced = sum(len(set(row["baseline"]) - set(row["variants"][key]))
                           for row in per_brief)
        changed = sum(1 for row in per_brief if row["baseline"] != row["variants"][key])
        entered = sorted({mid for row in per_brief
                          for mid in set(row["variants"][key]) - set(row["baseline"])})
        exited = sorted({mid for row in per_brief
                         for mid in set(row["baseline"]) - set(row["variants"][key])})
        promoted, demoted = [], []
        for mid in helped_ids:
            moved_up = moved_down = False
            for bp, vp in zip(base_pos, var_pos[key]):
                a, b = bp.get(mid), vp.get(mid)
                if a is None or b is None:
                    continue
                moved_up = moved_up or b < a
                moved_down = moved_down or b > a
            if moved_up:
                promoted.append(mid)
            if moved_down:
                demoted.append(mid)
        noise = _over_half(var_recalled[key], briefs)
        arms_out[key] = {
            "weight": w,
            "top5_churn": {"briefs": briefs, "briefs_changed": changed,
                           "ids_replaced": ids_replaced},
            "must_loss": list(must_loss[key]),
            "must_loss_count": len(must_loss[key]),
            "entered_topk": entered,
            "exited_topk": exited,
            "helped_promoted": promoted,
            "helped_demoted": demoted,
            "noise": {"variant": noise,
                      "entered": sorted(set(noise) - set(baseline_noise)),
                      "left": sorted(set(baseline_noise) - set(noise))},
            "noise_delta": len(noise) - len(baseline_noise),
            "help_entries": len(helped_ids),
        }

    return {
        "briefs": briefs,
        "limit": limit,
        "store_state": memory.store_state(ctx),
        "weights": list(WEIGHTS),
        "helped": {
            "counts": helped,
            "tasks_with_candidates": tasks_with,
            "small_n": tasks_with < SMALL_N,
            "note": f"{tasks_with} verified task(s) recorded a helped signal over "
                    f"{len(helped_ids)} entr{'y' if len(helped_ids) == 1 else 'ies'}"
                    + (f" -- below the {SMALL_N}-task floor" if tasks_with < SMALL_N else ""),
        },
        "baseline": {"top5_churn": {"briefs": briefs, "briefs_changed": 0, "ids_replaced": 0},
                     "must_loss": [], "must_loss_count": 0,
                     "noise": baseline_noise},
        "arms": arms_out,
        "per_brief": per_brief,
        "verdict": _verdict(arms_out, briefs, tasks_with, helped_ids),
        "limits": list(LIMITS),
    }


def _verdict(arms_out: dict, briefs: int, tasks_with: int, helped_ids: list) -> dict:
    """Ship only on a signal-consistent, loss-free re-rank; otherwise keep ranking unchanged."""
    if not helped_ids:
        return {"ship": False, "weights": [], "reason": "no_signal",
                "note": f"0 helped entries recorded across {tasks_with} verified task(s): "
                        f"nothing to boost, {len(arms_out)} weight(s) measured as baseline"}
    churn = {w: b["top5_churn"]["ids_replaced"] for w, b in arms_out.items()}
    loss = {w: b["must_loss_count"] for w, b in arms_out.items()}
    demoted = {w: len(b["helped_demoted"]) for w, b in arms_out.items()}
    if tasks_with < SMALL_N:
        return {"ship": False, "weights": [], "reason": "small_sample",
                "note": f"{tasks_with} verified task(s) < {SMALL_N}-task floor; churn "
                        f"{churn} id(s), must-loss {loss} brief(s) -- too few tasks to rank by"}
    lossy = [w for w, n in loss.items() if n]
    if lossy:
        return {"ship": False, "weights": [], "reason": "must_loss",
                "note": f"weight(s) {', '.join(lossy)} drop a baseline top-1 out of the top-"
                        f"{LIMIT} ({sum(loss.values())} brief(s) over {briefs}); churn {churn}"}
    shippable = [w for w in arms_out
                 if arms_out[w]["top5_churn"]["ids_replaced"] > 0
                 and arms_out[w]["helped_promoted"] and demoted[w] == 0]
    if not shippable:
        return {"ship": False, "weights": [], "reason": "no_effect",
                "note": f"no weight promoted a helped entry without demoting one; churn "
                        f"{churn} id(s), promoted "
                        f"{ {w: len(b['helped_promoted']) for w, b in arms_out.items()} }"}
    return {"ship": True, "weights": shippable, "reason": "clean_rerank",
            "note": f"weight(s) {', '.join(shippable)} promote helped entries with no must-loss "
                    f"and no helped demotion; churn {churn} id(s) over {briefs} brief(s)"}


def result_json(result: dict) -> str:
    return json.dumps(result, indent=2, sort_keys=True)


def summary_line(result: dict) -> str:
    """A header line plus one row per weight, then the helped signal and the verdict."""
    rows = ["weight\tchurn\tmust_loss\tpromoted\tdemoted\tnoise_delta"]
    for w in result["weights"]:
        b = result["arms"][str(w)]
        rows.append(f"{w}\t{b['top5_churn']['ids_replaced']}\t{b['must_loss_count']}\t"
                    f"{len(b['helped_promoted'])}\t{len(b['helped_demoted'])}\t"
                    f"{b['noise_delta']}")
    h = result["helped"]
    rows.append(f"helped\ttasks={h['tasks_with_candidates']}\tentries={len(h['counts'])}"
                + ("\tsmall_n" if h["small_n"] else ""))
    v = result["verdict"]
    rows.append(f"verdict\tship={'yes' if v['ship'] else 'no'}\t{v['reason']}\t{v['note']}")
    for lim in result.get("limits") or []:
        rows.append("# " + lim)
    return "\n".join(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="offline helped-boost ablation")
    ap.add_argument("--root", default=".")
    ap.add_argument("--corpus", default="eval/corpus_real.json")
    ap.add_argument("--out", default="")
    ap.add_argument("--json", action="store_true", help="print JSON instead of the summary table")
    a = ap.parse_args(argv)
    result = ablate(a.root, a.corpus)
    if a.out:
        Path(a.out).write_text(result_json(result), encoding="utf-8")
    print(result_json(result) if a.json else summary_line(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
