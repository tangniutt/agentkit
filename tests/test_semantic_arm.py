"""Inventory test: the offline char n-gram semantic arm and its 4th-arm ablation.

Fails on pristine 0.3.29 because ``eval.semantic_arm`` does not exist there (module absent).
The arm is char 3-5gram TF-IDF cosine -- no embeddings, no network, no model download.
"""
import json

import pytest

from agentkit import memory
from eval import semantic_arm


TARGET = {
    "id": "target-retry",
    "title": "Retry backoff policy",
    "body": "Failed upload workers retry with jitter; the delay doubles and caps at one minute.",
}
DISTRACTORS = [
    {"id": "d-license", "title": "Vendored license",
     "body": "Vendored tree keeps Apache headers and a NOTICE entry for every copied file."},
    {"id": "d-pack", "title": "Pack budget",
     "body": "L0 index lines replace dropped sections; the pack budget cap is 1500 tokens."},
    {"id": "d-worker", "title": "Worker stall brake",
     "body": "Read-only calls are counted and the worker is steered back to source edits."},
]
ENTRIES = [TARGET] + DISTRACTORS


def _words(text):
    return {w.lower().strip(".,;:") for w in text.split()}


def test_paraphrase_brief_ranks_target_first():
    """A paraphrase with no shared words but shared substrings still ranks the target first."""
    brief = "Flaky sending retries backoffs jittered delays doubled capping"
    assert not (_words(brief) & _words(TARGET["title"] + " " + TARGET["body"])), "test brief must share no word"
    ranked = semantic_arm.rank(ENTRIES, brief)
    assert ranked, "a shared-substring paraphrase must produce arm hits"
    assert ranked[0][0] == TARGET["id"]
    assert ranked[0][1] > 0.0


def test_unrelated_query_produces_no_hits():
    assert semantic_arm.rank(ENTRIES, "zzqxv") == []


def test_ngrams_are_char_3_to_5():
    grams = semantic_arm.ngrams("abcd")
    assert set(grams) == {"abc", "bcd", "abcd"}
    assert semantic_arm.ngrams("") == []


def test_fusion_is_deterministic_and_adds_without_removing():
    """Adding the semantic arm as a 4th RRF arm only reorders; it never drops a baseline id."""
    arms = {"fts": [("a", 1.0 / 61), ("b", 1.0 / 62)],
            "anchor": [("b", 1.0 / 61)],
            "recency": [("a", 0.1 / 61), ("b", 0.1 / 62)]}
    sem = [("c", 1.0 / 61), ("a", 1.0 / 62)]
    base = [mid for mid, _ in semantic_arm.fuse(arms, [], 0.0)]
    hit = [mid for mid, _ in semantic_arm.fuse(arms, sem, 1.0)]
    assert sorted(base) == ["a", "b"]
    assert "c" in hit and set(base) <= set(hit)
    assert semantic_arm.fuse(arms, sem, 0.5) == semantic_arm.fuse(arms, sem, 0.5)


def test_default_is_off_by_measurement():
    """Measured 2026-12-16 (CHANGELOG): no weight raised coverage, so memory.py stays untouched."""
    assert not hasattr(memory, "semantic_arm"), "no wiring without a measured improvement"
    assert "semantic_arm" not in memory.RRF_WEIGHTS
    assert set(memory.RRF_WEIGHTS) == {"fts", "anchor", "recency"}


def test_ablate_report_is_json_safe(tmp_path):
    """The ablation writes a plain-JSON report: no NaN, no tuples, stable keys."""
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps({"entries": [
        {"id": "b1", "brief": "Flaky sending retries backoffs jittered delays doubled capping"},
        {"id": "b2", "brief": "zzqxv qqvzz"},
    ]}), encoding="utf-8")
    report = semantic_arm.ablate(tmp_path, corpus, limit=3)
    assert json.loads(json.dumps(report)) == report
    for weight in ("0.5", "1.0"):
        block = report["arms"][weight]
        for key in ("agreement", "coverage", "noise", "dead_weight", "promoted", "demoted"):
            assert key in block
