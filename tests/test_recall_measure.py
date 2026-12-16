# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Contract pinned for eval/recall_measure.py (offline recall-quality baseline).

The measure runs the real lexical recall (``memory.select_for_task``, RRF k=60 over FTS bm25,
anchor hits and recency, top 5) over every corpus brief on a fixture store and reports, per arm
and for the fused ranking:

* top-k ids + scores per brief,
* coverage (briefs whose best fused score clears ``pack.MEMORY_FLOOR``),
* a score distribution,
* arm agreement (overlap@5 between the three arm rankings),
* entries never recalled and entries recalled for more than half the briefs.

Everything is script-only, deterministic and offline. The output must also say, in plain words,
that no relevance labels exist -- it measures behaviour, not quality.

On pristine 0.3.21 there is no ``eval.recall_measure`` module, so this file fails at import.
"""
import json
from pathlib import Path

import pytest

from agentkit import memory
from agentkit.core import Ctx
from agentkit.pack import MEMORY_FLOOR

from eval import recall_measure as RM

# Vocabulary shared by the recallable entries and by two of the three briefs.
COMMON = "recall measure corpus brief zone caps tokens"


@pytest.fixture
def fixture_repo(tmp_path):
    """A minimal real store (3 entries) plus a corpus of three briefs."""
    root = tmp_path / "p"
    root.mkdir()
    (root / "eval").mkdir()
    (root / "eval" / "agate.py").write_text("def harvest():\n    pass\n", encoding="utf-8")
    ctx = Ctx(root=root, cwd=root)
    memory.add(ctx, "Recall measure baseline", COMMON + " the harness scores the fused arms",
               "lessons", mid="recall-one", anchors=["eval/agate.py"])
    memory.add(ctx, "Zone cap ablation", COMMON + " pack tokens metric ablation",
               "lessons", mid="zone-two", anchors=["eval/agate.py"])
    memory.add(ctx, "Vacuum pump upkeep", "replace the vacuum pump oil filter every season",
               "lessons", mid="vacuum-three")
    corpus = {"schema_version": "2.0", "entries": [
        {"id": "fx_1", "brief": COMMON + " at eval/agate.py"},
        {"id": "fx_2", "brief": COMMON + " second brief"},
        {"id": "fx_3", "brief": "zzz qqq unmatched words only"},
    ]}
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")
    return root, path


def test_result_shape(fixture_repo):
    root, corpus = fixture_repo
    res = RM.measure(root=root, corpus_path=corpus)
    assert res["briefs"] == 3
    assert res["limit"] == 5
    assert sorted(res["arms"]) == ["anchor", "fts", "recency"]
    assert len(res["per_brief"]) == 3
    for row in res["per_brief"]:
        assert set(row["arms"]) == {"fts", "anchor", "recency"}
        for ids in row["arms"].values():
            assert isinstance(ids, list) and len(ids) <= 5
        assert isinstance(row["fused"], list) and len(row["fused"]) <= 5
        assert set(row["fused_scores"]) == set(row["fused"])
        if row["brief_id"] in ("fx_1", "fx_2"):
            assert row["fused"], "the two lexical briefs must recall something"


def test_coverage_counts_only_briefs_above_the_floor(fixture_repo):
    root, corpus = fixture_repo
    res = RM.measure(root=root, corpus_path=corpus)
    cov = res["coverage"]
    assert cov["briefs"] == 3
    assert cov["briefs_covered"] == 2, cov
    assert cov["rate"] == pytest.approx(2 / 3, abs=1e-6)
    assert cov["floor"] == pytest.approx(MEMORY_FLOOR)
    # the unmatched brief still gets no candidate at all
    miss = [r for r in res["per_brief"] if r["brief_id"] == "fx_3"][0]
    assert miss["fused"] == []


def test_dead_weight_and_noise_candidates(fixture_repo):
    root, corpus = fixture_repo
    res = RM.measure(root=root, corpus_path=corpus)
    assert "vacuum-three" in res["never_recalled"]
    # both lexical entries are recalled by 2 of 3 briefs (>50%) -> noise candidates
    assert "recall-one" in res["over_half"]
    assert "zone-two" in res["over_half"]
    assert "vacuum-three" not in res["over_half"]


def test_score_distribution_and_arm_agreement(fixture_repo):
    root, corpus = fixture_repo
    res = RM.measure(root=root, corpus_path=corpus)
    dist = res["score_distribution"]
    for k in ("count", "min", "median", "max", "mean", "below_floor"):
        assert k in dist
    assert dist["count"] > 0
    assert dist["min"] <= dist["median"] <= dist["max"]
    agree = res["arm_agreement"]
    for pair in ("fts_anchor", "fts_recency", "anchor_recency"):
        assert pair in agree
        assert 0.0 <= agree[pair] <= res["limit"]


def test_fused_ranking_is_the_real_recall(fixture_repo):
    root, corpus = fixture_repo
    ctx = Ctx(root=root, cwd=root)
    res = RM.measure(root=root, corpus_path=corpus)
    for row in res["per_brief"]:
        want = [m["id"] for m in memory.select_for_task(ctx, row["brief"], limit=5)]
        assert row["fused"] == want


def test_deterministic_and_json_able(fixture_repo):
    root, corpus = fixture_repo
    a = RM.measure(root=root, corpus_path=corpus)
    b = RM.measure(root=root, corpus_path=corpus)
    assert RM.result_json(a) == RM.result_json(b)
    json.loads(RM.result_json(a))
    line = RM.summary_line(a)
    assert "coverage" in line and "\n" in line


def test_output_states_the_limits(fixture_repo):
    root, corpus = fixture_repo
    res = RM.measure(root=root, corpus_path=corpus)
    text = " ".join(res["limits"]).lower()
    assert "no relevance labels" in text
    assert "behaviour" in text
