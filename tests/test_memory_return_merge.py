# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Memory snapshot return-merge (box -> local).

Forward sync (manager -> box) exists; the return path did not. 0.3.16 import is keyed by id and
rewrites any changed entry in place, so a box copy of an entry silently wins over the manager's
version. The contract pinned here:

  * import reports conflicts: same id, different content -> listed, local kept by default;
  * ``--theirs`` flips that and overwrites the local copy;
  * new ids are added, identical entries are skipped;
  * the JSON result carries counts plus the conflicting ids.

On a pristine 0.3.28 import has no ``conflicts`` key and silently overwrites, so this fails.
"""
import json

from agentkit import memory
from agentkit.cli import run_cli
from agentkit.core import Ctx

BODY_A = "Accepted tasks are promoted into eval/corpus_real.json after the verifier passes."
BODY_B = "Small functions, no globals."
BODY_BOX = "Small functions, no globals. Ask before touching the CLI."


def _ctx(root):
    return Ctx(root=root, cwd=root)


def _seed_a(tmp_path):
    root = tmp_path / "a"
    root.mkdir()
    ctx = _ctx(root)
    memory.add(ctx, "Corpus harvest", BODY_A, "lessons", mid="corpus-harvest")
    memory.add(ctx, "Repo style", BODY_B, "conventions", mid="owner-style")
    return root, ctx


def _seed_b(ctx_b, snap):
    memory.import_snapshot(ctx_b, str(snap))


def test_round_trip_reports_conflict_and_keeps_local(tmp_path):
    root_a, ctx_a = _seed_a(tmp_path)
    snap_a = tmp_path / "a.json"
    memory.export_snapshot(ctx_a, str(snap_a))

    root_b = tmp_path / "b"
    root_b.mkdir()
    ctx_b = _ctx(root_b)
    _seed_b(ctx_b, snap_a)
    # box side: one entry edited, one entry new
    memory.add(ctx_b, "Repo style", BODY_BOX, "conventions", mid="owner-style")
    memory.add(ctx_b, "Box lesson", "Boxes run without a local memory store.", "lessons", mid="box-lesson")
    snap_b = tmp_path / "b.json"
    memory.export_snapshot(ctx_b, str(snap_b))

    r = memory.import_snapshot(ctx_a, str(snap_b))
    assert r["added"] == ["box-lesson"]
    assert r["conflicts"] == ["owner-style"]
    assert r["counts"]["added"] == 1 and r["counts"]["conflicts"] == 1
    # local wins by default
    assert memory.get(ctx_a, "owner-style")["body"].rstrip() == BODY_B
    assert memory.get(ctx_a, "box-lesson")["body"].rstrip() == "Boxes run without a local memory store."
    # a second import is a no-op again: identical entries are skipped
    r2 = memory.import_snapshot(ctx_a, str(snap_b))
    assert r2["added"] == [] and r2["skipped"] == 2
    assert json.loads(json.dumps(r))["conflicts"] == ["owner-style"]


def test_theirs_overwrites_the_local_copy(tmp_path):
    root_a, ctx_a = _seed_a(tmp_path)
    snap_a = tmp_path / "a.json"
    memory.export_snapshot(ctx_a, str(snap_a))
    root_b = tmp_path / "b"
    root_b.mkdir()
    ctx_b = _ctx(root_b)
    _seed_b(ctx_b, snap_a)
    memory.add(ctx_b, "Repo style", BODY_BOX, "conventions", mid="owner-style")
    snap_b = tmp_path / "b.json"
    memory.export_snapshot(ctx_b, str(snap_b))

    r = memory.import_snapshot(ctx_a, str(snap_b), theirs=True)
    assert r["replaced"] == ["owner-style"] and r["conflicts"] == []
    assert memory.get(ctx_a, "owner-style")["body"].rstrip() == BODY_BOX
    assert memory.get(ctx_a, "corpus-harvest")["body"].rstrip() == BODY_A


def test_cli_import_json_carries_counts_and_conflicts(tmp_path):
    root_a, ctx_a = _seed_a(tmp_path)
    snap_a = tmp_path / "a.json"
    memory.export_snapshot(ctx_a, str(snap_a))
    root_b = tmp_path / "b"
    root_b.mkdir()
    _seed_b(_ctx(root_b), snap_a)
    ctx_b = _ctx(root_b)
    memory.add(ctx_b, "Repo style", BODY_BOX, "conventions", mid="owner-style")
    memory.add(ctx_b, "Box lesson", "Boxes run without a local memory store.", "lessons", mid="box-lesson")
    snap_b = tmp_path / "b.json"
    memory.export_snapshot(ctx_b, str(snap_b))

    out, code, _trunc = run_cli(["memory", "import", str(snap_b), "--json"], cwd=str(root_a))
    assert code == 0
    data = out.get("data", out)
    assert data["conflicts"] == ["owner-style"]
    assert data["counts"]["added"] == 1 and data["counts"]["conflicts"] == 1

    out2, code2, _ = run_cli(["memory", "import", str(snap_b), "--theirs", "--json"], cwd=str(root_a))
    assert code2 == 0
    data2 = out2.get("data", out2)
    assert data2["conflicts"] == [] and data2["counts"]["replaced"] == 1
    assert memory.get(ctx_a, "owner-style")["body"].rstrip() == BODY_BOX
