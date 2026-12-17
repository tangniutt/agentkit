# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline analysis of the 0.3.26 ``helped_candidates`` signal.

``tasks.record_helped_candidates`` writes, on every done+verified task, the memory ids its pack
actually carried. This module measures whether that signal is usable yet -- it never changes
ranking, and it does not feed anything back into retrieval. Three questions, in order:

* per entry -- how many verified tasks kept it (``helped``) next to how many corpus briefs
  recalled it (``recalled``); entries with zero in a column are the "never helped" / "never
  recalled" dead-weight candidates;
* precision proxy -- of the helped entries, the share a corpus brief ever recalled. With no
  relevance labels this is the only honest quality read: an entry recorded as helped but never
  retrievable is noise at best, and an entry retrieved but never helped is dead weight;
* sample-size verdict -- below :data:`SMALL_N` verified tasks with a record the signal is
  reported but the verdict is "not usable", with the counts in the note. Past that, the verdict
  is "usable" only when the precision proxy is at least :data:`MIN_PRECISION`.

This is analysis only: the "helped" rank arm stays behind the eval gate whatever the outcome.
The gate decision is the manager's.

Usage::

    python -m eval.helped_analysis --root . --corpus eval/corpus_real.json [--json]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

# Below this many verified tasks with a helped record, no ranking verdict is issued.
SMALL_N = 10
# The helped signal counts as ranking-worthy only at or above this recalled-share.
MIN_PRECISION = 0.5

LIMITS = [
    "The corpus has no relevance labels: 'recalled' means the lexical fusion returned the entry "
    "in some brief's top-k, not that the entry was right, so the precision proxy is a ceiling.",
    "Helped counts are per task, not per occurrence: an entry listed twice in one pack still "
    "counts once for that task.",
    "A task whose acceptance did not verify records no helped_candidates at all, so the tasks "
    "count in this report is verified tasks, not dispatched tasks.",
]


def _task_ids(task: dict) -> list:
    """The unique memory ids a task's ``helped_candidates`` lists (per task, not per row)."""
    rows = task.get("helped_candidates") if isinstance(task, dict) else None
    if not isinstance(rows, list):
        return []
    out: list = []
    for row in rows:
        mid = str((row or {}).get("id") or "") if isinstance(row, dict) else str(row or "")
        if mid and mid not in out:
            out.append(mid)
    return out


def analyze(tasks: list, recall: dict, store_ids: list) -> dict:
    """Cross-tabulate helped counts against recall counts and issue the sample-size verdict.

    ``tasks`` is the task records (any order), ``recall`` maps memory id -> number of corpus
    briefs that recalled it, ``store_ids`` is the recallable memory store. Deterministic: the
    output depends only on the inputs, sorted by id.
    """
    tasks = list(tasks or [])
    recall = dict(recall or {})
    store_ids = sorted({str(m) for m in (store_ids or [])})

    helped: dict = {}
    tasks_with = 0
    for task in tasks:
        ids = _task_ids(task)
        if isinstance(task, dict) and isinstance(task.get("helped_candidates"), list):
            tasks_with += 1
        for mid in ids:
            helped[mid] = helped.get(mid, 0) + 1

    all_ids = sorted(set(store_ids) | set(helped))
    entries = {}
    for mid in all_ids:
        h = helped.get(mid, 0)
        r = int(recall.get(mid, 0))
        entries[mid] = {"helped": h, "recalled": r,
                        "never_helped": h == 0, "never_recalled": r == 0}

    helped_ids = sorted(helped)
    recalled_helped = [mid for mid in helped_ids if int(recall.get(mid, 0)) > 0]
    precision = round(len(recalled_helped) / len(helped_ids), 6) if helped_ids else None
    enough = tasks_with >= SMALL_N

    if precision is None:
        verdict = {"usable": False, "rank_by_helped": False, "reason": "no_signal",
                   "note": f"0 of {tasks_with} verified task(s) recorded a helped signal"}
    elif not enough:
        verdict = {"usable": False, "rank_by_helped": False, "reason": "small_sample",
                   "note": f"{tasks_with} verified task(s) recorded a helped signal, below the "
                           f"{SMALL_N}-task floor -- too few to rank by, even though "
                           f"{len(recalled_helped)}/{len(helped_ids)} helped entries are recalled"}
    elif precision < MIN_PRECISION:
        verdict = {"usable": False, "rank_by_helped": False, "reason": "low_precision",
                   "note": f"{len(recalled_helped)}/{len(helped_ids)} helped entries are ever "
                           f"recalled (precision proxy {precision:.2f} < {MIN_PRECISION:.2f}) "
                           f"across {tasks_with} tasks -- the signal mostly marks pack noise"}
    else:
        verdict = {"usable": True, "rank_by_helped": True, "reason": "clear_signal",
                   "note": f"{len(recalled_helped)}/{len(helped_ids)} helped entries are ever "
                           f"recalled (precision proxy {precision:.2f} >= {MIN_PRECISION:.2f}) "
                           f"across {tasks_with} tasks -- strong enough to rank by"}

    return {
        "entries": entries,
        "helped_ids": helped_ids,
        "orphan_helped": [mid for mid in helped_ids if mid not in set(store_ids)],
        "never_helped": [mid for mid in store_ids if not helped.get(mid)],
        "precision_proxy": precision,
        "sample": {"tasks": len(tasks), "tasks_with_candidates": tasks_with,
                   "enough": enough, "small_n": SMALL_N,
                   "min_precision": MIN_PRECISION},
        "verdict": verdict,
        "limits": list(LIMITS),
    }


def load_tasks(root) -> list:
    """Every ``.agentkit/tasks/*/task.json`` record, in sorted id order (unreadable ones skipped)."""
    base = Path(root) / ".agentkit" / "tasks"
    out = []
    for td in sorted(base.iterdir()) if base.is_dir() else []:
        p = td / "task.json"
        if not p.is_file():
            continue
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return out


def recall_counts(root, corpus_path) -> tuple:
    """``(recall_counts, store_ids)`` from a real ``recall_measure.measure`` run."""
    from eval import recall_measure

    result = recall_measure.measure(root, corpus_path)
    ids = sorted((result.get("recall_counts") or {}).keys())
    return dict(result.get("recall_counts") or {}), ids


def result_json(result: dict) -> str:
    return json.dumps(result, indent=2, sort_keys=True)


def summary_line(result: dict) -> str:
    rows = ["id\thelped\trecalled"]
    for mid, e in result["entries"].items():
        rows.append(f"{mid}\t{e['helped']}\t{e['recalled']}")
    v = result["verdict"]
    rows.append(f"verdict\tusable={'yes' if v['usable'] else 'no'}\t{v['reason']}\t{v['note']}")
    rows.append(f"precision_proxy\t{result['precision_proxy']}")
    rows.append(f"small_n\t{result['sample']['tasks_with_candidates']}"
                f"/{result['sample']['small_n']}")
    for lim in result.get("limits") or []:
        rows.append("# " + lim)
    return "\n".join(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="offline analysis of the helped-recall signal")
    ap.add_argument("--root", default=".")
    ap.add_argument("--corpus", default="eval/corpus_real.json")
    ap.add_argument("--out", default="")
    ap.add_argument("--json", action="store_true", help="print JSON instead of the summary table")
    a = ap.parse_args(argv)
    recall, store_ids = recall_counts(a.root, a.corpus)
    result = analyze(load_tasks(a.root), recall, store_ids)
    if a.out:
        Path(a.out).write_text(result_json(result), encoding="utf-8")
    print(result_json(result) if a.json else summary_line(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
