# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Simulate a curator proposal's effect on recall before anyone applies it.

The curator proposes memory edits daily (``.agentkit/curator/proposals/*.json``, ``actions``
with ``op`` add/update/delete) and only a manager may apply them. Noise analysis showed that a
broad entry hurts every later pack, so this module reads a proposal and, per affected entry,
reports the recall rate before and after the proposed edit over the corpus briefs. Where the
effect is computable from the words alone it re-runs the same match predicates
(``eval.noise_candidates`` / ``eval.recall_measure`` shapes) on an in-memory copy; rank order,
RRF fusion and the top-k cut are *not* re-run, so every "after" rate is an upper bound.

Two findings turn the verdict from ``safe`` to ``review``:

* ``new_noise_candidate`` -- the edit (an add, or an update that broadens an entry) makes an
  entry surface for more than half the briefs while it did not before;
* ``orphaned_never_recalled`` -- the edit updates an entry that no brief recalls today and the
  edited copy still surfaces nothing, so the update leaves it dead weight.

Nothing here writes the memory store, applies a proposal, or changes curator behaviour: the
result is advice for the manager, the same proposal-only channel the curator itself uses.

Usage::

    python -m eval.curator_guard --root . --proposal .agentkit/curator/proposals/<file>.json \
        --corpus eval/corpus_real.json [--json]
"""
from __future__ import annotations

import argparse
import copy
import json
import re
from pathlib import Path

# Same line as ``recall_measure`` / ``noise_candidates``: recalled by more than half the briefs.
OVER_HALF = 0.5

LIMITS = [
    "The guard is a simulation: the fts/anchor *match* predicates are re-run on an in-memory "
    "copy of each affected entry, but rank order, the RRF fusion and the top-k cut are not, so "
    "every simulated_rate_after is an upper bound on what the edit can achieve.",
    "Only the entries a proposal touches are re-simulated: deleting or narrowing one entry can "
    "let another climb into the fused top-k, and that is not modelled.",
    "A 'new noise candidate' is a recall-behaviour signal over unlabelled corpus briefs, not a "
    "quality verdict; at a couple of dozen briefs one brief flips the 50% line.",
]

_TOKEN = re.compile(r"[A-Za-z0-9_]+")


def _tokens(text) -> set:
    return {w.lower() for w in _TOKEN.findall(str(text or ""))}


def _entry_text(entry: dict) -> str:
    return str(entry.get("title") or "") + " " + str(entry.get("body") or "")


def _default_fts(entry: dict, brief: str) -> bool:
    """Mirror memory's ``"word"*`` prefix semantics without touching the FTS index."""
    hay = _tokens(_entry_text(entry))
    return any(h.startswith(q) for q in _tokens(brief) for h in hay)


def _surfaced(entry: dict, per_brief: list, fts_fn, anchor_fn) -> set:
    """Brief ids the entry would surface for through the fts / anchor arms (recency cannot)."""
    out = set()
    for row in per_brief:
        brief = str(row.get("brief") or "")
        if (fts_fn is not None and fts_fn(entry, brief)) \
                or (anchor_fn is not None and anchor_fn(entry, brief) > 0):
            out.add(row.get("brief_id"))
    return out


def _actions(doc) -> tuple:
    """``(actions, skipped)`` from a proposal doc or a bare action list; unusable ones go to skipped."""
    raw = doc.get("actions") if isinstance(doc, dict) else doc
    actions, skipped = [], []
    for a in raw if isinstance(raw, list) else []:
        if not isinstance(a, dict):
            skipped.append({"action": a, "why": "action is not an object"})
            continue
        op = str(a.get("op") or "").strip().lower()
        if op == "noop":
            skipped.append({"action": op, "id": a.get("id"), "why": "noop"})
            continue
        if op not in ("add", "update", "delete"):
            skipped.append({"action": a, "why": f"unknown op '{op}'"})
            continue
        mid = a.get("id")
        if not isinstance(mid, str) or not mid.strip():
            skipped.append({"action": a, "why": "action has no id"})
            continue
        actions.append(dict(a, op=op, id=mid.strip()))
    return actions, skipped


def _edited(before: dict | None, action: dict) -> dict | None:
    """The entry as it would read after the action (``None`` for a delete)."""
    if action["op"] == "delete":
        return None
    if action["op"] == "add":
        row = {"id": action["id"], "title": action.get("title") or "",
               "body": action.get("body") or "",
               "anchors": copy.deepcopy(action.get("anchors") or [])}
        return row
    out = copy.deepcopy(before or {"id": action["id"]})
    for field in ("title", "body"):
        if action.get(field) is not None:
            out[field] = action[field]
    if action.get("anchors") is not None and isinstance(action.get("anchors"), list):
        out["anchors"] = copy.deepcopy(action["anchors"])
    return out


def guard(proposal, entries: list, corpus: list, per_brief: list, helped: dict | None = None,
          *, tasks_with: int = 0, fts_fn=None, anchor_fn=None) -> dict:
    """Simulate every add/update/delete on the corpus briefs and return a safe/review verdict."""
    per_brief = list(per_brief or [])
    briefs = len(per_brief)
    entries = list(entries or [])
    by_id = {str(e.get("id")): e for e in entries}
    actions, skipped = _actions(proposal)
    fts_fn = _default_fts if fts_fn is None else fts_fn

    rows: dict = {}
    findings: list = []
    for action in actions:
        mid = action["id"]
        before = by_id.get(mid)
        after = _edited(before, action)
        before_surfaced = _surfaced(before, per_brief, fts_fn, anchor_fn) if before else set()
        after_surfaced = _surfaced(after, per_brief, fts_fn, anchor_fn) if after else set()
        recalled_before = sum(1 for row in per_brief if mid in (row.get("fused") or []))
        rate_before = recalled_before / briefs if briefs else 0.0
        sim_before = len(before_surfaced) / briefs if briefs else 0.0
        sim_after = len(after_surfaced) / briefs if briefs else 0.0
        row = {
            "id": mid,
            "action": action["op"],
            "recalled_before": recalled_before,
            "recall_rate_before": round(rate_before, 4),
            "simulated_rate_before": round(sim_before, 4),
            "simulated_rate_after": round(sim_after, 4),
            "delta": round(sim_after - sim_before, 4),
            "briefs": briefs,
        }
        rows[mid] = row
        if sim_after > OVER_HALF >= sim_before:
            findings.append({"kind": "new_noise_candidate", "id": mid,
                             "simulated_rate_before": row["simulated_rate_before"],
                             "simulated_rate_after": row["simulated_rate_after"],
                             "why": f"the edit surfaces it for {round(sim_after * briefs)} of "
                                    f"{briefs} briefs, over the {int(OVER_HALF * 100)}% line"})
        if action["op"] == "update" and recalled_before == 0 and not after_surfaced:
            findings.append({"kind": "orphaned_never_recalled", "id": mid,
                             "simulated_rate_before": row["simulated_rate_before"],
                             "simulated_rate_after": 0.0,
                             "why": "no brief recalls it today and the updated copy still "
                                    "surfaces nothing: the update leaves it dead weight"})

    return {
        "verdict": "review" if findings else "safe",
        "findings": findings,
        "entries": rows,
        "actions": len(actions),
        "skipped": skipped,
        "briefs": briefs,
        "limits": list(LIMITS),
    }


def load_proposal(path) -> tuple:
    """``(doc, path_str)`` for a proposal file; a bare action list is accepted too."""
    p = Path(path)
    doc = json.loads(p.read_text(encoding="utf-8"))
    return doc, str(p)


def guard_file(path, entries: list, corpus: list, per_brief: list, helped: dict | None = None,
               *, tasks_with: int = 0, fts_fn=None, anchor_fn=None) -> dict:
    """``guard`` over a proposal file on disk (read-only: the file is never modified)."""
    doc, path_str = load_proposal(path)
    out = guard(doc, entries, corpus, per_brief, helped, tasks_with=tasks_with,
                fts_fn=fts_fn, anchor_fn=anchor_fn)
    out["proposal"] = path_str
    return out


def check(root, proposal_path, corpus_path) -> dict:
    """Run the real ``recall_measure`` once and guard a proposal against it -- no store writes."""
    from eval import noise_candidates, recall_measure

    root = Path(root).resolve()
    measured = recall_measure.measure(root, corpus_path)
    fts_fn, anchor_fn = noise_candidates._arm_fns(root)
    return guard_file(proposal_path, noise_candidates._store_entries(root),
                      recall_measure.load_corpus(corpus_path),
                      measured.get("per_brief") or [], None,
                      fts_fn=fts_fn, anchor_fn=anchor_fn)


def summary_line(result: dict) -> str:
    rows = [f"verdict\t{result['verdict']}", "id\taction\tbefore\tsim_before\tsim_after\tdelta"]
    for mid in sorted(result.get("entries") or {}):
        e = result["entries"][mid]
        rows.append("\t".join([mid, e["action"], f"{e['recall_rate_before']:.2f}",
                               f"{e['simulated_rate_before']:.2f}",
                               f"{e['simulated_rate_after']:.2f}", f"{e['delta']:+.2f}"]))
    for f in result.get("findings") or []:
        rows.append(f"flag\t{f['kind']}\t{f['id']}\t{f['why']}")
    for lim in result.get("limits") or []:
        rows.append("# " + lim)
    return "\n".join(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="simulate a curator proposal's recall effect")
    ap.add_argument("--root", default=".")
    ap.add_argument("--proposal", required=True)
    ap.add_argument("--corpus", default="eval/corpus_real.json")
    ap.add_argument("--json", action="store_true", help="print JSON instead of the summary table")
    a = ap.parse_args(argv)
    result = check(a.root, a.proposal, a.corpus)
    print(json.dumps(result, indent=2, sort_keys=True) if a.json else summary_line(result))
    return 0 if result["verdict"] == "safe" else 1


if __name__ == "__main__":
    raise SystemExit(main())
