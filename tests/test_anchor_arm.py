"""The anchor recall arm must actually fire for real briefs.

Measured on the live store (recall_measure, 0.3.22): anchor agreement@5 was 0.00 against
both fts and recency, because anchors only ever matched a file path spelled in full in the
query. Real briefs name modules and stems ("fix the handler"), not ``widget/handler.py``,
and most entries carry no anchors at all. These tests pin both halves of the fix:
matching on anchor path stems, and deriving anchors at write time from mentioned paths.
"""
import pytest

from agentkit import memory
from agentkit.core import Ctx


@pytest.fixture
def ctx(tmp_path):
    (tmp_path / ".agentkit").mkdir()
    (tmp_path / "widget").mkdir()
    (tmp_path / "widget" / "handler.py").write_text(
        "def handle(value):\n    return value\n", encoding="utf-8")
    return Ctx(root=tmp_path, cwd=tmp_path)


def _ids(ranked):
    return [m["id"] for m in ranked]


def test_anchor_stem_matches_brief_without_full_path(ctx):
    """An entry anchored to widget/handler.py comes back for a brief that says only "handler"."""
    entry = memory.add(ctx, "Retry backoff policy",
                       "Backoff doubles up to a minute; jitter avoids retry herds.",
                       "lessons", anchors=["widget/handler.py"])
    ranked = memory.select_for_task(ctx, "fix handler edge cases", limit=5)
    assert entry["id"] in _ids(ranked)


def test_full_path_match_still_works(ctx):
    entry = memory.add(ctx, "Retry backoff policy",
                       "Backoff doubles up to a minute; jitter avoids retry herds.",
                       "lessons", anchors=["widget/handler.py"])
    ranked = memory.select_for_task(ctx, "touch widget/handler.py", limit=5)
    assert entry["id"] in _ids(ranked)


def test_anchors_derived_from_body_paths(ctx):
    """An entry written without explicit anchors keeps the paths its text mentions."""
    entry = memory.add(ctx, "Handler contract",
                       "The handler in widget/handler.py returns the raw value unchanged.",
                       "lessons")
    paths = [a.get("path") if isinstance(a, dict) else str(a).split("#")[0]
             for a in entry.get("anchors") or []]
    assert "widget/handler.py" in paths


def test_derived_anchor_makes_anchor_arm_fire(ctx):
    """The auto-derived anchor is what the anchor arm scores: a pathless query hits it on the stem.

    (The entry's body names the path, so FTS would also match it; this pins the anchor arm itself.)"""
    entry = memory.add(ctx, "Value contract",
                       "The handler in widget/handler.py returns the raw value unchanged.",
                       "lessons")
    assert entry["anchors"], "no anchors were derived at write time"
    unique = memory._unique_stems(memory.load_all(ctx))
    assert memory.anchor_hits(entry["anchors"], set(), {"handler"}, unique) >= 1
    assert memory.anchor_hits(entry["anchors"], set(), {"unrelated"}, unique) == 0
