# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-24 eval set: the frozen labels must stay frozen, and must stay true to the production code.

The eval (eval/run-decision-model-eval.py) compares seat output against eval/decision-model-eval-set.json.
That only means something if the file cannot drift: these tests pin the shape, assert every curator
label names an action that exists in its own case, and re-derive the deterministic pack and lint
baselines from the code so a refactor that changes RRF or dispatch_lint fails here instead of quietly
turning the eval's "identical to RRF-only" into a tautology.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit import memory, tasks
from agentkit.core import Ctx

HERE = Path(__file__).resolve().parent
SET = HERE.parent / "eval" / "decision-model-eval-set.json"
RETRIEVAL = HERE.parent / "eval" / "fixtures" / "retrieval" / "memory.json"


@pytest.fixture(scope="module")
def spec():
    return json.loads(SET.read_text(encoding="utf-8"))


def test_set_has_the_three_seats_with_enough_frozen_cases(spec):
    seats = spec["seats"]
    assert set(seats) == {"curator_triage", "pack_prefilter", "dispatch_lint"}
    assert len(seats["curator_triage"]["cases"]) >= 20
    assert len(seats["pack_prefilter"]["cases"]) >= 20
    assert len(seats["dispatch_lint"]["cases"]) >= 8


def test_every_curator_case_labels_an_action_it_contains(spec):
    for c in spec["seats"]["curator_triage"]["cases"]:
        assert c["rank1"] in c["pre_order"], c["id"]
        names = {a.get("id") or memory.slugify(a.get("title") or "") for a in c["actions"]}
        assert c["rank1"] in names, (c["id"], c["rank1"], names)
        assert c["label_why"].strip(), c["id"]
    control = [c for c in spec["seats"]["curator_triage"]["cases"] if len(c["actions"]) < 2]
    assert len(control) == 1 and control[0]["id"] == "cur-20", "one sub-gate control case"


def _seed(root: Path, entries: list) -> Ctx:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    ctx = Ctx(root=root, cwd=root)
    for e in entries:
        memory._write(ctx, {"id": e["id"], "title": e["title"], "category": e["category"], "pinned": False,
                            "related": [], "anchors": e.get("anchors", []), "source": "host",
                            "created": e["updated"], "updated": e["updated"], "body": e["body"]})
    return ctx


def test_pack_baselines_still_match_rrf_only_selection(tmp_path, spec):
    entries = json.loads(RETRIEVAL.read_text(encoding="utf-8"))["entries"] \
        + spec["seats"]["pack_prefilter"]["seed_extra"]
    ctx = _seed(tmp_path / "repo", entries)
    for c in spec["seats"]["pack_prefilter"]["cases"]:
        got = [m["id"] for m in memory.select_for_task(ctx, c["query"], limit=5, cfg={})]
        assert got == c["expected_selection"], c["id"]


def test_lint_baselines_still_match_the_deterministic_linter(spec):
    for c in spec["seats"]["dispatch_lint"]["cases"]:
        a = SimpleNamespace(goal=c["goal"], check=c["check"], allow=c["allow"],
                            budget_tokens=c["budget_tokens"], budget_usd=None, budget_minutes=None)
        got = [x.split(":", 1)[0] for x in tasks.dispatch_lint({}, a, c["goal"])]
        assert got == c["expected_verdicts"], c["id"]


def test_pack_cases_clear_the_seat_min_candidate_gate(tmp_path, spec):
    """A pack case with fewer than 3 candidates would never call the model, so it could not fail."""
    entries = json.loads(RETRIEVAL.read_text(encoding="utf-8"))["entries"] \
        + spec["seats"]["pack_prefilter"]["seed_extra"]
    ctx = _seed(tmp_path / "repo", entries)
    mems = memory.load_all(ctx)
    for c in spec["seats"]["pack_prefilter"]["cases"]:
        rows = memory._fts_search(ctx, mems, c["query"]) or []
        assert len(rows) >= 3, (c["id"], len(rows))


def test_server_script_is_localhost_only_and_documents_its_model():
    script = (HERE.parent / "scripts" / "decision-model.sh").read_text(encoding="utf-8")
    assert "--host \"$HOST\"" in script and 'HOST=127.0.0.1' in script
    assert "0.0.0.0" not in script and "::" not in script
    assert "qwen2.5-1.5b-instruct-q4_k_m.gguf" in script
    assert "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e" in script
    assert "8089" in script
