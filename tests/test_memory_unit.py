# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for task-based memory selection and the persistent FTS index."""
from agentkit import memory
from agentkit.core import Ctx


def _ctx(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    return Ctx(root=root, cwd=root)


def _seed(ctx):
    memory.add(ctx, "Watchdog stuck rounds", "The watchdog fires when a task sits in stuck rounds too long.",
               "lessons", mid="watchdog-lessons")
    memory.add(ctx, "Release checklist", "Run the accept tests and rebuild the manual before tagging.",
               "conventions", mid="release-checklist")
    memory.add(ctx, "Model pricing", "Cost per verified success for the cheap tier model.",
               "tools-models", mid="model-pricing")


def test_select_for_task_ranks_keyword_match(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    picked = memory.select_for_task(ctx, "watchdog stuck rounds")
    ids = [m["id"] for m in picked]
    assert ids and ids[0] == "watchdog-lessons"
    assert "release-checklist" not in ids
    assert "model-pricing" not in ids
    # full entry dicts, not ids
    assert picked[0]["title"] == "Watchdog stuck rounds"
    assert "body" in picked[0]


def test_select_for_task_category_filter(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    picked = memory.select_for_task(ctx, "watchdog release model", categories=["lessons"])
    assert [m["id"] for m in picked] == ["watchdog-lessons"]
    assert all(m["category"] == "lessons" for m in picked)


def test_fts_index_persists_and_refreshes(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx)
    index = ctx.state("memory") / "index.sqlite"
    assert memory._fts_search(ctx, memory.load_all(ctx), "watchdog") is not None
    first = index.stat().st_mtime_ns
    assert memory._fts_search(ctx, memory.load_all(ctx), "release") is not None
    assert index.stat().st_mtime_ns == first

    memory.add(ctx, "Sandbox escape", "Bubblewrap refused to start inside the task sandbox.",
               "lessons", mid="sandbox-escape")
    rows = memory._fts_search(ctx, memory.load_all(ctx), "bubblewrap")
    assert rows is not None
    assert any(mid == "sandbox-escape" for mid, _ in rows)


def test_pack_text_keeps_entries_whole_and_notes_omissions(tmp_path):
    ctx = _ctx(tmp_path)
    memory.add(ctx, "A", "x" * 100, "lessons", mid="alpha")
    memory.add(ctx, "B", "y" * 100, "lessons", mid="beta")
    pack = memory.pack_text(ctx, ["alpha", "beta"], budget_tokens=30)
    assert "## A (alpha)" in pack and "x" * 100 in pack
    assert "## B (beta)" not in pack and "yyy" not in pack
    assert "(1 more entries omitted by the pack budget)" in pack
    tiny = memory.pack_text(ctx, ["alpha", "beta"], budget_tokens=5)
    assert tiny == "(2 more entries omitted by the pack budget)"


def test_note_dispatch_counts_without_touching_updated(tmp_path):
    ctx = _ctx(tmp_path)
    m = memory.add(ctx, "Watchdog", "facts", "lessons", mid="watchdog")
    assert memory.note_dispatch(ctx, "watchdog") == 1
    assert memory.note_dispatch(ctx, "watchdog") == 2
    again = memory.get(ctx, "watchdog")
    assert again["dispatches"] == 2
    assert again["updated"] == m["updated"]
    assert again["body"].rstrip() == m["body"].rstrip()
