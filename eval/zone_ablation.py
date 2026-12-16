# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline zone-cap ablation: measure the fixed pack caps against alternatives.

The scheduler keeps the zone caps fixed (project 300, skills 1200, docs 1200, decisions 600,
procedures 400, memory 800, resume 1500). A total-budget, floating allocation was deferred until
the corpus held real entries. It does now, so this harness answers with the real pack builder --
``agentkit.pack.build`` against a checkout -- instead of an estimate.

For every corpus brief and every variant it reports:

* mean pack tokens (the pack's own ``manifest["tokens"]["total"]``),
* must-item loss (a must item the baseline honoured but the variant does not render, or renders
  over its zone budget -- see below),
* dropped-with-reason counts (``budget``, ``zone-cap``, ``below-floor``, ``duplicate-of``, ...),
* memory-zone noise (kept memory items whose recall score is below ``pack.MEMORY_FLOOR``; with
  the floor enforced this is 0 by construction, so a ``memory_floor = 0`` variant is the probe).

No network, no model, no wall clock: two runs over the same repo and corpus give the same JSON.

Ambiguity policy (owner: simplest option): "must-item loss" is measured *relative to the current
fixed caps*, the baseline variant. An item counts as lost when the baseline rendered it as must
and this variant does not render it (same ``(zone, id)``), or when this variant renders it as must
but over its zone budget while the baseline fitted it. The second half is what a starved cap
actually does -- the arbiter never refuses a must item, it flags it over budget -- so omitting it
would report 0 loss for a budget that cannot hold the binding content.

Usage::

    python -m eval.zone_ablation --root . --corpus eval/corpus_real.json [--out FILE]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from agentkit import memory, pack
from agentkit.core import Ctx

# The brief zones a total budget is shared across (resume is a volatile zone of its own).
FLOATING_ZONES = ("project", "skills", "docs", "decisions", "procedures", "memory")
# Per-zone floors for a floating allocation: the amount no zone may fall below when the total
# can afford it. A total smaller than their sum simply cannot honour them; the allocation then
# scales down proportionally (and the ablation reports the resulting must-item loss).
FLOORS = {"project": 200, "skills": 60, "docs": 60, "decisions": 150, "procedures": 60, "memory": 200}


def _floating(total: int) -> dict:
    """A floating cfg: ``total`` tokens shared across the brief zones above their floors.

    The pack derives its global budget from the sum of its zone caps, so a total budget can only
    be expressed by writing the per-zone caps it implies. The remainder of the integer division
    goes to memory (the largest fixed cap of the six), so the allocation sums to ``total``.
    """
    floors = dict(FLOORS)
    floor_sum = sum(floors.values())
    alloc: dict = {}
    if total >= floor_sum:
        free = total - floor_sum
        weight_sum = sum(pack.DEFAULT_BUDGET[z] for z in FLOATING_ZONES)
        for z in FLOATING_ZONES:
            alloc[z] = floors[z] + free * pack.DEFAULT_BUDGET[z] // weight_sum
        alloc["memory"] += total - sum(alloc.values())
    else:
        for z in FLOATING_ZONES:
            alloc[z] = max(0, total * floors[z] // floor_sum)
    return {"pack": {f"{z}_tokens": alloc[z] for z in FLOATING_ZONES} | {"__floors__": floors}}


def variant_cfgs(total: int = 2400, snapshot: str = "") -> dict:
    """The cap variants under test, as ``pack`` configs (a fresh dict on every call).

    ``snapshot`` is a ``agentkit memory export`` file: without a local store in the checkout the
    memory zone would be the same empty notice in every variant, and the memory caps could not be
    measured at all. It is passed to every variant so the comparison is like for like.
    """
    def _p(spec: dict) -> dict:
        cfg = {"pack": dict(spec.get("pack") or {})}
        if snapshot:
            cfg["pack"]["memory_snapshot"] = snapshot
        return cfg if cfg["pack"] else {}

    return {
        # the shipped fixed caps: pack.build's own defaults
        "current": _p({}),
        "memory_400": _p({"pack": {"memory_tokens": 400}}),
        "memory_1200": _p({"pack": {"memory_tokens": 1200}}),
        "procedures_200": _p({"pack": {"procedures_tokens": 200}}),
        "procedures_800": _p({"pack": {"procedures_tokens": 800}}),
        # noise probe: without the relevance floor, what does the memory zone admit?
        "memory_unfloored": _p({"pack": {"memory_floor": 0}}),
        "floating": _p(_floating(total)),
    }


def _task(entry: dict) -> dict:
    return {"id": str(entry.get("id") or "entry"), "goal": str(entry.get("brief") or ""),
            "checks": [str(c) for c in (entry.get("check") or ["true"])] or ["true"],
            "allow": [], "base": "HEAD", "backend": "codex", "type": "bugfix"}


def _reason(row: dict) -> str:
    """Collapse a per-id reason (``duplicate-of:x``) to its class for counting."""
    return str(row.get("reason") or "?").split(":", 1)[0]


def _must_rows(manifest: dict) -> list:
    """Must rows that carry a hard constraint -- index scaffolding excluded.

    ``pack`` marks the L0 memory index lines ``must=True`` so the arbiter never refuses them, but
    they are not the binding content a cap ablation is about (``pack._must_rollup`` draws the
    same line). A variant that lists fewer index lines has not lost a must item."""
    return [r for r in (manifest.get("kept") or [])
            if r.get("must") and not str(r.get("id", "")).startswith("index:")]


def _noise_tokens(manifest: dict, rel: dict) -> int:
    """Kept memory items whose recall score sits below the default relevance floor."""
    out = 0
    for row in manifest.get("kept") or []:
        if row.get("zone") != "memory" or str(row.get("id", "")).startswith("index:"):
            continue
        score = rel.get(row.get("id"))
        if score is not None and score < pack.MEMORY_FLOOR:
            out += int(row.get("tokens") or 0)
    return out


def _build(root: Path, cfg: dict, t: dict) -> dict:
    d = root / ".agentkit" / "tasks" / t["id"]
    d.mkdir(parents=True, exist_ok=True)
    return pack.build(root, cfg, dict(t), "codex", root, d).manifest


def run(root, corpus_path, *, total: int = 2400, snapshot: str = "",
        extra: Optional[dict] = None) -> dict:
    """Build every (corpus entry, variant) pack and roll the measurements up per variant."""
    root = Path(root).resolve()
    corpus_path = Path(corpus_path)
    corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
    entries = [e for e in (corpus.get("entries") or []) if e.get("brief")]
    variants = variant_cfgs(total, snapshot)
    for name, spec in (extra or {}).items():
        cfg = _floating(int(spec["__total__"])) if "__total__" in spec else spec
        if snapshot:
            cfg = {"pack": dict(cfg.get("pack") or {})}
            cfg["pack"]["memory_snapshot"] = snapshot
        variants[name] = cfg

    out: dict = {"repo": str(root), "corpus": str(corpus_path), "entries": len(entries),
                 "variants": {}}
    acc = {name: {"tokens": 0, "must_loss": 0, "must_items": 0, "noise": 0, "drops": {},
                  "dropped_tokens": 0, "entries": 0} for name in variants}
    for entry in entries:
        t = _task(entry)
        goal = t["goal"]
        ctx = Ctx(root=root, cwd=root)
        try:
            mems = [m for m in memory.load_all(ctx)
                    if not m.get("superseded_by") and memory.recallable(m, ctx)]
            rel = pack._memory_relevance(ctx, mems, goal, pack.touched_paths(t)) if mems else {}
        except Exception:  # noqa: BLE001 -- a relevance read must never break the measurement
            rel = {}
        ref = _build(root, variants["current"], t)
        ref_rows = _must_rows(ref)
        ref_must = {(r["zone"], r["id"]) for r in ref_rows}
        ref_over = {(r["zone"], r["id"]) for r in ref_rows if r.get("over_budget")}
        for name, cfg in variants.items():
            man = _build(root, cfg, t)
            rows = _must_rows(man)
            must = {(r["zone"], r["id"]) for r in rows}
            over = {(r["zone"], r["id"]) for r in rows if r.get("over_budget")}
            a = acc[name]
            a["entries"] += 1
            a["tokens"] += int((man.get("tokens") or {}).get("total") or 0)
            a["must_items"] += len(must)
            a["must_loss"] += len(ref_must - must) + len(over - ref_over)
            a["noise"] += _noise_tokens(man, rel)
            for row in man.get("dropped") or []:
                why = _reason(row)
                a["drops"][why] = a["drops"].get(why, 0) + 1
                a["dropped_tokens"] += int(row.get("tokens") or 0)
    for name, a in acc.items():
        n = a["entries"] or 1
        out["variants"][name] = {
            "entries": a["entries"],
            "pack_tokens_mean": round(a["tokens"] / n, 1),
            "pack_tokens_total": a["tokens"],
            "must_items": a["must_items"],
            "must_loss": a["must_loss"],
            "memory_noise": a["noise"],
            "dropped_tokens": a["dropped_tokens"],
            "dropped_reasons": a["drops"],
        }
    return out


def result_json(result: dict) -> str:
    return json.dumps(result, indent=2, sort_keys=True)


def summary_line(result: dict) -> str:
    """A header line plus one tab-separated row per variant (deterministic order)."""
    rows = ["variant\tentries\tpack_tokens_mean\tmust_loss\tmemory_noise\tdropped_tokens\tdropped_reasons"]
    for name in sorted(result.get("variants") or {}):
        v = result["variants"][name]
        reasons = ",".join(f"{k}:{n}" for k, n in sorted(v["dropped_reasons"].items())) or "-"
        rows.append(f"{name}\t{v['entries']}\t{v['pack_tokens_mean']}\t{v['must_loss']}\t"
                    f"{v['memory_noise']}\t{v['dropped_tokens']}\t{reasons}")
    return "\n".join(rows)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="offline pack zone-cap ablation")
    ap.add_argument("--root", default=".", help="checkout to pack against (default: .)")
    ap.add_argument("--corpus", default="eval/corpus_real.json", help="corpus JSON file")
    ap.add_argument("--total", type=int, default=2400, help="floating total budget (tokens)")
    ap.add_argument("--snapshot", default="", help="memory export JSON (needed when the checkout "
                                                   "has no local store, e.g. a bare worktree)")
    ap.add_argument("--out", default="", help="write the result JSON here")
    args = ap.parse_args(argv)
    result = run(Path(args.root), Path(args.corpus), total=args.total, snapshot=args.snapshot)
    text = result_json(result)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    sys.stdout.write(text + "\n\n" + summary_line(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
