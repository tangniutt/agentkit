# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""procedures-zone relevance floor in pack assembly.

Evidence (0.3.20 zone ablation, 26 corpus briefs): the procedures cap of 400 tokens is binding --
a cap of 200 would cut the mean pack by 181 tok with zero must-item loss -- yet the zone keeps
whatever the fill order offers. Its item score (``1.0 + 0.1 * len(evidence)``) is a seniority
proxy, not relevance to THIS task, so an old procedure that the recall merely grazed at a deep
rank is admitted as long as the zone budget still has room. This slice mirrors the memory-zone
floor (0.3.15) onto the procedures zone: a procedure filler has to clear a relevance floor on the
recall's OWN RRF score scale, or it is refused and replaced by an L0 index line.

The contract from the brief, pinned below:
  * a procedure below the floor is dropped with reason ``below-floor`` plus its score, and still
    leaves an L0 index line;
  * a procedure above the floor is kept;
  * must items and index lines are exempt whatever their score (exact ``memory_floor`` semantics);
  * ``[pack] procedures_floor = 0`` disables the gate (the sabotage counterpart).

On pristine 0.3.20 ``agentkit.pack`` has no ``procedures_floor`` setting and the noise procedure
reaches the brief, so these tests fail there by construction.
"""
import sys
from pathlib import Path

import pytest

from agentkit import memory, pack
from agentkit.core import Ctx
from agentkit.tokens import estimate

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import seed  # noqa: E402

# The corpus-harvest goal shape: procedures that matter are about harvesting.
GOAL = "harvest the corpus: promote accepted tasks into eval/corpus_real.json"
# The on-task procedure: what the harvester machinery does, anchored to the file it binds.
PROC_BODY = ("Harvest procedure: promote accepted tasks into eval/corpus_real.json after the "
             "verifier passes; the new corpus entry always starts as split=tuning.")
# The noise procedure: long and plausible, and it grazes exactly one goal word ("accepted") at the
# end of an otherwise unrelated deploy/curator checklist. It never says "harvest", "corpus",
# "promote" or "eval", so it can only rank at the lexical tail.
NOISE_BODY = ("Curator limits: keep the per-run proposal budget small and never let pending "
              "proposals accumulate. The curator writes proposals under .agentkit/memory/proposals "
              "and a human applies them after review. Deploy notes: bump the release tag, rebuild "
              "the wheel, upload the artifact, update the dashboard, rotate the logs, archive the "
              "old build, check the metrics, file the incident, close the ticket, send the digest "
              "once the change is accepted.")
# Filler entries that genuinely rank for the goal; they push the noise procedure to the tail
# without being part of the assertion (the store has real neighbours, not a two-entry toy).
FILLER_BODY = ("An accepted task was promoted; the corpus harvest wrote eval/corpus_real.json "
               "entry {i}; split tuning.")


@pytest.fixture
def proj(tmp_path):
    """The pack seed plus the shape: an unrelated long procedure, an on-task procedure."""
    root = seed(tmp_path / "p")
    (root / "eval").mkdir()
    # the anchor the on-task procedure binds; memory.add refuses an anchor to an absent file
    (root / "eval" / "agate.py").write_text("def harvest():\n    pass\n", encoding="utf-8")
    ctx = Ctx(root=root, cwd=root)
    memory.add(ctx, "Curator limits", NOISE_BODY, "conventions", kind="procedure",
               mid="curator-limits-proc")
    memory.add(ctx, "Corpus harvest", PROC_BODY, "conventions", kind="procedure",
               mid="corpus-harvest-proc", anchors=["eval/agate.py"])
    for i in range(6):
        memory.add(ctx, f"Promoted task {i}", FILLER_BODY.format(i=i), "lessons", mid=f"promoted-{i}")
    d = root / ".agentkit" / "tasks" / "t8476"
    d.mkdir(parents=True)
    task = {"id": "t8476", "goal": GOAL, "checks": ["true"], "allow": ["eval/agate.py"],
            "base": "HEAD", "backend": "codex"}
    return root, d, task


def _build(root, d, task, cfg=None):
    return pack.build(root, cfg or {}, dict(task), "codex", root, d)


def _kept_ids(p, zone):
    return {k["id"] for k in p.manifest["kept"] if k["zone"] == zone}


# ---------------------------------------------------------------- gate on, gate off

def test_below_floor_procedure_is_dropped_even_though_the_zone_has_room(proj):
    """The 0.3.20 defect: the zone budget was open, so an unrelated procedure was admitted."""
    root, d, task = proj
    p = _build(root, d, task)
    assert "Deploy notes: bump the release tag" not in p.brief
    assert "curator-limits-proc" not in _kept_ids(p, "procedures")
    # the zone budget is genuinely open: the refused procedure would have fitted
    assert p.manifest["tokens"]["by_zone"].get("procedures", 0) < pack.DEFAULT_BUDGET["procedures"]


def test_the_on_task_procedure_stays(proj):
    """The floor is not a procedures diet: content recall ranks for the goal still arrives."""
    root, d, task = proj
    p = _build(root, d, task)
    assert PROC_BODY in p.brief
    assert "corpus-harvest-proc" in _kept_ids(p, "procedures")


def test_must_items_and_index_lines_are_exempt_whatever_their_score(proj):
    """Sabotage 3: with a floor above every score, the index lines (must=True) still render and a
    binding decision is untouched -- if the gate covered them, this build would lose the pointer."""
    root, d, task = proj
    memory.add(Ctx(root=root, cwd=root), "No vendor", "Hard constraint: never touch vendor/.",
               "decisions", pinned=True, mid="no-vendor")
    p = _build(root, d, task, {"pack": {"procedures_floor": 10.0, "decisions_tokens": 5}})
    assert "never touch vendor" in p.brief
    # both procedures are below 10.0, so both are indexed; the index lines must=True still render
    index = [k for k in p.manifest["kept"]
             if k["zone"] == "procedures" and k["id"].startswith("index:")]
    assert {k["id"] for k in index} >= {"index:corpus-harvest-proc", "index:curator-limits-proc"}
    assert all(k["must"] is True for k in index)
    assert "- curator-limits-proc:" in p.brief and "- corpus-harvest-proc:" in p.brief


# ---------------------------------------------------------------- the manifest records the gate

def test_refused_procedure_is_recorded_below_floor_with_its_score(proj):
    root, d, task = proj
    p = _build(root, d, task)
    row = next(r for r in p.manifest["dropped"] if r["id"] == "curator-limits-proc")
    assert row["reason"] == "below-floor"
    assert row["zone"] == "procedures"
    assert isinstance(row["score"], float) and 0.0 < row["score"] < pack.PROCEDURES_FLOOR
    entry = next(m for m in memory.load_all(Ctx(root=root, cwd=root))
                 if m["id"] == "curator-limits-proc")
    assert row["tokens"] == estimate(pack._entry_text(entry))
    assert p.manifest["procedures_floor"] == pack.PROCEDURES_FLOOR


def test_a_refused_procedure_still_leaves_its_l0_index_line(proj):
    """0.3.13's rule: dropped from the prompt is not invisible -- the model can still fetch it."""
    root, d, task = proj
    p = _build(root, d, task)
    index = [k for k in p.manifest["kept"] if k["id"] == "index:curator-limits-proc"]
    assert index and index[0]["must"] is True
    assert "- curator-limits-proc:" in p.brief


def test_the_default_floor_is_derived_from_the_recall_score_scale():
    """Same scale as ``memory_floor``: the recall fusion's smallest top-ranked single-arm score,
    1 / (RRF_K + 1), read from memory.py rather than copied to a new number."""
    assert pack.PROCEDURES_FLOOR == pytest.approx(1.0 / (memory.RRF_K + 1))
    assert pack.PROCEDURES_FLOOR == pytest.approx(pack.MEMORY_FLOOR)


def test_the_floor_is_a_config_knob(proj):
    assert pack.settings({"pack": {"procedures_floor": 0.5}})["procedures_floor"] == 0.5
    assert pack.settings({"pack": {"procedures_floor": 0}})["procedures_floor"] == 0.0
    assert pack.settings({})["procedures_floor"] == pack.PROCEDURES_FLOOR
    # a negative or non-number value falls back to the default rather than disabling the gate
    assert pack.settings({"pack": {"procedures_floor": -1}})["procedures_floor"] == pack.PROCEDURES_FLOOR
    assert pack.settings({"pack": {"procedures_floor": "nope"}})["procedures_floor"] == pack.PROCEDURES_FLOOR


# ---------------------------------------------------------------- sabotage: floor 0 admits noise

def test_floor_zero_admits_the_noise_and_proves_this_test_measures_the_gate(proj):
    """Sabotage 2: with the knob at 0 the same fixture admits the noise procedure again."""
    root, d, task = proj
    p = _build(root, d, task, {"pack": {"procedures_floor": 0}})
    assert "Deploy notes: bump the release tag" in p.brief
    assert "curator-limits-proc" in _kept_ids(p, "procedures")
    assert not any(r.get("reason") == "below-floor" and r.get("zone") == "procedures"
                   for r in p.manifest["dropped"])
    assert "procedures_floor" not in p.manifest


def test_a_higher_floor_refuses_more_but_never_the_index_line(proj):
    """The knob moves the gate in both directions: raising it refuses the on-task procedure too,
    while the index path is untouched."""
    root, d, task = proj
    p = _build(root, d, task, {"pack": {"procedures_floor": 0.5}})
    assert PROC_BODY not in p.brief and "Deploy notes" not in p.brief
    dropped = {r["id"] for r in p.manifest["dropped"] if r.get("reason") == "below-floor"}
    assert {"curator-limits-proc", "corpus-harvest-proc"} <= dropped
    assert "- corpus-harvest-proc:" in p.brief
