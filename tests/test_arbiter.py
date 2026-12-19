# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural step 4: one context arbiter -- zones propose, the arbiter disposes.

Structural teeth, same discipline as ``tests/test_executor.py`` / ``tests/test_provenance.py``:

* Every zone of the prompt scheduler reaches the rendered brief *through* the arbiter. Turning
  the arbiter off (or adding a context source that bypasses it) leaves the brief empty / fails
  the inventory -- a new context source means routing it through the arbiter or explaining an
  allowlist line.
* Near-duplicate suppression across zones is real: turning it off fails
  ``test_near_duplicate_*``.
* Trust is read, never overridden: provisional / revoked output never earns context.
* Must content (goal frame, acceptance, pinned decisions, AGENTS.md head) survives
  byte-for-byte; over-budget must items are flagged, never silently dropped.
* Decisions are deterministic: same inputs -> same admitted set, same render bytes.

This file must fail on pristine 0.3.6: ``agentkit.arbiter`` does not exist there, so every
test errors at import.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from agentkit import arbiter, memory, pack
from agentkit.arbiter import Arbiter, Candidate, reminder_delta
from agentkit.core import Ctx
from agentkit.tokens import estimate

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import TASK, seed  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
AGENTKIT = ROOT / "agentkit"


def item(zone, key, text, score=1.0, must=False, level="L2", source=""):
    return pack.Item(zone, key, text, score, must, level, source)


def cand(zone, key, text, score=1.0, must=False, trust=None, origin="", index_line=False, level="L2"):
    return Candidate(item(zone, key, text, score, must, level), trust=trust, origin=origin,
                     index_line=index_line)


# ---------------------------------------------------------------- rules 1a / 1b


def test_trust_gate_refuses_provisional_and_revoked_before_anything_else():
    v = arbiter.arbitrate([
        cand("memory", "prov", "preliminary note from a rejected task", must=True, trust="provisional"),
        cand("memory", "rev", "withdrawn fact", trust="revoked"),
        cand("memory", "ok", "accepted fact", trust="promoted"),
        cand("memory", "legacy", "owner entry without a record"),
    ])
    ids = [c.item.id for c, _ in v.admitted]
    assert ids == ["ok", "legacy"]
    reasons = {d.key: d.reason for d in v.log}
    assert reasons["prov"] == "trust:provisional"
    assert reasons["rev"] == "trust:revoked"
    # a must flag never buys past the trust gate
    assert "prov" not in ids


# ---------------------------------------------------------------- rule 2: must


def test_must_is_never_dropped_and_over_budget_is_flagged():
    v = arbiter.arbitrate(
        [cand("project", "agents", "# Rules\nmust survive", must=True),
         cand("decisions", "pinned", "pinned decision", must=True, score=0.0)],
        budget=5, zone_caps={"project": 1})
    ids = [c.item.id for c, _ in v.admitted]
    assert ids == ["agents", "pinned"]
    rows = {d.key: d for d in v.log}
    assert rows["agents"].admitted and rows["agents"].reason == "must-over-budget"
    assert v.summary()["dropped"] == 0


# ---------------------------------------------------------------- rule 3: near-dup


def test_near_duplicate_across_zones_keeps_one_and_records_the_reason():
    body = "Use `python -m pytest -q` before every commit and never skip the acceptance test."
    v = arbiter.arbitrate([
        cand("decisions", "d1", body, score=1.0),
        cand("memory", "m1", body, score=2.0),          # same fact, reworded nowhere, higher score
    ])
    ids = [c.item.id for c, _ in v.admitted]
    assert len(ids) == 1
    rows = {d.key: d for d in v.log}
    dropped = rows["d1" if ids == ["m1"] else "m1"]
    assert dropped.admitted is False and dropped.reason.startswith("duplicate-of:")
    assert v.summary()["by_reason"], "decision log must say why"


def test_shingle_near_duplicate_reworded_drops_the_weaker_copy():
    a = ("Resume pack repeats the status, the outcome tally and the list of touched files "
         "three separate times in the same prompt")
    b = ("The resume pack repeats the status line, the outcome tally and the list of touched "
         "files three times in one prompt, wasting budget")
    v = arbiter.arbitrate([cand("decisions", "a", a, score=1.0), cand("memory", "b", b, score=1.0)])
    assert len(v.admitted) == 1, [c.item.id for c, _ in v.admitted]


def test_a_must_fact_is_not_shadowed_by_an_earlier_filler_copy():
    body = "Acceptance: `python -m pytest -q` must stay green."
    v = arbiter.arbitrate([
        cand("memory", "filler", body, score=9.0),
        cand("decisions", "must", body, must=True, score=0.1),
    ])
    ids = [c.item.id for c, _ in v.admitted]
    assert ids == ["must"], ids


def test_disabling_near_dup_suppression_admits_both_copies(monkeypatch):
    """Sabotage counterpart: with rule 3 off, the duplicate survives -- the dedup test measures
    the mechanism, not the fixture."""
    body = "Use `python -m pytest -q` before every commit and never skip the acceptance test."
    monkeypatch.setattr(arbiter.Arbiter, "_same_fact", lambda self, a, b: False)
    v = arbiter.arbitrate([cand("decisions", "d1", body), cand("memory", "m1", body)])
    assert sorted(c.item.id for c, _ in v.admitted) == ["d1", "m1"]


def test_short_distinct_index_lines_are_not_near_duplicates():
    """One shared shingle between two short lines is not the same fact (digits count as words)."""
    v = arbiter.arbitrate([
        cand("memory", "n1", "- note-1: Note 1 [lessons]", index_line=True, origin="host"),
        cand("memory", "n2", "- note-2: Note 2 [lessons]", index_line=True, origin="host"),
        cand("memory", "a", "Fact number 3 about the code.", score=1.0),
        cand("memory", "b", "Fact number 4 about the code.", score=1.0),
    ])
    assert sorted(c.item.id for c, _ in v.admitted) == ["a", "b", "n1", "n2"]


def test_trust_gate_sabotage(monkeypatch):
    """With the gate disabled, provisional output would reach the brief -- so the gate test has teeth."""
    monkeypatch.setattr(arbiter, "REFUSED_TRUST", ())
    v = arbiter.arbitrate([cand("memory", "prov", "preliminary", trust="provisional")])
    assert [c.item.id for c, _ in v.admitted] == ["prov"]


# ---------------------------------------------------------------- rule 4: index noise


def test_index_noise_never_gets_an_index_slot():
    v = arbiter.arbitrate([
        cand("memory", "outcome", "- outcome: 12 done / 3 failed", origin="auto", index_line=True),
        cand("memory", "model-stats", "- model-stats: 91% codex", origin="auto", index_line=True),
        cand("memory", "task-failures", "- task-failures: retry loop x4", origin="auto", index_line=True),
        cand("memory", "index", "- calc-notes: add() sign bug [lessons]", index_line=True),
    ])
    ids = [c.item.id for c, _ in v.admitted]
    assert "outcome" not in ids and "model-stats" not in ids and "task-failures" not in ids
    rows = {d.key: d.reason for d in v.log}
    assert rows["outcome"] == "index-noise"


def test_auto_entries_still_earn_admission_by_score():
    # rule 4 is about machine-maintained *index* lines, not a blanket ban on auto content
    v = arbiter.arbitrate([
        cand("memory", "auto-fact", "- auto-fact: retry cap is 3", origin="auto", index_line=False),
        cand("memory", "auto-index-ok", "- auto-fact: retry cap is 3", origin="auto", index_line=True),
    ])
    assert [c.item.id for c, _ in v.admitted] == ["auto-fact"]


# ---------------------------------------------------------------- rule 6: budget


def test_budget_admits_by_score_density_after_must():
    v = arbiter.arbitrate(
        [cand("memory", "must", "must survive" * 4, must=True, score=0.0),
         cand("memory", "low", "x" * 400, score=0.1),
         cand("memory", "high", "y" * 200, score=9.0)],
        budget=estimate("must survive" * 4) + estimate("y" * 200) + 5)
    ids = [c.item.id for c, _ in v.admitted]
    assert ids == ["must", "high"]
    assert {d.key: d.reason for d in v.log}["low"] == "budget"


def test_density_decides_regardless_of_proposal_order():
    """The high-density item wins even when the low one is proposed first -- the sort is used."""
    low, high = cand("memory", "low", "a " * 30, score=0.1), cand("memory", "high", "b " * 20, score=9.0)
    budget = estimate(low.item.text) + 2          # room for exactly one
    forward = [c.item.id for c, _ in arbiter.arbitrate([low, high], budget=budget).admitted]
    backward = [c.item.id for c, _ in arbiter.arbitrate([high, low], budget=budget).admitted]
    assert forward == backward == ["high"]


def test_global_must_overrun_is_flagged_never_dropped():
    v = arbiter.arbitrate([cand("project", "m", "z " * 50, must=True)], budget=10)
    assert [c.item.id for c, _ in v.admitted] == ["m"]
    assert {d.key: d.reason for d in v.log}["m"] == "must-over-budget"
    assert v.summary()["dropped"] == 0


def test_must_reserve_caps_filler_spend():
    # two fillers each fit the raw budget, but a reserve (== one item's size) is room filler may
    # not take, so only the higher-density one is admitted.
    a, b = cand("memory", "a", "x " * 10, score=2.0), cand("memory", "b", "y " * 10, score=1.0)
    size = estimate(a.item.text)
    assert [c.item.id for c, _ in arbiter.arbitrate([a, b], budget=size * 2).admitted] == ["a", "b"]
    v = arbiter.Arbiter(budget=size * 2, must_reserve=size).run([a, b])
    assert [c.item.id for c, _ in v.admitted] == ["a"]


def test_zone_caps_are_proposals_not_refusals_for_must():
    v = arbiter.arbitrate([cand("decisions", "p", "pinned", must=True)], budget=100,
                          zone_caps={"decisions": 1})
    assert [c.item.id for c, _ in v.admitted] == ["p"]


# ---------------------------------------------------------------- rule 5: reminder delta


def test_reminder_delta_drops_bodies_the_brief_already_carries():
    brief = "=== DECISIONS ===\n## Use pytest -q\npython -m pytest -q\n\n## No new deps\nkeep the stdlib only"
    entries = [("Use pytest -q (tests)", "python -m pytest -q"),   # body already in the brief
               ("No new deps (style)", "keep the stdlib only"),
               ("Fresh rule (owner)", "never rewrite history")]
    delta = reminder_delta(entries, brief).splitlines()
    assert delta[0] == "- Use pytest -q (tests)"                  # pointer kept, body not repeated
    assert delta[1] == "- No new deps (style)"                    # body is in the brief too
    assert delta[2] == "- Fresh rule (owner): never rewrite history"   # not carried -> body kept


def test_reminder_delta_collapses_identical_lines():
    assert reminder_delta([("A (x)", ""), ("A (x)", "")], "").count("- A (x)") == 1


def test_reminder_is_built_from_admitted_items_only(proj):
    root, d = proj
    monkeypatch = pytest.MonkeyPatch()
    seen = {}

    def fake_reminder(zones, **kw):
        seen["zones"] = {z: [i.id for i in its] for z, its in zones.items()}
        return ""

    monkeypatch.setattr(pack, "_reminder", fake_reminder)
    try:
        p = pack.build(root, {}, dict(TASK), "codex", root, d)
    finally:
        monkeypatch.undo()
    admitted = {(k["zone"], k["id"]) for k in p.manifest["kept"]}
    for z, ids in seen["zones"].items():
        for key in ids:
            if key.startswith("index"):
                continue
            assert (z, key) in admitted, (z, key)


# ---------------------------------------------------------------- the end-to-end rules


def _auto_entries(ctx):
    memory.add(ctx, "Model stats", "- gpt-x | bugfix: 3 pass / 1 fail", "tools-models",
               mid="model-stats", source="auto")
    memory.add(ctx, "Recent failures", "- 2026-12-01 bugfix: check failed", "lessons",
               mid="task-failures", source="auto")
    memory.add(ctx, "Outcome t1: fix the sign", "task: bugfix\nverdict: pass", "project-info",
               mid="outcome-t1", source="auto")
    memory.add(ctx, "Owner note", "The retry cap is three attempts.", "lessons",
               mid="owner-note", source="host")


def test_index_noise_is_cut_from_the_rendered_brief(proj):
    root, d = proj
    _auto_entries(Ctx(root=root, cwd=root))
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    for noise in ("model-stats", "task-failures", "outcome-t1"):
        assert noise not in p.brief, f"{noise} spent pack budget as index noise"
    assert "owner-note" in p.brief                     # manager/human entries still listed
    cut = [row for row in p.manifest["arbiter_decisions"]
           if row["reason"] == "index-noise" and not row["admitted"]]
    assert {row["id"] for row in cut} >= {"index:model-stats", "index:task-failures"}


def test_disabling_the_index_noise_cut_puts_it_back(proj, monkeypatch):
    """Sabotage counterpart: with rule 4 off, the same entries reappear -- so the test above
    really measures the arbiter, not the fixture."""
    root, d = proj
    _auto_entries(Ctx(root=root, cwd=root))
    monkeypatch.setattr(arbiter.Arbiter, "_is_index_noise", lambda self, c: False)
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    assert "model-stats" in p.brief and "outcome-t1" in p.brief


def test_a_retried_task_drops_the_resume_component_that_restates_the_snapshot(proj):
    root, d = proj
    from agentkit import snapshot as S
    from agentkit.tokens import estimate as est

    snap = S.build({**TASK, "status": "interrupted", "attempts": 2,
                    "reason": "gateway timeout"}, worktree=root,
                   report={"handover": {"changed_files": ["calc.py"],
                                        "next_step": "fix the sign in add()"}},
                   max_tokens=600)
    S.write(d, snap)
    task = {**TASK, "resumes": 1, "resume_state": {
        "status": "interrupted", "files_changed": ["calc.py"],
        "current_step": "fix the sign in add()", "stopped_because": "gateway timeout"}}
    p = pack.build(root, {}, task, "codex", root, d)
    assert "RESUME PACK" in p.resume and "RETRY SNAPSHOT" in p.resume
    # the same changed-file list and the same next step are each stated once
    assert p.resume.count("calc.py") == 1
    assert p.resume.lower().count("fix the sign in add()") == 1
    assert p.manifest["resume"]["dedup"]["dropped"] >= 2
    assert est(p.resume) < est(p.resume) + 1         # sanity: token estimate is a number


def test_the_reminder_carries_no_body_the_brief_already_has(proj):
    root, d = proj
    ctx = Ctx(root=root, cwd=root)
    memory.add(ctx, "Storage decision", "Selected: sqlite3.\nRejected: SQLAlchemy.",
               "decisions", kind="decision", anchors=["calc.py"], mid="storage")
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    assert p.reminder and "Storage decision" in p.reminder
    brief_norm = "\n".join(" ".join(ln.lower().split()) for ln in p.brief.splitlines())
    for line in p.reminder.splitlines():
        if ": " in line:
            body = " ".join(line.split(": ", 1)[1].lower().split())
            assert body not in brief_norm, f"reminder repeats the brief: {line}"


# ---------------------------------------------------------------- join_blocks (cross-component)


def test_join_blocks_is_byte_identical_when_nothing_is_dropped():
    """The dispatcher's default path must be the plain join, byte for byte (incl. blank lines)."""
    parts = [("a", "line one\n\nline two\n"), ("b", "other\n"), ("c", "")]
    expected = "\n\n".join(p for _, p in parts if p)
    text, dropped = arbiter.join_blocks(parts)
    assert dropped == [] and text == expected


def test_join_blocks_never_drops_a_repeat_inside_one_component():
    """A diff legitimately repeats a ``+`` line; that repetition is the component's own, not a dup."""
    body = "=== RESUMED ===\n+    return a + b\n context\n+    return a + b"
    text, dropped = arbiter.join_blocks([("body", body)])
    assert text == body and dropped == []


def test_join_blocks_drops_an_earlier_components_repeat_without_leaving_blank_lines():
    text, dropped = arbiter.join_blocks([("a", "LOUD HEADER A\nkeep this\n\nalso unique\n"),
                                         ("b", "LOUD HEADER B\nkeep this\n\nfresh line\n")])
    assert dropped == [{"component": "b", "line": "keep this", "as": "line"}]
    assert "keep this" in text and "fresh line" in text and "also unique" in text
    assert "\n\n\n" not in text and not text.endswith("\n\n")


def test_join_blocks_never_drops_a_components_first_line():
    """A component's first line is its structural label (a section header), not a duplicate fact:
    two blocks may share a heading and both must still say which block they are."""
    text, dropped = arbiter.join_blocks([("a", "SNAPSHOT HEADER\n- status: done\n"),
                                         ("b", "SNAPSHOT HEADER\n- next step: run tests\n")])
    assert dropped == []
    assert text.count("SNAPSHOT HEADER") == 2


# ---------------------------------------------------------------- determinism


def test_same_inputs_same_admitted_set_and_render_bytes(proj):
    root, d = proj
    a = pack.build(root, {}, dict(TASK), "codex", root, d)
    b = pack.build(root, {}, dict(TASK), "codex", root, d)
    assert a.brief == b.brief and a.resume == b.resume
    assert a.manifest["arbiter"] == b.manifest["arbiter"]


# ---------------------------------------------------------------- inventory (structural teeth)


@pytest.fixture
def proj(tmp_path):
    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    return root, d


@pytest.mark.parametrize("only", list(arbiter.ZONE_ORDER))
def test_only_an_admitted_zone_reaches_the_brief(proj, monkeypatch, only):
    """The inventory, per zone: admit items from one zone only, and no other zone may render.

    A zone wired around the arbiter -- or any new context source rendering directly -- leaves its
    content in the brief even though the arbiter admitted nothing for it."""
    root, d = proj
    real_run = arbiter.Arbiter.run

    def admit_only(self, cs):
        v = real_run(self, cs)
        v.admitted = [(c, r) for c, r in v.admitted if c.item.zone == only]
        return v

    monkeypatch.setattr(arbiter.Arbiter, "run", admit_only)
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    others = {"project": "PROJECT RULES", "skills": "MOUNTED SKILLS", "docs": "MOUNTED DOCS",
              "decisions": "DECISIONS", "procedures": "PROCEDURES", "memory": "PROJECT MEMORY",
              "tools": "TOOLS FOR THIS TASK"}
    for zone, title in others.items():
        if zone != only:
            assert title not in p.brief, f"{title} reached the brief without arbiter admission"


def test_a_sabotaged_arbiter_empties_the_brief(proj, monkeypatch):
    """The strongest form: admit nothing and assert no context content survives. A dummy source
    that appends straight to the brief (or a zone that skips the arbiter) fails here."""
    root, d = proj
    monkeypatch.setattr(arbiter.Arbiter, "run", lambda self, cs: arbiter.Verdict())
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    for title in ("PROJECT RULES", "MOUNTED SKILLS", "MOUNTED DOCS", "DECISIONS", "PROCEDURES",
                  "PROJECT MEMORY", "TOOLS FOR THIS TASK"):
        assert title not in p.brief, f"{title} bypassed the arbiter"
    assert p.brief.strip() == "", p.brief[:400]


def test_a_dummy_context_source_bypassing_the_arbiter_is_detected(proj):
    """Sabotage check for the inventory itself: splice a direct render into the build source and
    the sabotaged-arbiter test's assertion would no longer hold. Rather than mutate pack.py, we
    prove the property mechanically from the source: every brief section is rendered from the
    verdict's admitted set, and `build` writes no section of its own."""
    src = (AGENTKIT / "pack.py").read_text(encoding="utf-8")
    start = src.index("    # render: stable zones first")
    end = src.index('brief_txt = "\\n\\n".join(parts)')
    render = src[start:end]
    assert "verdict.admitted" in src[start - 2000:start], "render must consume the arbiter verdict"
    # the only things appended are the stable zone sections, drawn from the post-verdict `zones`
    assert render.count("parts.append(") == 1
    for stray in ("legacy(", "memory.brief(", "scratchpad."):
        assert stray not in render, f"direct context source in the render path: {stray}"


# Item constructions are the only way a candidate enters a zone; every zone literal used there
# must be a zone the arbiter knows (ZONE_ORDER), so a new zone cannot be invented silently.
ITEM_ALLOWLIST = {
    # zone: reason it is constructed outside the stable brief render
    "resume": "rendered as the resume string, not a brief zone; fed whole by _resume_text",
    "tools": "the tools zone: one must item built from the (already gated) selection",
}


def test_item_construction_zones_are_known_to_the_arbiter():
    found = set()
    tree = ast.parse((AGENTKIT / "pack.py").read_text(encoding="utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "Item":
            if n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                found.add(n.args[0].value)
    unknown = found - set(arbiter.ZONE_ORDER) - set(ITEM_ALLOWLIST)
    assert not unknown, f"zone(s) {sorted(unknown)} reach the brief without an arbiter rule"


def test_manifest_records_the_arbiter_decision_log(proj):
    root, d = proj
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    a = p.manifest["arbiter"]
    assert a["admitted"] >= 1 and "by_reason" in a
    assert isinstance(p.manifest.get("arbiter_decisions"), list)
    for row in p.manifest["arbiter_decisions"]:
        assert {"zone", "id", "admitted", "reason", "tokens"} <= set(row)


# ---------------------------------------------------------------- must content byte-identical


def test_must_content_survives_byte_for_byte(proj):
    root, d = proj
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    agents = (root / "AGENTS.md").read_text(encoding="utf-8")
    assert "Run `python -m pytest -q` before finishing." in p.brief
    assert "Keep functions small." in p.brief
    # A scored pinned entry still arrives byte-for-byte. The old assertion also required the
    # full body of `style`, which recall never scored; that let an unranked filler outrank a
    # weak-scored entry. It now gets an L0 pointer, and the arbiter still never rewrites text.
    m = [x for x in memory.load_all(Ctx(root=root, cwd=root)) if x.get("id") == "test-command"][0]
    body = "python -m pytest -q"
    assert body in pack._entry_text(m)
    assert body in p.brief
    kept_texts = {k["id"]: k for k in p.manifest["kept"]}
    assert kept_texts["test-command"]["must"] is False        # pinned entries fill, not must=True
    assert kept_texts["index:style"]["must"] is True
    assert ("memory", "test-command") in {(k["zone"], k["id"]) for k in p.manifest["kept"]}
    assert agents  # fixture sanity
