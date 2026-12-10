# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP4, part A: audit the existing must-inject path (C-22 decisions zone + project pages).

The contract says: audit first, add only what is genuinely missing. These tests therefore assert
the properties the contract names, against the code as it ships:

  (a) arrival    -- a hard constraint reaches the packed brief even when the decisions budget is
                    already exhausted by other content (anchor-forced decision + constraints /
                    rejected pages, which are built ``must=True``).
  (b) weight     -- must items are never degraded to a cheaper level (L2 -> L1 -> L0) and never
                    dropped, whatever non-must content does to the budget.
  (c) manifest   -- every must item that was kept is recorded as ``must: true``, and an item that
                    costs more than the zone budget is flagged ``over_budget``.

The audit conclusion lives next to the code too (see the note above ``_fill`` in pack.py).
"""
import sys
from pathlib import Path

import pytest

from agentkit import memory, pack
from agentkit.core import Ctx
from agentkit.tokens import estimate

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import TASK, seed  # noqa: E402


@pytest.fixture
def proj(tmp_path):
    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    return root, d


def _decision(root, mid, anchor, body, pinned=False):
    m = memory.add(Ctx(root=root, cwd=root), mid, body, "decisions", pinned=pinned, mid=mid)
    if anchor:
        m["anchors"] = [{"path": anchor}]
    m.pop("masked", None)
    memory._write(Ctx(root=root, cwd=root), m)
    return m


def _page(root, pid, body):
    memory.write_page(Ctx(root=root, cwd=root), pid, body, [])


def _flood(root, n=40):
    """Non-must decision entries only: no anchors, nothing any task's goal points at."""
    ctx = Ctx(root=root, cwd=root)
    for i in range(n):
        memory.add(ctx, f"Filler decision {i}", f"Filler decision {i}: unrelated background choice {i}.",
                   "decisions")


# ---------------------------------------------------------------- (a) arrival


def test_hard_constraints_arrive_even_when_the_decisions_budget_is_exhausted(proj):
    """(a) The anchor-forced decision AND both binding pages are in the prompt when the zone is full."""
    root, d = proj
    _flood(root)                                                  # exhaust the decisions zone first
    _decision(root, "no-float", "calc.py",
              "Rejected: float arithmetic for money. Use integers (cents).")
    _page(root, "constraints", "Hard constraint: never touch vendor/.")
    _page(root, "rejected", "Rejected: Django. Hard constraint: stay on the stdlib http.server.")
    # A budget far below what the three must items cost, so nothing can make them fit.
    p = pack.build(root, {"pack": {"decisions_tokens": 10}}, dict(TASK), "codex", root, d)

    assert "Rejected: float arithmetic for money. Use integers (cents)." in p.brief
    assert "never touch vendor/" in p.brief
    assert "stay on the stdlib http.server" in p.brief
    ids = {k["id"] for k in p.manifest["kept"] if k["zone"] == "decisions"}
    assert {"no-float", "page:constraints", "page:rejected"} <= ids


def test_pinned_decision_also_counts_as_must(proj):
    """(a) A pinned decision is must without an anchor (the second forced branch, pack.py:735)."""
    root, d = proj
    _flood(root)
    _decision(root, "pinned-rule", None, "Hard constraint: every public function needs a docstring.",
              pinned=True)
    p = pack.build(root, {"pack": {"decisions_tokens": 10}}, dict(TASK), "codex", root, d)
    assert "every public function needs a docstring" in p.brief
    assert "pinned-rule" in {k["id"] for k in p.manifest["kept"]}


def test_ranked_filler_cannot_evict_a_must_item(proj):
    """(a) Filler is ranked; must items already hold their place, so no score can push them out.

    Selection is what guarantees arrival, not render position: ``_fill`` reserves must items first
    and then re-sorts the survivors into source order, so a filler rendered before a must item is
    still a filler that only got the leftover budget."""
    root, d = proj
    _page(root, "constraints", "Hard constraint: never touch vendor/.")
    _decision(root, "zzz-anchor", "calc.py", "Hard constraint: add() must keep its signature.")
    _flood(root, 20)
    # A budget under what the must items cost: they survive, and no ranked filler can precede them.
    p = pack.build(root, {"pack": {"decisions_tokens": 5}}, dict(TASK), "codex", root, d)
    rows = [k for k in p.manifest["kept"] if k["zone"] == "decisions"]
    first_non_must = next((i for i, k in enumerate(rows) if not k["must"]), len(rows))
    assert all(k["must"] for k in rows[:first_non_must])
    assert not any(k["must"] for k in rows[first_non_must:])
    assert ("zzz-anchor", True) in [(k["id"], k["must"]) for k in rows]
    assert "never touch vendor/" in p.brief
    # Give the filler room and the binding items are still there, unbudgeted away.
    p2 = pack.build(root, {"pack": {"decisions_tokens": 80}}, dict(TASK), "codex", root, d)
    kept2 = {k["id"]: k for k in p2.manifest["kept"] if k["zone"] == "decisions"}
    assert kept2["zzz-anchor"]["must"] and kept2["page:constraints"]["must"]
    assert "never touch vendor/" in p2.brief and "keep its signature" in p2.brief
    # Filler only ever takes what is left, never more than the must items already used.
    must_tokens = sum(k["tokens"] for k in kept2.values() if k["must"])
    assert sum(k["tokens"] for k in kept2.values() if not k["must"]) <= 80 - must_tokens


# ---------------------------------------------------------------- (b) weight


def test_must_items_keep_level_l2_under_pressure(proj):
    """(b) No must item is ever degraded to a cheaper level; the full text is what survives."""
    root, d = proj
    _flood(root)
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    _page(root, "constraints", "Hard constraint: never touch vendor/.")
    p = pack.build(root, {"pack": {"decisions_tokens": 0}}, dict(TASK), "codex", root, d)
    rows = {k["id"]: k for k in p.manifest["kept"] if k["must"]}
    for mid in ("no-float", "page:constraints"):
        assert rows[mid]["level"] == "L2", mid
    # L1/L0 have distinct, shorter renderings; the L2 body must be the one in the brief.
    assert "Use integers (cents)." in p.brief


def test_empty_decisions_budget_keeps_every_must_item(proj):
    """(b) A zero budget cannot drop a must item: must fill happens before any budget check."""
    root, d = proj
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    p = pack.build(root, {"pack": {"decisions_tokens": 0}}, dict(TASK), "codex", root, d)
    row = next(k for k in p.manifest["kept"] if k["id"] == "no-float")
    assert row["must"] and row["over_budget"]
    assert "Use integers (cents)." in p.brief


def test_non_must_content_is_what_gets_dropped_when_the_zone_overflows(proj):
    """(b) Overflow removes non-must items, and only non-must items."""
    root, d = proj
    _flood(root)
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    _page(root, "constraints", "Hard constraint: never touch vendor/.")
    p = pack.build(root, {"pack": {"decisions_tokens": 20}}, dict(TASK), "codex", root, d)
    assert p.manifest["dropped"], "the flood must have produced drops at this budget"
    assert all(not r.get("must") for r in p.manifest["dropped"])
    must_ids = {k["id"] for k in p.manifest["kept"] if k["must"]}
    assert not must_ids & {r["id"] for r in p.manifest["dropped"]}


# ---------------------------------------------------------------- (c) manifest


def test_manifest_records_must_and_flags_over_budget(proj):
    """(c) Each kept must item is marked must:true; going over the zone budget is flagged, not refused."""
    root, d = proj
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    _page(root, "constraints", "Hard constraint: never touch vendor/.")
    p = pack.build(root, {"pack": {"decisions_tokens": 10}}, dict(TASK), "codex", root, d)
    rows = {k["id"]: k for k in p.manifest["kept"]}
    assert rows["no-float"]["must"] is True and rows["no-float"].get("over_budget") is True
    assert rows["page:constraints"]["must"] is True
    assert rows["page:constraints"].get("over_budget") is True
    # Non-must rows are explicitly false, never absent: absent would be ambiguous to a reader.
    assert all("must" in k for k in p.manifest["kept"])


def test_manifest_is_deterministic_with_must_items(proj):
    """(c) Rebuilding yields the same manifest, so a reader can trust the record."""
    root, d = proj
    _flood(root, 12)
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic. Use integers (cents).")
    a = pack.build(root, {}, dict(TASK), "codex", root, d)
    b = pack.build(root, {}, dict(TASK), "codex", root, d)
    assert a.brief == b.brief and a.manifest == b.manifest


def test_pack_disabled_manifest_has_no_must_rollup_and_no_brief_change(proj):
    """(c) The [pack] enabled=false path is untouched: same legacy brief, no new manifest blocks."""
    root, d = proj
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    off = {"pack": {"enabled": False}}
    p = pack.build(root, off, dict(TASK), "codex", root, d)
    assert p.brief == pack.legacy(root, off, dict(TASK), "codex", root, d)[0]
    assert "must_inject" not in p.manifest and "budget_must" not in p.manifest


# ---------------------------------------------------------------- the two additions (audit gaps)


def test_manifest_has_a_must_inject_rollup(proj):
    """Gap the audit found: no manifest-level marking. One roll-up answers "did everything arrive?"."""
    root, d = proj
    _flood(root, 12)
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    _page(root, "constraints", "Hard constraint: never touch vendor/.")
    p = pack.build(root, {"pack": {"decisions_tokens": 10}}, dict(TASK), "codex", root, d)
    m = p.manifest["must_inject"]
    assert {"items", "tokens", "zones", "over_budget"} <= set(m)
    assert {"no-float", "page:constraints"} <= set(m["items"])
    assert m["tokens"] == sum(k["tokens"] for k in p.manifest["kept"] if k["must"])
    assert m["zones"]["decisions"]["over_budget"] is True and m["over_budget"] is True


def test_must_inject_rollup_is_false_when_nothing_overflows(proj):
    root, d = proj
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    m = p.manifest["must_inject"]
    assert m["over_budget"] is False and "no-float" in m["items"]
    assert all(not z["over_budget"] for z in m["zones"].values())


def test_must_tokens_reserves_room_for_binding_items_before_filler(proj):
    """Gap the audit found: no explicit budget slot. ``[pack] must_tokens`` holds room for must items."""
    root, d = proj
    _decision(root, "hard", "calc.py", "Hard constraint: keep behavior. Do not change the public API.")
    _flood(root, 20)

    def filler(cfg):
        p = pack.build(root, cfg, dict(TASK), "codex", root, d)
        return sum(1 for k in p.manifest["kept"] if k["zone"] == "decisions" and not k["must"])

    base = {"pack": {"decisions_tokens": 120}}
    reserved = {"pack": {"decisions_tokens": 120, "must_tokens": 60}}
    assert filler(base) > filler(reserved)
    # the binding item is still present and whole, under either setting
    p = pack.build(root, reserved, dict(TASK), "codex", root, d)
    assert "keep behavior" in p.brief
    assert p.manifest["must_inject"]["reserve"] == 60


def test_must_tokens_is_recorded_and_never_a_cap(proj):
    """The slot is a reserve, not a refusal: a must item larger than the reserve still arrives."""
    root, d = proj
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    p = pack.build(root, {"pack": {"decisions_tokens": 10, "must_tokens": 1}}, dict(TASK), "codex", root, d)
    assert "Use integers (cents)." in p.brief
    assert p.manifest["must_inject"]["reserve"] == 1
    assert p.manifest["must_inject"]["over_budget"] is True


def test_must_tokens_validates_and_defaults(proj):
    root, d = proj
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    assert "reserve" not in p.manifest["must_inject"]          # unset: nothing to record
    assert pack.settings({"pack": {"must_tokens": 50}})["must_tokens"] == 50
    assert pack.settings({"pack": {"must_tokens": -1}})["must_tokens"] is None
    assert pack.settings({"pack": {"must_tokens": True}})["must_tokens"] is None
    # and it is a documented, validated config key
    from agentkit.config import config_problems
    assert config_problems({"pack": {"must_tokens": 50}}) == []
    assert config_problems({"pack": {"must_tokens": -1}})


def test_must_rollup_does_not_change_default_briefs(proj):
    """Default settings stay byte-identical: the additions are visible in the manifest, not the prompt."""
    root, d = proj
    _decision(root, "no-float", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    a = pack.build(root, {}, dict(TASK), "codex", root, d)
    b = pack.build(root, {"pack": {"must_tokens": 0}}, dict(TASK), "codex", root, d)
    assert a.brief == b.brief
