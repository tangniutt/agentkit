# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""te44129: memory-zone relevance floor in pack assembly.

Evidence (real task te44129, 2026-12-15): the memory zone kept ``curator-limits`` at 323 tok --
30% of a 1077-tok pack -- while AGENTS.md sections were dropped for budget. The entry was not
about the task at all; lexical recall had merely grazed a keyword of the goal, and the memory zone
admitted it because the zone budget still had room. The pack is the wrong place to notice that
with no scoring: this slice makes a memory filler clear a relevance floor on the recall's OWN
score scale before it can spend zone budget.

The contract from the brief, pinned below:
  * the floor refuses an irrelevant high-token entry even when budget remains;
  * a relevant entry -- and a must/pinned entry or an index line -- is never refused by the floor;
  * the refused entry is recorded ``below-floor`` with its score, and still gets an L0 index line;
  * ``[pack] memory_floor = 0`` restores the old admission (the sabotage counterpart).

On pristine 0.3.14 ``agentkit.pack`` has no ``_memory_relevance`` / ``MEMORY_FLOOR`` and the noise
entry reaches the brief, so these tests fail there by construction.
"""
import sys
from pathlib import Path

import pytest

from agentkit import memory, pack
from agentkit.core import Ctx
from agentkit.tokens import estimate

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import seed  # noqa: E402

# The te44129 goal shape: a corpus-harvest task, whose kept memory must be about harvesting.
GOAL = "harvest the corpus: promote accepted tasks into eval/corpus_real.json"
# The on-task entry: what the harvester machinery is, anchored to the file it binds.
HARVEST_BODY = ("Accepted tasks are promoted into eval/corpus_real.json after the verifier passes; "
                "new corpus entries always start as split=tuning.")
# The noise entry: long, plausible, and only lexically near the goal -- it never says "harvest",
# "corpus" or "eval"; it shares one goal word through "promote"/"accepted" and its length makes
# it expensive. This is the te44129 shape (a keyword graze, not relevance).
NOISE_BODY = ("Curator limits: keep the per-run proposal budget small and never let pending "
              "proposals accumulate. The curator writes proposals under "
              ".agentkit/memory/proposals and a human applies them after review. ") * 8
# Filler entries that genuinely rank for the goal; they push the noise entry to the lexical tail
# without being part of the assertion (the store has real neighbours, not a two-entry toy).
FILLER_BODY = ("An accepted task was promoted; the corpus harvest wrote eval/corpus_real.json "
               "entry {i}; split tuning.")


@pytest.fixture
def proj(tmp_path):
    """The pack seed plus the te44129 shape: irrelevant high-token memory, on-task memory."""
    root = seed(tmp_path / "p")
    (root / "eval").mkdir()
    # the anchor the on-task entry binds; memory.add refuses an anchor to a file that is not there
    (root / "eval" / "agate.py").write_text("def harvest():\n    pass\n", encoding="utf-8")
    ctx = Ctx(root=root, cwd=root)
    memory.add(ctx, "Curator limits", NOISE_BODY, "lessons", mid="curator-limits")
    memory.add(ctx, "Corpus harvest", HARVEST_BODY, "lessons", mid="corpus-harvest",
               anchors=["eval/agate.py"])
    for i in range(6):
        memory.add(ctx, f"Promoted task {i}", FILLER_BODY.format(i=i), "lessons", mid=f"promoted-{i}")
    d = root / ".agentkit" / "tasks" / "te44129"
    d.mkdir(parents=True)
    task = {"id": "te44129", "goal": GOAL, "checks": ["true"], "allow": ["eval/agate.py"],
            "base": "HEAD", "backend": "codex", "memory_pack": ["curator-limits", "corpus-harvest"]}
    return root, d, task


def _build(root, d, task, cfg=None):
    return pack.build(root, cfg or {}, dict(task), "codex", root, d)


# ---------------------------------------------------------------- the noise entry is refused

def test_irrelevant_entry_is_refused_even_though_the_budget_has_room(proj):
    """The te44129 defect: the zone budget was open, so a lexical near-miss was admitted."""
    root, d, task = proj
    p = _build(root, d, task)
    # the BODY is what costs 323 tok; the title survives only in the one-line L0 index below
    assert "per-run proposal budget" not in p.brief
    assert "curator-limits" not in {k["id"] for k in p.manifest["kept"]}
    # the zone budget is genuinely open: the refused entry would have fitted
    assert p.manifest["tokens"]["by_zone"]["memory"] < pack.DEFAULT_BUDGET["memory"]
    assert estimate(NOISE_BODY) < pack.DEFAULT_BUDGET["memory"]


def test_the_on_task_entry_stays(proj):
    """The floor is not a memory diet: content that recall ranks for the goal still arrives."""
    root, d, task = proj
    p = _build(root, d, task)
    assert HARVEST_BODY in p.brief
    assert "corpus-harvest" in {k["id"] for k in p.manifest["kept"] if k["zone"] == "memory"}


def test_an_entry_recall_never_scored_is_index_only(proj):
    """An unscored filler must not outrank a weak-scored entry the floor refused.

    The old assertion admitted the full body ("no evidence either way is not a refusal").
    That was the default-allow half of the floor: an unranked entry spent L2 budget while a
    weak-scored one was demoted to an index line. The default-deny rule sends both to the
    index path and records the reason as ``unscored``.
    """
    root, d, task = proj
    memory.add(Ctx(root=root, cwd=root), "Repo style", "Small functions, no globals.", "conventions",
               pinned=True, mid="owner-style")
    p = _build(root, d, task)
    assert "Small functions, no globals." not in p.brief
    assert "owner-style" not in {k["id"] for k in p.manifest["kept"] if k["zone"] == "memory"}
    assert "index:owner-style" in {k["id"] for k in p.manifest["kept"] if k["zone"] == "memory"}
    row = next(r for r in p.manifest["dropped"] if r["id"] == "owner-style")
    assert row["reason"] == "unscored" and row["score"] is None


def test_must_items_and_index_lines_are_exempt_whatever_their_score(proj):
    """Sabotage 3: if the gate ever covered must items or index lines, this build would lose a
    binding entry or a pointer. The zone is squeezed so a demoted must item could not sneak in as
    filler either -- nothing but the exemption keeps it."""
    root, d, task = proj
    memory.add(Ctx(root=root, cwd=root), "No vendor", "Hard constraint: never touch vendor/.",
               "decisions", pinned=True, mid="no-vendor")
    # a floor far above every RRF score, and a decisions budget that fits only the binding item
    p = _build(root, d, task, {"pack": {"memory_floor": 10.0, "decisions_tokens": 5}})
    assert "never touch vendor" in p.brief
    assert "no-vendor" in {k["id"] for k in p.manifest["kept"] if k["zone"] == "decisions"}
    # and a must index line: the refused memory still tells the model it exists
    index = [k for k in p.manifest["kept"] if k["id"] == "index:curator-limits"]
    assert index and index[0]["must"] is True
    assert "- curator-limits:" in p.brief


# ---------------------------------------------------------------- the manifest records the gate

def test_refused_entry_is_recorded_below_floor_with_its_score(proj):
    root, d, task = proj
    p = _build(root, d, task)
    row = next(r for r in p.manifest["dropped"] if r["id"] == "curator-limits")
    assert row["reason"] == "below-floor"
    assert isinstance(row["score"], float) and 0.0 < row["score"] < pack.MEMORY_FLOOR
    assert row["tokens"] == estimate(pack._entry_text(
        next(m for m in memory.load_all(Ctx(root=root, cwd=root)) if m["id"] == "curator-limits")))
    assert p.manifest["memory_floor"] == pack.MEMORY_FLOOR


def test_a_refused_entry_still_leaves_its_l0_index_line(proj):
    """0.3.13's rule: dropped from the prompt is not invisible -- the model can still fetch it."""
    root, d, task = proj
    p = _build(root, d, task)
    index = [k for k in p.manifest["kept"] if k["id"] == "index:curator-limits"]
    assert index and index[0]["must"] is True
    assert "- curator-limits:" in p.brief


def test_the_default_floor_is_derived_from_the_recall_score_scale():
    """The knob is not a round number: it is the recall fusion's smallest top-ranked single-arm
    score, 1 / (RRF_K + 1), read from memory.py rather than copied."""
    assert pack.MEMORY_FLOOR == pytest.approx(1.0 / (memory.RRF_K + 1))
    # the documented scale: a text+anchor hit at rank 0 clears the floor by a wide margin,
    # a tail lexical hit does not
    best = memory.RRF_WEIGHTS["fts"] / (memory.RRF_K + 1) + memory.RRF_WEIGHTS["anchor"] / (memory.RRF_K + 1)
    assert pack.MEMORY_FLOOR < best
    tail = memory.RRF_WEIGHTS["fts"] / (memory.RRF_K + 10)
    assert tail < pack.MEMORY_FLOOR


def test_the_floor_is_a_config_knob(proj):
    assert pack.settings({"pack": {"memory_floor": 0.5}})["memory_floor"] == 0.5
    assert pack.settings({})["memory_floor"] == pack.MEMORY_FLOOR
    # a negative or non-number value falls back to the default rather than disabling the gate
    assert pack.settings({"pack": {"memory_floor": -1}})["memory_floor"] == pack.MEMORY_FLOOR
    assert pack.settings({"pack": {"memory_floor": "nope"}})["memory_floor"] == pack.MEMORY_FLOOR


# ---------------------------------------------------------------- sabotage: floor 0 admits noise

def test_floor_zero_admits_the_noise_and_proves_this_test_measures_the_gate(proj):
    """Sabotage 2: with the knob at 0 the same fixture admits ``curator-limits`` again. If this
    assertion ever stops holding, the test above is measuring the fixture, not the floor."""
    root, d, task = proj
    p = _build(root, d, task, {"pack": {"memory_floor": 0}})
    assert "Curator limits" in p.brief and "per-run proposal budget" in p.brief
    assert "curator-limits" in {k["id"] for k in p.manifest["kept"]}
    assert not any(r.get("reason") == "below-floor" for r in p.manifest["dropped"])
    assert "memory_floor" not in p.manifest


def test_a_higher_floor_refuses_more_but_never_the_must_item(proj):
    """The knob moves the gate in both directions: raising it refuses the on-task filler too,
    while the pinned/must path is untouched."""
    root, d, task = proj
    p = _build(root, d, task, {"pack": {"memory_floor": 0.5}})
    assert "per-run proposal budget" not in p.brief and HARVEST_BODY not in p.brief
    dropped = {r["id"] for r in p.manifest["dropped"] if r.get("reason") == "below-floor"}
    assert {"curator-limits", "corpus-harvest"} <= dropped
