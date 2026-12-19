# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""CLI wrapper around :mod:`agentkit.curator_guard`.

The simulation itself lives in the installed package so ``memory curate --apply`` can call the
same guard on the real path. This module keeps the documented ``python -m eval.curator_guard``
entry point and its ``check()`` helper for the eval corpus.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from agentkit import curator_guard as _core

OVER_HALF = _core.OVER_HALF
LIMITS = _core.LIMITS

_tokens = _core._tokens
_entry_text = _core._entry_text
_default_fts = _core._default_fts
_surfaced = _core._surfaced
_actions = _core._actions
_edited = _core._edited
guard = _core.guard
load_proposal = _core.load_proposal
guard_file = _core.guard_file
summary_line = _core.summary_line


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
