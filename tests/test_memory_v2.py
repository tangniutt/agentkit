# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 P2: v2 fields, write-time merge, used/helped attribution from pack.json, three-way RRF recall."""
import json
import time

import pytest

from agentkit import memory, pack, tasks
from agentkit.core import AKError, Ctx


@pytest.fixture
def ctx(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "db.py").write_text("def connect():\n    return 1\n")
    (tmp_path / "src" / "web.py").write_text("def serve():\n    return 2\n")
    return Ctx(root=tmp_path, cwd=tmp_path)


BODY = "Run the database migrations with alembic upgrade head before the integration tests start"


def test_old_files_round_trip_without_new_fields(ctx):
    m = memory.add(ctx, "plain", "nothing new", "lessons", mid="plain")
    text = (ctx.root / ".agentkit" / "memory" / "plain.md").read_text()
    assert "kind:" not in text and "used:" not in text
    memory.update_entry(ctx, "plain", body="still plain")
    assert memory.get(ctx, "plain")["body"].strip() == "still plain" and m["id"] == "plain"


def test_kind_fills_l0_l1_and_decision_needs_an_anchor(ctx):
    m = memory.add(ctx, "DB access goes through connect()", "Use connect().\nNever open sockets directly.\nPool size 4.",
                   "conventions", kind="fact")
    assert m["abstract"] == "DB access goes through connect()" and m["overview"].startswith("Use connect().")
    with pytest.raises(AKError) as e:
        memory.add(ctx, "no ORM", "Rejected: SQLAlchemy", "decisions", kind="decision")
    assert e.value.code == "AK-USAGE"
    d = memory.add(ctx, "no ORM", "Selected: raw SQL. Rejected: SQLAlchemy (too heavy). Hard constraint: sqlite3 only.",
                   "decisions", kind="decision", anchors=["src/db.py"])
    assert d["kind"] == "decision" and d["anchors"][0]["path"] == "src/db.py"


def test_near_duplicate_with_same_kind_and_anchor_merges(ctx):
    a = memory.add(ctx, "Migrations before tests", BODY, "conventions", anchors=["src/db.py"], evidence_task="t1")
    b = memory.add(ctx, "Migrations before tests run", BODY + " always", "conventions", anchors=["src/db.py"],
                   evidence_task="t2")
    assert b["merged_into"] == a["id"] and b["similarity"] >= 0.8
    assert len([p for p in (ctx.root / ".agentkit" / "memory").glob("*.md")]) == 1
    assert memory.get(ctx, a["id"])["evidence"] == ["t1", "t2"]


def test_near_duplicate_without_shared_anchor_only_proposes(ctx):
    a = memory.add(ctx, "Migrations before tests", BODY, "conventions", anchors=["src/db.py"])
    b = memory.add(ctx, "Migrations before tests run", BODY + " always", "conventions", anchors=["src/web.py"])
    assert "merged_into" not in b and b["merge"]["similar_to"] == a["id"]
    prop = json.loads((ctx.root / b["merge"]["proposal"]).read_text())
    assert prop["source"] == "write-time-merge" and {x["op"] for x in prop["actions"]} == {"update", "delete"}
    assert memory.get(ctx, a["id"])["body"].strip() == BODY          # the existing entry is untouched


def test_medium_similarity_proposes_low_similarity_is_silent(ctx):
    memory.add(ctx, "Migrations before tests", BODY, "conventions")
    mid = memory.add(ctx, "Database migrations", "Run the database migrations with alembic upgrade head before deploying",
                     "conventions")
    assert mid.get("merge") and 0.5 <= mid["merge"]["similarity"] < 0.8
    low = memory.add(ctx, "Logging", "Use the logging module, never print", "conventions")
    assert "merge" not in low and "merged_into" not in low


def test_no_merge_flag_and_explicit_ids_skip_merging(ctx):
    memory.add(ctx, "Migrations before tests", BODY, "conventions", anchors=["src/db.py"])
    b = memory.add(ctx, "Migrations before tests run", BODY, "conventions", anchors=["src/db.py"], merge=False)
    c = memory.add(ctx, "x", BODY, "conventions", anchors=["src/db.py"], mid="explicit")
    assert "merged_into" not in b and "merged_into" not in c


def test_used_and_helped_come_from_the_manifest_and_the_verdict(ctx):
    memory.add(ctx, "a", "alpha", "lessons", mid="a")
    memory.add(ctx, "b", "beta", "lessons", mid="b")
    d = ctx.root / ".agentkit" / "tasks" / "t1a2b3c"
    d.mkdir(parents=True)
    pack.write_manifest(d, {"enabled": True, "kept": [{"zone": "memory", "id": "a"}, {"zone": "memory", "id": "index"}]})
    t = {"id": "t1a2b3c", "status": "done", "verdict": "pass", "claim": "USED_MEMORY: b"}
    tasks._attribute_memory(ctx.root, ctx, t, {"verdict": "pass"})
    a, b = memory.get(ctx, "a"), memory.get(ctx, "b")
    assert (a["used"], a["helped"], a["evidence"]) == (1, 1, ["t1a2b3c"])
    assert b.get("used") is None                    # the worker's claim is ignored when a manifest exists
    (d / "pack.json").unlink()
    tasks._attribute_memory(ctx.root, ctx, {**t, "verdict": "fail", "status": "done"}, {"verdict": "fail"})
    b = memory.get(ctx, "b")
    assert (b["used"], b.get("helped")) == (1, None)  # fallback: USED_MEMORY line; failed -> no help


def test_parse_used_line():
    assert memory.parse_used_line("done\nUSED_MEMORY: a, b-2 ,a\n") == ["a", "b-2"]
    assert memory.parse_used_line("no line") == []


def test_rrf_puts_anchor_hits_ahead_of_unrelated_text_matches(ctx):
    for i in range(4):
        memory.add(ctx, f"retry note {i}", "retry retry retry backoff retry policy for web handlers", "lessons",
                   mid=f"noise{i}")
    memory.add(ctx, "db pool size", "retry once on connect failure", "lessons", mid="db", anchors=["src/db.py"])
    got = [m["id"] for m in memory.select_for_task(ctx, "add retry to connect() in src/db.py", limit=3)]
    assert got[0] == "db"


def test_superseded_entries_are_never_recalled_or_packed(ctx):
    memory.add(ctx, "old way", "use retry library", "lessons", mid="old")
    m = memory.get(ctx, "old")
    m["superseded_by"] = "new"
    memory._write(ctx, m)
    assert not memory.select_for_task(ctx, "retry library")
    d = ctx.root / ".agentkit" / "tasks" / "t1"
    d.mkdir(parents=True)
    p = pack.build(ctx.root, {}, {"id": "t1", "goal": "retry", "memory_pack": ["old"]}, "codex", ctx.root, d)
    assert "use retry library" not in p.brief


def test_weak_observation_is_listed_not_injected(ctx):
    memory.add(ctx, "big conclusion", "everything is slow because of X", "lessons", mid="obs", kind="observation",
               evidence_task="t1")
    d = ctx.root / ".agentkit" / "tasks" / "t2"
    d.mkdir(parents=True)
    p = pack.build(ctx.root, {}, {"id": "t2", "goal": "speed", "memory_pack": ["obs"]}, "codex", ctx.root, d)
    assert "everything is slow because of X" not in p.brief and "observation ×1" in p.brief


def test_pin_suggestion_uses_evidence_for_v2_entries(ctx):
    memory.add(ctx, "v2", "body", "lessons", mid="v2", kind="fact", evidence_task="t1")
    for _ in range(4):
        assert tasks._record_memory_dispatches(ctx, ["v2"]) == []
    m = memory.get(ctx, "v2")
    m["evidence"] = ["t1", "t2", "t3"]
    memory._write(ctx, m)
    assert tasks._record_memory_dispatches(ctx, ["v2"]) == ["v2"]
    _ = time
