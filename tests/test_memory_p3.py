# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 P3: project pages, procedure memory, mid-task reminders (append-only)."""
import hashlib
import json

import pytest

from agentkit import curator, memory, pack, tasks
from agentkit.core import Ctx
from agentkit.tokens import estimate
from agentkit.worker import reminder_due


@pytest.fixture
def ctx(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "db.py").write_text("x = 1\n")
    c = Ctx(root=tmp_path, cwd=tmp_path)
    memory.add(c, "Storage decision", "Selected: sqlite3.\nRejected: SQLAlchemy (too heavy).\nHard constraint: stdlib only.",
               "decisions", kind="decision", anchors=["db.py"], mid="storage")
    memory.add(c, "Test command", "python -m pytest -q", "project-info", mid="tests")
    memory.add(c, "Layout", "The CLI lives in cli.py and dispatches to one module per command group.", "project-info",
               mid="layout")
    return c


def test_pages_proposal_cites_sources_and_respects_the_cap(ctx):
    out = curator.propose_pages(ctx)
    assert out["requires_apply"] and not memory.load_pages(ctx)          # proposal only
    doc = json.loads((ctx.root / out["proposal"]).read_text())
    pages = {p["id"]: p for p in doc["pages"]}
    assert "Rejected: SQLAlchemy (too heavy). (storage)" in pages["rejected"]["body"]
    assert "Hard constraint: stdlib only. (storage)" in pages["constraints"]["body"]
    assert "python -m pytest -q (tests)" in pages["verification"]["body"]
    assert all(estimate(p["body"]) <= memory.PAGE_TOKENS + 10 for p in pages.values())
    res = curator.apply_proposal(ctx, out["proposal"])
    assert set(res["pages"]) >= {"constraints", "rejected", "verification"}
    assert {p["id"] for p in memory.load_pages(ctx)} >= {"constraints", "rejected"}


def test_constraint_and_rejected_pages_are_binding_in_the_pack(ctx):
    curator.apply_proposal(ctx, curator.propose_pages(ctx)["proposal"])
    d = ctx.root / ".agentkit" / "tasks" / "t1"
    d.mkdir(parents=True)
    p = pack.build(ctx.root, {"pack": {"decisions_tokens": 5}}, {"id": "t1", "goal": "speed up web.py"}, "codex",
                   ctx.root, d)
    assert "## page: rejected" in p.brief and "## page: constraints" in p.brief
    rows = {k["id"]: k for k in p.manifest["kept"]}
    assert rows["page:rejected"]["must"] and rows["page:constraints"]["must"]


def test_procedure_enters_only_for_matching_task_types(ctx):
    memory.add(ctx, "Fixing a failing test", "1. run the test\n2. read the traceback\n3. fix the code, not the test",
               "lessons", kind="procedure", applies_to=["bugfix"], mid="proc-bugfix")
    d = ctx.root / ".agentkit" / "tasks" / "t2"
    d.mkdir(parents=True)
    hit = pack.build(ctx.root, {}, {"id": "t2", "goal": "x", "type": "bugfix"}, "codex", ctx.root, d)
    miss = pack.build(ctx.root, {}, {"id": "t2", "goal": "x", "type": "docs"}, "codex", ctx.root, d)
    assert "PROCEDURES" in hit.brief and "fix the code, not the test" in hit.brief
    assert "fix the code, not the test" not in miss.brief


def test_curator_procedure_proposal_round_trips(ctx):
    path = ctx.root / ".agentkit" / "curator" / "proposals" / "p.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"actions": [{"op": "add", "id": "proc-release", "category": "conventions",
                                             "title": "Release steps", "body": "1. bump\n2. tag\n3. agentkit release",
                                             "kind": "procedure", "applies_to": ["release"]}]}))
    curator.apply_proposal(ctx, str(path))
    m = memory.get(ctx, "proc-release")
    assert m["kind"] == "procedure" and m["applies_to"] == ["release"]


def test_reminder_schedule():
    due = [n for n in range(1, 32) if reminder_due(n)]
    assert due == [6, 11, 16, 21, 26, 31]
    assert [n for n in range(1, 12) if reminder_due(n, [3])] == [3, 8]


def test_reminder_text_is_small_and_lists_decisions(ctx):
    d = ctx.root / ".agentkit" / "tasks" / "t3"
    d.mkdir(parents=True)
    p = pack.build(ctx.root, {}, {"id": "t3", "goal": "change db.py", "allow": ["db.py"]}, "builtin", ctx.root, d)
    assert p.reminder and "Storage decision" in p.reminder and estimate(p.reminder) <= pack.REMINDER_TOKENS


def test_reminder_is_append_only_in_the_worker_loop():
    """The worker adds the reminder as a new user message; the system prefix is never rewritten."""
    import inspect

    from agentkit import worker

    src = inspect.getsource(worker.Worker.run)
    i = src.index("reminder_due(")
    block = src[i:i + 400]
    assert 'self._add({"role": "user"' in block and "self.messages[0]" not in block
    prefix = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
    before = hashlib.sha256(json.dumps(prefix).encode()).hexdigest()
    prefix.append({"role": "user", "content": "Reminder"})
    assert hashlib.sha256(json.dumps(prefix[:2]).encode()).hexdigest() == before


def test_page_refresh_is_queued_every_ten_passes(ctx):
    for i in range(10):
        tasks._maybe_queue_page_refresh(ctx.root, ctx, {"id": f"t{i}", "status": "done", "verdict": "pass"}, {})
    q = ctx.root / ".agentkit" / "curator" / "queue" / "refresh-pages.json"
    assert json.loads(q.read_text())["next"] == "agentkit memory curate --pages"


def test_show_page_via_cli(ak, repo):
    c = Ctx(root=repo, cwd=repo)
    memory.write_page(c, "constraints", "# constraints\n- stdlib only (storage)", ["storage"])
    r = ak("memory", "show", "page:constraints")
    assert r["ok"] and "stdlib only" in r["data"]["body"]
    assert not ak("memory", "show", "page:nope")["ok"]
