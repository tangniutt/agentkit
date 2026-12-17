# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for the noise-candidate deep dive (``eval/noise_candidates.py``).

The fixtures are plain dicts, no store and no corpus file: the module's analysis is pure over
``(entries, corpus, per_brief, helped_counts)``, which is what makes the numbers reproducible.
"""
from __future__ import annotations

import re

from eval.noise_candidates import (
    analyze_entries,
    curation_proposal,
    profile_entry,
    shared_anchors,
    shared_terms,
    simulate_effect,
    summary_line,
)

WORDS = re.compile(r"[A-Za-z0-9_]+")


def words(text: str) -> set:
    return {w.lower() for w in WORDS.findall(str(text or ""))}


ENTRIES = [
    {"id": "lesson-noise", "title": "Release verification checklist",
     "body": "verify release build tests check always",
     "anchors": ["scripts/verify.py", "tests/"]},
    {"id": "lesson-anchor", "title": "Wrapper helper",
     "body": "wrapper helper verify",
     "anchors": ["verify.py", "tests/"]},
    {"id": "lesson-split", "title": "Release and widget notes",
     "body": "release widget build handler check rename",
     "anchors": ["agentkit/memory.py", "agentkit/tasks.py", "widget/handler.py",
                 "eval/recall_measure.py"]},
    {"id": "lesson-useful", "title": "Evidence citations are segment scoped",
     "body": "cite the segment never the task id alone", "anchors": ["README.md"]},
    {"id": "outcome-dead", "title": "Widget handler rename",
     "body": "widget handler rename verify tests", "anchors": ["widget/handler.py"]},
]

CORPUS = [
    {"brief_id": "b1", "brief": "release build tests check"},
    {"brief_id": "b2", "brief": "release verify tests"},
    {"brief_id": "b3", "brief": "build release check tests"},
    {"brief_id": "b4", "brief": "widget handler rename"},
]

# Mirrors recall_measure.measure's per-brief rows: fused top-k plus each arm's top-k ids.
PER_BRIEF = [
    {"brief_id": "b1", "brief": CORPUS[0]["brief"],
     "fused": ["lesson-noise", "lesson-anchor", "lesson-split"],
     "arms": {"fts": ["lesson-noise"], "anchor": ["lesson-anchor", "lesson-noise"],
              "recency": ["lesson-noise"]}},
    {"brief_id": "b2", "brief": CORPUS[1]["brief"],
     "fused": ["lesson-noise", "lesson-anchor", "lesson-split"],
     "arms": {"fts": ["lesson-noise", "lesson-anchor"],
              "anchor": ["lesson-noise", "lesson-anchor"],
              "recency": ["lesson-noise", "lesson-anchor"]}},
    {"brief_id": "b3", "brief": CORPUS[2]["brief"],
     "fused": ["lesson-noise", "lesson-anchor", "lesson-split"],
     "arms": {"fts": ["lesson-split", "lesson-noise"], "anchor": ["lesson-noise"],
              "recency": ["lesson-noise", "lesson-split"]}},
    {"brief_id": "b4", "brief": CORPUS[3]["brief"],
     "fused": ["outcome-dead"], "arms": {"fts": ["outcome-dead"], "anchor": [], "recency": []}},
]

HELPED = {"lesson-noise": 1, "lesson-anchor": 1, "lesson-useful": 3}
TASKS_WITH = 4


def fake_fts(entry: dict, brief: str) -> bool:
    brief_words = words(brief)
    text = str(entry.get("title") or "") + " " + str(entry.get("body") or "")
    return bool(brief_words & words(text))


def fake_anchor(entry: dict, brief: str) -> int:
    brief_words = words(brief)
    n = 0
    for a in entry.get("anchors") or []:
        stem = str(a).rstrip("/").rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
        if stem in brief_words:
            n += 1
    return n


def run():
    return analyze_entries(ENTRIES, CORPUS, PER_BRIEF, HELPED, tasks_with=TASKS_WITH,
                           fts_fn=fake_fts, anchor_fn=fake_anchor)


def profile(entry_id: str) -> dict:
    entry = next(e for e in ENTRIES if e["id"] == entry_id)
    return profile_entry(entry, CORPUS, PER_BRIEF, HELPED, tasks_with=TASKS_WITH, entries=ENTRIES)


def test_noise_and_dead_lists():
    result = run()
    assert result["briefs"] == 4
    assert result["noise_candidates"] == ["lesson-anchor", "lesson-noise", "lesson-split"]
    assert result["never_recalled"] == ["lesson-useful"]
    assert result["entries"]["lesson-noise"]["recalled"] == 3
    assert result["entries"]["lesson-noise"]["recall_rate"] == 0.75
    assert result["entries"]["lesson-useful"]["recall_rate"] == 0.0


def test_profile_records_arms_and_helped():
    noise = run()["entries"]["lesson-noise"]
    assert noise["arms"] == {"fts": 3, "anchor": 3, "recency": 3}
    assert noise["helped"] == 1
    assert noise["helped_rate"] == 0.25
    # recalled for 3/4 briefs but kept by only 1/4 verified tasks -> surfaced everywhere, generic
    assert noise["usefulness"] == "generic"
    assert run()["entries"]["lesson-useful"]["usefulness"] == "useful"
    assert run()["entries"]["outcome-dead"]["usefulness"] == "rare"


def test_shared_terms_and_anchors():
    noise = next(e for e in ENTRIES if e["id"] == "lesson-noise")
    terms = shared_terms(noise, CORPUS)
    assert {"release", "build", "tests", "verify", "check"} <= set(terms)
    assert "always" not in terms  # never appears in a brief
    assert "release" not in shared_terms(ENTRIES[3], CORPUS)  # useful entry is specific

    anchors = shared_anchors(noise, ENTRIES)
    assert set(anchors) == {"tests", "verify"}  # both stems shared with other entries


def test_curation_actions():
    result = run()
    assert result["entries"]["lesson-noise"]["curation"]["action"] == "trim_generic_terms"
    assert result["entries"]["lesson-anchor"]["curation"]["action"] == "narrow_anchors"
    assert result["entries"]["lesson-split"]["curation"]["action"] == "split"
    assert result["entries"]["lesson-useful"]["curation"]["action"] == "keep"

    noise = next(e for e in ENTRIES if e["id"] == "lesson-noise")
    assert curation_proposal(profile("lesson-noise"), noise, ENTRIES)["action"] \
        == "trim_generic_terms"


def test_simulation_trims_generic_terms():
    noise = next(e for e in ENTRIES if e["id"] == "lesson-noise")
    proposal = curation_proposal(profile("lesson-noise"), noise, ENTRIES)
    # "verify" is in one brief only, so it is topical here, not generic: it survives the trim
    assert set(proposal["trim"]) == {"release", "build", "tests", "check"}
    effect = simulate_effect(noise, PER_BRIEF, proposal, fts_fn=fake_fts, anchor_fn=fake_anchor)
    assert effect["simulated"] is True
    assert effect["recall_rate_before"] == 0.75
    # b1/b3 matched on trimmed words only; b2 still matches "verification" (fts is prefix-based)
    assert effect["briefs_dropped"] == ["b1", "b3"]
    assert effect["recall_rate_after"] == 0.25
    assert effect["delta"] < 0


def test_simulation_narrows_anchors():
    anchor = next(e for e in ENTRIES if e["id"] == "lesson-anchor")
    proposal = curation_proposal(profile("lesson-anchor"), anchor, ENTRIES)
    effect = simulate_effect(anchor, PER_BRIEF, proposal, fts_fn=fake_fts, anchor_fn=fake_anchor)
    # b1 and b3 surface it only through the generic "verify"/"tests" stems
    assert effect["simulated"] is True
    assert effect["briefs_dropped"] == ["b1", "b3"]
    assert effect["recall_rate_after"] == 0.25


def test_split_and_keep_are_not_simulated():
    for entry_id in ("lesson-split", "lesson-useful"):
        entry = next(e for e in ENTRIES if e["id"] == entry_id)
        proposal = curation_proposal(profile(entry_id), entry, ENTRIES)
        effect = simulate_effect(entry, PER_BRIEF, proposal, fts_fn=fake_fts, anchor_fn=fake_anchor)
        assert effect["simulated"] is False
        assert effect["delta"] == 0.0
        # their rates still show why: split is broadly recalled, useful never is
        assert run()["entries"][entry_id]["recall_rate"] in (0.0, 0.75)


def test_noop_trim_is_demoted_and_never_recalled_kept():
    """A trim that drops nothing, and an entry with nothing to trim, are not proposed as edits."""
    entries = [
        {"id": "lesson-spread", "title": "Spread",
         "body": "the beta gamma delta alpha", "anchors": []},
        {"id": "outcome-never", "title": "Nothing here", "body": "zzz", "anchors": []},
    ]
    corpus = [{"brief_id": "b1", "brief": "the beta"},
              {"brief_id": "b2", "brief": "the gamma"},
              {"brief_id": "b3", "brief": "the delta"},
              {"brief_id": "b4", "brief": "nothing at all"}]
    per_brief = []
    for row in corpus:
        fused = ["lesson-spread"] if row["brief_id"] != "b4" else []
        per_brief.append({"brief_id": row["brief_id"], "brief": row["brief"], "fused": fused,
                          "arms": {"fts": fused, "anchor": [], "recency": fused}})
    result = analyze_entries(entries, corpus, per_brief, {}, tasks_with=4,
                            fts_fn=fake_fts, anchor_fn=fake_anchor)
    spread = result["entries"]["lesson-spread"]
    # "the" is the only word generic enough to trim, and every brief also matches a distinct
    # word, so the trim removes nothing: the body carries four topics, which is a split
    assert spread["curation"]["action"] == "split"
    assert spread["effect"]["briefs_dropped"] == []
    never = result["entries"]["outcome-never"]
    assert never["usefulness"] == "never_recalled"
    assert never["curation"]["action"] == "keep"
    assert "never recalled" in never["curation"]["reason"]


def test_helped_lift_flags_a_confounded_signal():
    noise = run()["entries"]["lesson-noise"]
    # recalled 75% of the time but kept by only 25% of tasks: helped_rate < recall_rate
    assert noise["helped_lift"] == round(0.25 - 0.75, 4)
    assert noise["helped_confounded"] is True
    assert noise["usefulness"] == "generic"


def test_sole_match_terms_name_the_driver():
    result = run()
    # b2 ("release verify tests") reaches lesson-split through "release" alone; one brief is not
    # a driver (the drivers list needs two), so the split stays a multi-topic call
    assert result["entries"]["lesson-split"]["sole_match_terms"] == {"release": 1}
    assert result["entries"]["lesson-split"]["drivers"] == []
    # b1 matches lesson-noise on several words, so no single term is its sole reason either
    assert result["entries"]["lesson-noise"]["drivers"] == []


def test_summary_and_determinism():
    first = run()
    second = run()
    assert first == second  # pure over its inputs
    text = summary_line(first)
    assert "noise_candidates\tlesson-anchor,lesson-noise,lesson-split" in text
    assert "never_recalled\tlesson-useful" in text
    assert "lesson-noise" in text and "trim_generic_terms" in text
