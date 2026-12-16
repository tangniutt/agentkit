# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Pack portability: the memory zone must never be silently empty off-host.

Evidence (manager pack audits 2026-12-15/16): the same task's pack is ~1077 tok with a ~535-tok
memory zone on the manager VM, and 446-764 tok with an EMPTY memory zone on InstaBox, which has
no local memory store. Box workers therefore got materially less scheduler context, silently.

The contract pinned below:
  * a missing/empty store is an explicit ``memory-store-absent`` dropped row in the manifest and
    ``pack.json`` exposes ``memory_zone_status`` as ok|absent|empty;
  * ``memory export`` / ``memory import`` move one JSON file of entries between hosts, and import
    is idempotent by entry id;
  * ``[pack] memory_snapshot`` lets an off-host pack read entries from that file.

On pristine 0.3.15 the manifest has no notice and no status, ``memory.export_snapshot`` does not
exist, and ``pack.settings`` has no ``memory_snapshot`` key, so these tests fail by construction.
"""
import json
import shutil
import sys
from pathlib import Path

import pytest

from agentkit import memory, pack
from agentkit.core import Ctx

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import seed  # noqa: E402

GOAL = "harvest the corpus: promote accepted tasks into eval/corpus_real.json"
HARVEST_BODY = ("Accepted tasks are promoted into eval/corpus_real.json after the verifier passes; "
                "new corpus entries always start as split=tuning.")


def _task(root: Path, d: Path, memory_pack=None) -> dict:
    return {"id": "tb07c7f", "goal": GOAL, "checks": ["true"], "allow": ["eval/agate.py"],
            "base": "HEAD", "backend": "codex",
            **({"memory_pack": memory_pack} if memory_pack else {})}


def _build(root, d, task, cfg=None):
    return pack.build(root, cfg or {}, dict(task), "codex", root, d)


def _seed(tmp_path) -> Path:
    """The pack seed WITHOUT its local memory store: the off-host shape."""
    root = seed(tmp_path / "p")
    shutil.rmtree(root / ".agentkit" / "memory", ignore_errors=True)
    (root / "eval").mkdir()
    (root / "eval" / "agate.py").write_text("def harvest():\n    pass\n", encoding="utf-8")
    return root


def _task_dir(root: Path) -> Path:
    d = root / ".agentkit" / "tasks" / "tb07c7f"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------- absent / empty store


def test_absent_store_is_recorded_instead_of_silently_omitting_the_zone(tmp_path):
    """The InstaBox defect: no local memory store, so the zone vanished without a trace."""
    root = _seed(tmp_path)
    assert not (root / ".agentkit" / "memory").exists()
    p = _build(root, _task_dir(root), _task(root, _task_dir(root)))
    assert p.manifest["memory_zone_status"] == "absent"
    row = next(r for r in p.manifest["dropped"] if r.get("reason") == "memory-store-absent")
    assert row["zone"] == "memory"
    # the manifest is what pack.json writes, so the status is visible there too
    assert json.loads(json.dumps(p.manifest))["memory_zone_status"] == "absent"


def test_empty_store_is_absent_status_empty(tmp_path):
    root = _seed(tmp_path)
    (root / ".agentkit" / "memory").mkdir(parents=True)
    p = _build(root, _task_dir(root), _task(root, _task_dir(root)))
    assert p.manifest["memory_zone_status"] == "empty"
    assert any(r.get("reason") == "memory-store-absent" for r in p.manifest["dropped"])


def test_populated_store_reports_ok(tmp_path):
    root = _seed(tmp_path)
    memory.add(Ctx(root=root, cwd=root), "Corpus harvest", HARVEST_BODY, "lessons",
               mid="corpus-harvest", anchors=["eval/agate.py"])
    p = _build(root, _task_dir(root), _task(root, _task_dir(root)))
    assert p.manifest["memory_zone_status"] == "ok"
    assert not any(r.get("reason") == "memory-store-absent" for r in p.manifest["dropped"])


# ---------------------------------------------------------------- snapshot round-trip


def test_snapshot_round_trip_is_idempotent_by_id(tmp_path):
    src = _seed(tmp_path / "src")
    ctx = Ctx(root=src, cwd=src)
    memory.add(ctx, "Corpus harvest", HARVEST_BODY, "lessons", mid="corpus-harvest",
               anchors=["eval/agate.py"])
    memory.add(ctx, "Repo style", "Small functions, no globals.", "conventions", pinned=True,
               mid="owner-style")
    out = tmp_path / "memory.json"
    data = memory.export_snapshot(ctx, str(out))
    assert data["entries"] and out.is_file()
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert {e["id"] for e in doc["entries"]} == {"corpus-harvest", "owner-style"}

    dst = tmp_path / "dst"
    dst.mkdir()
    dctx = Ctx(root=dst, cwd=dst)
    first = memory.import_snapshot(dctx, str(out))
    assert sorted(first["added"]) == ["corpus-harvest", "owner-style"]
    got = {m["id"]: m for m in memory.load_all(dctx)}
    assert got["corpus-harvest"]["body"].rstrip() == HARVEST_BODY
    assert got["owner-style"]["pinned"] is True

    # a second import is a no-op: entries are keyed by id, never duplicated or rewritten
    second = memory.import_snapshot(dctx, str(out))
    assert second["added"] == [] and second["skipped"] == 2
    assert len(memory.load_all(dctx)) == 2


def test_import_keeps_the_local_entry_unless_theirs(tmp_path):
    """Return merge (0.3.28): a same-id different-content entry is a conflict; local wins by default."""
    src = _seed(tmp_path / "src")
    ctx = Ctx(root=src, cwd=src)
    memory.add(ctx, "Corpus harvest", HARVEST_BODY, "lessons", mid="corpus-harvest",
               anchors=["eval/agate.py"])
    out = tmp_path / "memory.json"
    memory.export_snapshot(ctx, str(out))
    dst = tmp_path / "dst"
    dst.mkdir()
    dctx = Ctx(root=dst, cwd=dst)
    (dst / "eval").mkdir()
    (dst / "eval" / "agate.py").write_text("def harvest():\n    pass\n", encoding="utf-8")
    memory.add(dctx, "Corpus harvest", "old body", "lessons", mid="corpus-harvest",
               anchors=["eval/agate.py"])
    r = memory.import_snapshot(dctx, str(out))
    assert r["conflicts"] == ["corpus-harvest"]
    assert memory.get(dctx, "corpus-harvest")["body"].rstrip() == "old body"
    r2 = memory.import_snapshot(dctx, str(out), theirs=True)
    assert r2["replaced"] == ["corpus-harvest"]
    assert memory.get(dctx, "corpus-harvest")["body"].rstrip() == HARVEST_BODY


# ---------------------------------------------------------------- pack reads the snapshot


def test_pack_with_snapshot_includes_memory_items(tmp_path):
    """An off-host pack seeded from the snapshot gets the same memory entries the manager has."""
    root = _seed(tmp_path)
    snap = tmp_path / "memory.json"
    snap.write_text(json.dumps({"version": 1, "entries": [{
        "id": "corpus-harvest", "title": "Corpus harvest", "category": "lessons",
        "pinned": True, "related": [], "anchors": [{"path": "eval/agate.py", "hash": "0" * 16}],
        "source": "host", "created": "2026-12-15T00:00:00", "updated": "2026-12-15T00:00:00",
        "body": HARVEST_BODY,
    }]}), encoding="utf-8")
    cfg = {"pack": {"memory_snapshot": str(snap)}}
    p = _build(root, _task_dir(root), _task(root, _task_dir(root), ["corpus-harvest"]), cfg)
    assert p.manifest["memory_zone_status"] == "ok"
    assert p.manifest["memory_snapshot"] == str(snap)
    assert HARVEST_BODY in p.brief
    assert "corpus-harvest" in {k["id"] for k in p.manifest["kept"] if k["zone"] == "memory"}
    # reading the snapshot never fabricates a local store: the next pack must still see "absent"
    assert not (root / ".agentkit" / "memory").exists()


def test_pack_snapshot_config_is_a_settings_key(tmp_path):
    assert pack.settings({"pack": {"memory_snapshot": "/tmp/m.json"}})["memory_snapshot"] == "/tmp/m.json"
    assert pack.settings({})["memory_snapshot"] == ""


def test_a_missing_snapshot_file_is_still_absent_not_a_crash(tmp_path):
    root = _seed(tmp_path)
    cfg = {"pack": {"memory_snapshot": str(tmp_path / "nope.json")}}
    p = _build(root, _task_dir(root), _task(root, _task_dir(root)), cfg)
    assert p.manifest["memory_zone_status"] == "absent"
    assert any(r.get("reason") == "memory-store-absent" for r in p.manifest["dropped"])
