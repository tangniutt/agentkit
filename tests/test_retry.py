"""Tests for eval/retry.py (ticket 01)."""

import importlib.util
import pathlib

import pytest

_MOD_PATH = pathlib.Path(__file__).resolve().parents[1] / "eval" / "retry.py"
_spec = importlib.util.spec_from_file_location("retry_under_test", _MOD_PATH)
retry = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(retry)


def rounds(n, start=1):
    return [{"type": "round", "round": i, "files": []} for i in range(start, n + 1)]


def test_classify_infra_returns_none():
    assert retry.classify([{"type": "infra_error"}, {"round": 30}]) is None
    assert retry.classify([{"type": "round", "round": 1}, {"type": "rate_limit"}]) is None
    assert retry.classify([{"infra": True}]) is None
    assert retry.classify([{"error": "infra: sandbox died"}]) is None


def test_classify_hard_stop_after_25_rounds_without_edit():
    events = rounds(25)
    events.append({"type": "done"})
    assert retry.classify(events) == "no_edit_hard_stop"


def test_classify_24_rounds_no_edit_done_is_empty_patch():
    events = rounds(24)
    events.append({"type": "done"})
    assert retry.classify(events) == "empty_patch"


def test_classify_done_zero_edits_is_empty_patch():
    assert retry.classify(rounds(3) + [{"type": "done"}]) == "empty_patch"
    assert retry.classify([{"type": "done", "edits": 0}]) == "empty_patch"


def test_classify_with_edits_is_none():
    events = rounds(30)
    events.append({"type": "edit", "file": "eval/retry.py"})
    events.append({"type": "done"})
    assert retry.classify(events) is None
    assert retry.classify([{"type": "round", "edits": 1}, {"type": "done"}]) is None
    assert retry.classify([{"type": "write", "path": "a.py"}]) is None


def test_classify_short_unfinished_is_none():
    assert retry.classify(rounds(5)) is None
    assert retry.classify([]) is None
    assert retry.classify(None) is None


def test_distill_capsule_has_fields_and_cap():
    events = rounds(26, start=1)
    events.append({"type": "done"})
    capsule = retry.distill(events)
    assert len(capsule) <= retry.CAPSULE_CHAR_LIMIT
    assert "no_edit_hard_stop" in capsule
    assert "trigger:" in capsule
    assert "rounds:" in capsule
    assert "edits:" in capsule
    assert "top_files:" in capsule
    assert "directive:" in capsule


def test_distill_respects_token_budget():
    events = rounds(30)
    events.append({"type": "edit", "file": "a" * 400 + ".py"})
    capsule = retry.distill(events, max_tokens=50)
    assert len(capsule) <= 50 * 4
    assert len(retry.distill(events, max_tokens=1)) <= 4
    assert retry.distill(events, max_tokens=0) == ""


def test_distill_excludes_test_names():
    events = rounds(3)
    events.append({"type": "edit", "file": "tests/test_retry.py"})
    events.append({"type": "edit", "file": "test_other.py"})
    events.append({"type": "edit", "file": "eval/retry.py::test_foo"})
    events.append({"type": "edit", "file": "pkg/thing_test.py"})
    events.append({"type": "edit", "file": "eval/solver.py"})
    capsule = retry.distill(events)
    for name in ("test_retry", "test_other", "thing_test", "::test"):
        assert name not in capsule
    assert "eval/solver.py" in capsule


def test_distill_truncated_still_no_test_names():
    events = rounds(2)
    events.append({"type": "edit", "files": ["tests/test_a.py", "src/a.py", "tests/test_b.py"]})
    capsule = retry.distill(events, max_tokens=20)
    assert len(capsule) <= 80
    assert "test_a" not in capsule and "test_b" not in capsule


def test_census_counts_by_classify():
    records = [
        {"events": rounds(25) + [{"type": "done"}]},
        {"events": rounds(25)},
        {"events": rounds(2) + [{"type": "done"}]},
        {"events": rounds(30) + [{"type": "edit", "file": "a.py"}, {"type": "done"}]},
        {"events": [{"type": "infra_error"}]},
    ]
    result = retry.census(records)
    assert result == {"no_edit_hard_stop": 2, "empty_patch": 1}


def test_census_empty_and_class_keys():
    assert retry.census([]) == {"no_edit_hard_stop": 0, "empty_patch": 0}
    assert retry.census([{"class": "empty_patch"}, {"classification": "no_edit_hard_stop"}]) == {
        "no_edit_hard_stop": 1,
        "empty_patch": 1,
    }
