# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Fixture-based tests for the offline helped-boost ablation.

The 0.3.37 helped signal reads as usable (10 verified tasks, precision proxy 1.00), so the next
question is whether ranking by it would change what a brief recalls -- and whether that change is
worth shipping. ``eval.helped_ablation`` answers with measurement, never by changing
``agentkit/memory.py``.

Contract pinned here:
  * weights 0 / 0.5 / 1.0 where 0 reproduces the three-arm baseline exactly;
  * the boost is normalized by the largest helped count, so a store with counts 1 vs 10 ranks
    the same as one with 10 vs 100;
  * per weight the report carries top-5 churn, must-loss (a baseline top-1 dropped out of the
    top-k), helped entries promoted/demoted, and noise-candidate movement;
  * the verdict is boolean and carries its numbers; nothing touches production ranking.

On the pre-slice tree there is no ``eval.helped_ablation`` module, so this module fails to
import -- the tests fail there by construction.
"""
import json
import sys
from pathlib import Path

import pytest

from agentkit import memory
from agentkit.core import Ctx

sys.path.insert(0, str(Path(__file__).parent))

from eval import helped_ablation as HA  # noqa: E402

BRIEF = "fix the widget handler retry backoff rule"


@pytest.fixture
def wired(tmp_path):
    """A real store plus a one-brief corpus: eight on-topic entries, two off-topic fillers."""
    (tmp_path / ".agentkit").mkdir()
    ctx = Ctx(root=tmp_path, cwd=tmp_path)
    for i in range(8):
        memory.add(ctx, f"Widget handler note {i}",
                   f"Widget handler retry backoff rule number {i}; rule {i} retries the widget "
                   f"handler with backoff so the scheduler settles.", "lessons")
    memory.add(ctx, "Release checklist", "Cut the version tag, run pytest, publish.", "lessons")
    memory.add(ctx, "Lunch notes", "Soup and a salad near the office.", "lessons")
    corpus = {"schema_version": "2.0", "entries": [
        {"id": "fx_1", "brief": BRIEF, "check": ["true"]},
        {"id": "fx_2", "brief": BRIEF + " on the scheduler", "check": ["true"]},
    ]}
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")
    return tmp_path, path


def _top5(result, w):
    return {row["brief_id"]: row["variants"][str(w)] for row in result["per_brief"]}


def _baseline_top5(result):
    return {row["brief_id"]: row["baseline"] for row in result["per_brief"]}


def test_weights_and_zero_matches_baseline(wired):
    root, corpus = wired
    result = HA.ablate(root, corpus)
    assert list(result["weights"]) == [0.0, 0.5, 1.0]
    zero = result["arms"]["0.0"]
    assert zero["top5_churn"]["briefs_changed"] == 0
    assert zero["top5_churn"]["ids_replaced"] == 0
    assert zero["must_loss"] == []
    assert zero["helped_promoted"] == [] and zero["helped_demoted"] == []
    assert _top5(result, 0.0) == _baseline_top5(result)


def test_boost_unit_math_and_normalization():
    base = [("a", 0.0200), ("b", 0.0190), ("c", 0.0180), ("d", 0.0170)]
    helped = {"d": 10, "c": 5}
    assert HA.boost(base, helped, 0.0) == base
    lit = HA.boost(base, helped, 1.0)
    assert [mid for mid, _ in lit][0] == "d"
    # normalized: the same shape of counts at a different scale ranks identically
    scaled = HA.boost(base, {k: v * 10 for k, v in helped.items()}, 1.0)
    assert [mid for mid, _ in lit] == [mid for mid, _ in scaled]
    # an unhelped entry keeps its exact baseline score/tie-break position
    assert [mid for mid, _ in lit if mid not in helped] == ["a", "b"]


def test_boost_only_reranks_entries_already_recalled():
    """The boost is a re-rank, not a recall arm: an id absent from the baseline cannot enter."""
    base = [("a", 0.02), ("b", 0.01)]
    out = HA.boost(base, {"ghost": 99, "a": 1}, 1.0)
    assert [mid for mid, _ in out] == ["a", "b"]


def test_boost_promotes_a_helped_entry(wired):
    root, corpus = wired
    # a recalled entry the baseline leaves outside its top-5; a boost must lift it in
    deep = HA.ablate(root, corpus, limit=12)["per_brief"][0]["baseline"]
    target = deep[7]
    result = HA.ablate(root, corpus, helped={target: 10})
    assert target in result["arms"]["1.0"]["helped_promoted"]
    lit = _top5(result, 1.0)["fx_1"]
    assert lit[0] == target
    assert target in lit
    assert result["arms"]["1.0"]["top5_churn"]["ids_replaced"] > 0
    assert target in result["arms"]["1.0"]["entered_topk"]
    # the same boost at weight 0.5 is weaker, so churn cannot exceed the 1.0 run
    half = result["arms"]["0.5"]["top5_churn"]["ids_replaced"]
    assert half <= result["arms"]["1.0"]["top5_churn"]["ids_replaced"]


def test_must_loss_is_reported_with_numbers(wired):
    root, corpus = wired
    base = HA.ablate(root, corpus, limit=12)["per_brief"][0]["baseline"]
    # five entries the baseline leaves outside its top-5, all boosted above its top-1
    strong = {mid: 10 - i for i, mid in enumerate(base[5:10])}
    result = HA.ablate(root, corpus, helped=strong)
    block = result["arms"]["1.0"]
    assert block["must_loss_count"] == len(block["must_loss"])
    assert set(block["must_loss"]) <= {row["brief_id"] for row in result["per_brief"]}
    assert block["must_loss_count"] >= 1, "five boosted entries must push a top-1 out of the top-5"
    assert HA.must_lost(["a", "b", "c"], ["b", "c", "d"]) is True
    assert HA.must_lost(["a", "b"], ["a", "b"]) is False


def test_noise_movement_and_helped_block_are_reported(wired):
    root, corpus = wired
    result = HA.ablate(root, corpus, helped={"nope": 3})
    for w in result["weights"]:
        block = result["arms"][str(w)]
        for key in ("variant", "entered", "left"):
            assert isinstance(block["noise"][key], list)
        assert isinstance(block["entered_topk"], list)
        assert isinstance(block["exited_topk"], list)
    helped = result["helped"]
    assert helped["counts"] == {"nope": 3}
    assert helped["small_n"] is True  # no task records under the fixture root


def test_verdict_has_numbers_and_never_ships_without_signal(wired):
    root, corpus = wired
    result = HA.ablate(root, corpus)
    verdict = result["verdict"]
    assert verdict["ship"] is False
    assert verdict["reason"] == "no_signal"
    assert any(ch.isdigit() for ch in verdict["note"])
    text = HA.result_json(result)
    json.loads(text)
    assert "weight\tchurn\tmust_loss" in HA.summary_line(result)


def test_deterministic(wired):
    root, corpus = wired
    a = HA.ablate(root, corpus, helped={"x": 2})
    b = HA.ablate(root, corpus, helped={"x": 2})
    assert HA.result_json(a) == HA.result_json(b)
