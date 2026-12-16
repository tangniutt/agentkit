# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""The eval harness must measure the anchor arm with the real, shared matcher.

``eval/recall_measure.py`` once carried its own path-only copy of the anchor matcher, so a
brief that names only a file stem (``agate`` for ``eval/agate.py``) scored zero anchor hits
in the measurement even though ``memory.select_for_task`` counted it. The harness
under-measured the fixed arm; these tests pin that the anchor arm now calls
``memory.anchor_hits`` with the store's unique stems.

On pristine 0.3.23 the duplicate matcher is path-only, so both tests fail.
"""
import json

import pytest

from agentkit import memory
from agentkit.core import Ctx

from eval import recall_measure as RM


@pytest.fixture
def stem_repo(tmp_path):
    """One entry anchored to ``eval/agate.py`` plus two entries that never mention it."""
    root = tmp_path / "p"
    (root / "eval").mkdir(parents=True)
    (root / "tools").mkdir(parents=True)
    (root / "eval" / "agate.py").write_text("def harvest():\n    pass\n", encoding="utf-8")
    (root / "tools" / "pump.py").write_text("def oil():\n    pass\n", encoding="utf-8")
    ctx = Ctx(root=root, cwd=root)
    memory.add(ctx, "Agate harvest notes", "harvest the agate crystals carefully",
               "lessons", mid="stem-one", anchors=["eval/agate.py"])
    memory.add(ctx, "Pump upkeep", "replace the vacuum pump oil filter every season",
               "lessons", mid="pump-two", anchors=["tools/pump.py"])
    memory.add(ctx, "Zone cap ablation", "pack tokens metric ablation zone caps",
               "lessons", mid="zone-three")
    corpus = {"schema_version": "2.0", "entries": [
        # no path in the brief: only the stem "agate" names the anchored file
        {"id": "stem_only", "brief": "tidy up the agate pipeline"},
    ]}
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")
    return root, path


def test_stem_only_brief_counts_as_anchor_hit_in_measure_output(stem_repo):
    root, corpus = stem_repo
    res = RM.measure(root=root, corpus_path=corpus)
    row = res["per_brief"][0]
    assert "stem-one" in row["arms"]["anchor"], row["arms"]
    assert "stem-one" in row["fused"] or row["arms"]["anchor"][0] == "stem-one"


def test_anchor_arm_calls_the_shared_matcher(stem_repo, monkeypatch):
    root, _ = stem_repo
    ctx = Ctx(root=root, cwd=root)
    calls = []
    real = memory.anchor_hits

    def spy(anchors, paths, words, unique_stems=frozenset()):
        calls.append((set(words), set(unique_stems)))
        return real(anchors, paths, words, unique_stems)

    monkeypatch.setattr(memory, "anchor_hits", spy)
    arms = RM._arms(ctx, "tidy up the agate pipeline")
    assert calls, "the anchor arm must go through memory.anchor_hits, not a private copy"
    assert "agate" in calls[0][1], "unique stems must be passed so a bare stem can count"
    assert [mid for mid, _ in arms["anchor"]][:1] == ["stem-one"]
