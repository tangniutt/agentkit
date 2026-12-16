"""Tests for the offline skill auto-proposal candidate miner.

The miner is propose-only: it reads corpus briefs, clusters repeated task
shapes, and emits candidate skill proposals. It never writes into a skills
directory.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "eval" / "skill_proposals.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("skill_proposals", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["skill_proposals"] = mod
    spec.loader.exec_module(mod)
    return mod


sp = _load_module()


def _entry(brief: str, eid: str) -> dict:
    return {"id": eid, "brief": brief}


def test_repeated_shape_yields_candidate():
    entries = [
        _entry("Add retry helper to the fetch client, with tests.", "ec_a"),
        _entry("Add retry helper to the fetch client, with docs.", "ec_b"),
        _entry("Add retry helper to the fetch client, and changelog.", "ec_c"),
        _entry("Rewrite the database migration runner from scratch.", "ec_d"),
    ]
    proposals = sp.mine_proposals(entries, min_support=3)
    assert len(proposals) == 1
    cand = proposals[0]
    assert cand["support"] == 3
    assert sorted(cand["example_brief_ids"]) == ["ec_a", "ec_b", "ec_c"]
    assert "retry" in cand["title"]
    assert "fetch" in cand["title"]
    # JSON-serialisable and propose-only (no path keys pointing at a skills dir)
    json.dumps(cand)


def test_unique_briefs_yield_none():
    entries = [
        _entry("Rewrite the database migration runner from scratch.", "ec_1"),
        _entry("Profile the websocket handshake latency under load.", "ec_2"),
        _entry("Document the retry semantics for the queue consumer.", "ec_3"),
        _entry("Add a dark mode toggle to the settings panel.", "ec_4"),
        _entry("Investigate flaky snapshot tests in continuous integration.", "ec_5"),
    ]
    assert sp.mine_proposals(entries, min_support=3) == []


def test_existing_skill_overlap_reported():
    entries = [
        _entry("Add retry helper to the fetch client now.", f"ec_{i}") for i in range(3)
    ]
    proposals = sp.mine_proposals(
        entries, min_support=3, existing_skills=["retry-helper", "unrelated-skill"]
    )
    assert len(proposals) == 1
    assert proposals[0]["existing_skill_overlap"] == ["retry-helper"]


def test_boilerplate_is_not_a_shape():
    # All three share only worker boilerplate; that must not become a proposal.
    entries = [
        _entry("FIRST EDIT within 5 tool calls. Fix the parser bug.", "ec_x"),
        _entry("FIRST EDIT within 5 tool calls. Document the CLI flags.", "ec_y"),
        _entry("FIRST EDIT within 5 tool calls. Refactor the scheduler loop.", "ec_z"),
    ]
    assert sp.mine_proposals(entries, min_support=3) == []
