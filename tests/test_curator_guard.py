# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Curator proposal guard: simulate recall before apply (proposal-only, no store writes)."""
import json

import pytest

from eval import curator_guard

CORPUS = [
    {"brief_id": "b1", "brief": "alpha deploy pipeline"},
    {"brief_id": "b2", "brief": "beta deploy notes"},
    {"brief_id": "b3", "brief": "gamma release checklist"},
    {"brief_id": "b4", "brief": "delta tests"},
]


def _fts(entry, brief):
    query = [w.lower() for w in str(brief).split()]
    hay = {w.lower() for w in (str(entry.get("title") or "") + " "
                               + str(entry.get("body") or "")).split()}
    return any(h.startswith(q) for q in query for h in hay)


def _anchor(entry, brief):
    return 0


def _entries():
    return [
        {"id": "broad", "title": "deploy", "body": "deploy release tests", "anchors": []},
        {"id": "narrow", "title": "alpha", "body": "alpha pipeline", "anchors": []},
        {"id": "dead", "title": "zebra", "body": "zebra stripes", "anchors": []},
    ]


def _per_brief(entries):
    rows = []
    for item in CORPUS:
        fused = [e["id"] for e in entries if _fts(e, item["brief"])]
        rows.append({"brief_id": item["brief_id"], "brief": item["brief"], "fused": fused})
    return rows


def _guard(proposal):
    entries = _entries()
    return curator_guard.guard(proposal, entries, CORPUS, _per_brief(entries),
                               fts_fn=_fts, anchor_fn=_anchor)


def test_safe_narrow_add_reports_delta_without_flags():
    out = _guard({"actions": [{"op": "add", "id": "new-narrow", "title": "alpha",
                               "body": "alpha pipeline step", "category": "project-info"}]})
    assert out["verdict"] == "safe"
    assert out["findings"] == []
    row = out["entries"]["new-narrow"]
    # b1 only: one of four briefs, below the over-half line
    assert row["simulated_rate_after"] == pytest.approx(0.25)
    assert row["recall_rate_before"] == 0.0
    assert row["action"] == "add"


def test_broad_add_is_flagged_as_new_noise_candidate():
    out = _guard({"actions": [{"op": "add", "id": "new-broad", "title": "deploy",
                               "body": "deploy release pipeline tests", "category": "project-info"}]})
    assert out["verdict"] == "review"
    kinds = {f["kind"]: f for f in out["findings"]}
    assert "new_noise_candidate" in kinds
    f = kinds["new_noise_candidate"]
    assert f["id"] == "new-broad"
    assert f["simulated_rate_after"] > 0.5
    assert out["entries"]["new-broad"]["simulated_rate_after"] > 0.5


def test_update_that_broadens_an_entry_is_flagged():
    out = _guard({"actions": [{"op": "update", "id": "narrow",
                               "body": "alpha pipeline deploy release tests"}]})
    assert out["verdict"] == "review"
    assert any(f["kind"] == "new_noise_candidate" and f["id"] == "narrow"
               for f in out["findings"])
    row = out["entries"]["narrow"]
    assert row["recall_rate_before"] == 0.25
    assert row["simulated_rate_after"] > 0.5


def test_delete_noise_candidate_is_safe_and_zeroes_its_rate():
    out = _guard({"actions": [{"op": "delete", "id": "broad"}]})
    assert out["verdict"] == "safe"
    row = out["entries"]["broad"]
    assert row["action"] == "delete"
    assert row["recall_rate_before"] == 1.0
    assert row["simulated_rate_after"] == 0.0


def test_update_that_leaves_a_never_recalled_entry_dead_is_flagged():
    out = _guard({"actions": [{"op": "update", "id": "dead", "body": "zebra stripes remain"}]})
    assert out["verdict"] == "review"
    f = [x for x in out["findings"] if x["kind"] == "orphaned_never_recalled"]
    assert f and f[0]["id"] == "dead"
    row = out["entries"]["dead"]
    assert row["recall_rate_before"] == 0.0
    assert row["simulated_rate_after"] == 0.0


def test_noop_and_invalid_actions_are_ignored():
    out = _guard({"actions": [{"op": "noop", "id": "broad"},
                              {"op": "truncate", "id": "broad"},
                              "not-an-object"]})
    assert out["verdict"] == "safe"
    assert out["entries"] == {}
    assert len(out["skipped"]) >= 2


def test_proposal_file_shape_is_read_and_store_is_never_touched(tmp_path):
    root = tmp_path / "proj"
    pdir = root / ".agentkit" / "curator" / "proposals"
    pdir.mkdir(parents=True)
    doc = {"actions": [{"op": "delete", "id": "broad", "reason": "broad"}], "notes": ""}
    path = pdir / "2026-12-17-x.json"
    path.write_text(json.dumps(doc), encoding="utf-8")

    entries = _entries()
    out = curator_guard.guard_file(path, entries, CORPUS, _per_brief(entries),
                                   fts_fn=_fts, anchor_fn=_anchor)
    assert out["verdict"] == "safe"
    assert out["proposal"] == str(path)
    # no store writes anywhere: the memory dir was never created
    assert not (root / ".agentkit" / "memory").exists()


def test_limits_state_the_simulation_bound():
    out = _guard({"actions": []})
    assert out["verdict"] == "safe"
    assert any("upper bound" in lim or "bound" in lim for lim in out["limits"])
