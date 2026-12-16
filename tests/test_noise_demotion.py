# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""IDF demotion of brief-frequency noise in recall fusion.

A store entry that only matches very common query terms ("retry", "worker") used to outrank a
specific entry that matches the rare terms ("backoff", "cap"): the generic entry gets into the
candidate set through the anchor arm (it is anchored to the touched file) and scores on ubiquity.
``[memory] idf_demotion = on`` scales each candidate's fused score by the IDF of the query terms it
matches, so the generic entry drops below the specific one. ``off`` restores the pre-slice plain
RRF order (the documented escape hatch, i.e. pristine 0.3.24 behaviour).

The corpus here is synthetic: five filler entries make "retry"/"worker" common (df high) while
"backoff"/"cap" appear only in the specific entry (df = 1).
"""
import json
from pathlib import Path

from agentkit import memory
from agentkit.core import Ctx

QUERY = "retry worker backoff cap in lib/worker.py"

FILLER = "retry worker status pipeline ok"


def _ctx(root: Path) -> Ctx:
    return Ctx(root=root, cwd=root)


def _entry(root: Path, mid: str, title: str, body: str, updated: str, anchors=()) -> None:
    p = root / ".agentkit" / "memory" / f"{mid}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "---\n"
        f"id: {json.dumps(mid)}\n"
        f"title: {json.dumps(title)}\n"
        'category: "project-info"\n'
        f"anchors: {json.dumps([{'path': a, 'hash': 'x'} for a in anchors])}\n"
        f"updated: {json.dumps(updated)}\n"
        "---\n"
        f"{body}\n",
        encoding="utf-8",
    )


def _seed(root: Path) -> None:
    for i in range(5):
        _entry(root, f"filler-{i}", f"filler {i}", FILLER, f"2026-01-0{i + 1}T00:00:00")
    # generic: matches only ubiquitous terms AND is anchored to the touched file, so plain
    # fusion ranks it first; it carries no rare query term, so IDF demotion sinks it
    _entry(root, "generic", "project status", FILLER, "2026-01-10T00:00:00", anchors=["lib/worker.py"])
    # specific: matches the rare query terms
    _entry(root, "specific", "backoff cap policy",
           "backoff cap policy for the retry worker", "2026-01-11T00:00:00")


def _store(tmp_path: Path, demotion=None) -> Ctx:
    (tmp_path / ".agentkit").mkdir(parents=True, exist_ok=True)
    if demotion is not None:
        (tmp_path / ".agentkit" / "config.toml").write_text(
            f'[memory]\nidf_demotion = "{demotion}"\n', encoding="utf-8"
        )
    _seed(tmp_path)
    return _ctx(tmp_path)


def _ids(ctx: Ctx) -> list:
    return [m["id"] for m in memory.select_for_task(ctx, QUERY, limit=6)]


def test_generic_demoted_below_specific(tmp_path):
    ids = _ids(_store(tmp_path, "on"))
    assert "generic" in ids and "specific" in ids, ids
    assert ids.index("specific") < ids.index("generic"), ids


def test_off_restores_plain_fusion_order(tmp_path):
    ids = _ids(_store(tmp_path, "off"))
    assert "generic" in ids and "specific" in ids, ids
    assert ids.index("generic") < ids.index("specific"), ids


def test_default_is_off_by_measurement(tmp_path):
    """No [memory] key at all: the measured default is ``off`` (the live box-store ablation in
    CHANGELOG.md showed IDF demotion did not shrink the >50%-recall noise set)."""
    ids = _ids(_store(tmp_path))
    assert ids.index("generic") < ids.index("specific"), ids


def test_pinned_pristine_behaviour(tmp_path):
    """Pristine 0.3.24 (no demotion code at all) ranks the generic entry first: this test file
    must fail there, which the "off restores" case above also pins."""
    ids = _ids(_store(tmp_path, "off"))
    assert ids[0] == "generic", ids
