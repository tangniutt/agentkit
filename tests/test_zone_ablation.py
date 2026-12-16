# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline pack zone-cap ablation over a fixture corpus + repo.

The scheduler zone caps are fixed (project 300, skills 1200, docs 1200, decisions 600,
procedures 400, memory 800, resume 1500); the floating caps were deferred until corpus data
existed. This slice settles the question by measurement, never by a model call.

Contract pinned here:
  * ``variant_cfgs`` offers the fixed baseline, the memory / procedures overrides and a
    total-budget floating allocation with per-zone floors;
  * ``run`` builds a real pack per (entry, variant) through ``agentkit.pack.build`` and reports
    mean pack tokens, must-item loss, dropped-with-reason counts and the memory-zone noise
    estimate;
  * the floating allocation differs from the fixed caps in token totals on this fixture;
  * the baseline reports zero must-item loss against itself, and the impossible-total variant
    reports loss;
  * output is deterministic and structured (JSON-able), plus a one-line summary table.

On pristine 0.3.19 there is no ``eval.zone_ablation`` module at all, so this module fails to
import -- the tests fail there by construction.
"""
import json
import sys
from pathlib import Path

import pytest

from agentkit import memory
from agentkit.core import Ctx

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import seed  # noqa: E402

from eval import zone_ablation as ZA  # noqa: E402

GOAL = "ablate the pack zone caps: measure memory and procedures budget variants"

# Long, goal-relevant memory bodies: memory has to be the zone whose cap actually binds, so the
# store must hold more than 1200 tokens of recallable material.
MEM_BODY = (GOAL + ". The zone-cap ablation measures memory and procedures budget variants; "
            "pack tokens are the metric and the corpus brief is the input. ") * 10


@pytest.fixture
def fixture_repo(tmp_path):
    """A minimal real repo tree plus a corpus of two briefs."""
    root = seed(tmp_path / "p")
    (root / "eval").mkdir()
    (root / "eval" / "agate.py").write_text("def harvest():\n    pass\n", encoding="utf-8")
    ctx = Ctx(root=root, cwd=root)
    for i in range(12):
        memory.add(ctx, f"Zone caps {i}", MEM_BODY, "lessons", mid=f"zone-caps-{i}",
                   anchors=["eval/agate.py"], pinned=True)
    # A procedure with the ablation vocabulary so the procedures zone has filler too.
    memory.add(ctx, "Ablation procedure", MEM_BODY, "lessons", mid="ablation-proc",
               anchors=["eval/agate.py"], kind="procedure", applies_to=["bugfix"])
    corpus = {"schema_version": "2.0", "entries": [
        {"id": "fx_1", "brief": GOAL, "check": ["true"]},
        {"id": "fx_2", "brief": GOAL + " (second brief)", "check": ["true"]},
    ]}
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")
    return root, path


def test_variant_cfgs_shape():
    cfgs = ZA.variant_cfgs(total=2400)
    assert "current" in cfgs
    assert cfgs["current"] == {}, "the fixed-cap baseline must be the untouched config"
    # the two memory caps and two procedures caps the brief names
    assert any("memory_tokens" in (c.get("pack") or {}) for c in cfgs.values())
    # the floating allocation writes per-zone caps, all above their configured floor
    floating = cfgs["floating"]
    zones = floating["pack"]
    floors = zones.pop("__floors__")
    assert all(zones[f"{z}_tokens"] >= floors[z] for z in floors)
    assert sum(zones[f"{z}_tokens"] for z in floors) <= 2400 + len(floors)


def test_variants_differ_in_token_totals(fixture_repo):
    root, corpus = fixture_repo
    result = ZA.run(root=root, corpus_path=corpus)
    totals = {name: v["pack_tokens_mean"] for name, v in result["variants"].items()}
    assert len(set(totals.values())) > 1, totals


def test_baseline_is_zero_loss_and_only_itself(fixture_repo):
    root, corpus = fixture_repo
    result = ZA.run(root=root, corpus_path=corpus)
    current = result["variants"]["current"]
    assert current["must_loss"] == 0
    assert current["entries"] and current["pack_tokens_mean"] > 0


def test_starved_variant_loses_must_items(fixture_repo):
    root, corpus = fixture_repo
    result = ZA.run(root=root, corpus_path=corpus, extra={"starved": {"__total__": 60}})
    assert result["variants"]["starved"]["must_loss"] > 0


def test_dropped_reasons_and_noise_are_reported(fixture_repo):
    root, corpus = fixture_repo
    result = ZA.run(root=root, corpus_path=corpus)
    for name, v in result["variants"].items():
        assert isinstance(v["dropped_reasons"], dict)
        assert isinstance(v["memory_noise"], int)
        assert v["memory_noise"] >= 0
    # the memory override below the seeded store size must actually drop memory items
    assert result["variants"]["memory_400"]["dropped_reasons"]


def test_deterministic_and_json_able(fixture_repo):
    root, corpus = fixture_repo
    a = ZA.run(root=root, corpus_path=corpus)
    b = ZA.run(root=root, corpus_path=corpus)
    assert ZA.result_json(a) == ZA.result_json(b)
    json.loads(ZA.result_json(a))
    assert "variant" in ZA.summary_line(a)
