# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Tests for the helped-recall analysis (offline, fixture data only).

The analysis never changes ranking; these tests pin the arithmetic, the
sample-size verdict and the determinism of the report.
"""
from __future__ import annotations

import json

from eval import helped_analysis


def _task(*ids, verdict="pass"):
    return {"status": "done", "verdict": verdict,
            "helped_candidates": [{"id": mid, "verdict": verdict} for mid in ids]}


def test_per_entry_counts_helped_recalled_never():
    tasks = [_task("m1", "m2"), _task("m1"), _task("m3")]
    recall = {"m1": 7, "m2": 0, "m3": 0, "m4": 2}
    out = helped_analysis.analyze(tasks, recall, ["m1", "m2", "m3", "m4"])
    e = out["entries"]
    assert e["m1"] == {"helped": 2, "recalled": 7, "never_helped": False, "never_recalled": False}
    assert e["m2"] == {"helped": 1, "recalled": 0, "never_helped": False, "never_recalled": True}
    assert e["m3"] == {"helped": 1, "recalled": 0, "never_helped": False, "never_recalled": True}
    assert e["m4"] == {"helped": 0, "recalled": 2, "never_helped": True, "never_recalled": False}


def test_counts_are_per_task_not_per_occurrence():
    t = {"status": "done", "verdict": "pass",
         "helped_candidates": [{"id": "m1"}, {"id": "m1"}, {"id": "m2"}]}
    out = helped_analysis.analyze([t], {"m1": 0, "m2": 0}, ["m1", "m2"])
    assert out["entries"]["m1"]["helped"] == 1
    assert out["entries"]["m2"]["helped"] == 1


def test_precision_proxy_and_small_sample_verdict():
    tasks = [_task("m1", "m2"), _task("m1")]
    recall = {"m1": 3, "m2": 0, "m3": 4}
    out = helped_analysis.analyze(tasks, recall, ["m1", "m2", "m3"])
    # two helped entries, only m1 is ever recalled by a corpus brief
    assert out["precision_proxy"] == 0.5
    assert out["sample"]["tasks_with_candidates"] == 2
    assert out["sample"]["enough"] is False
    assert out["verdict"]["usable"] is False
    assert out["verdict"]["reason"] == "small_sample"
    assert "2" in out["verdict"]["note"] and "10" in out["verdict"]["note"]


def test_enough_sample_with_clear_signal_is_usable():
    tasks = [_task("m1", "m2") for _ in range(12)]
    recall = {"m1": 5, "m2": 0}
    out = helped_analysis.analyze(tasks, recall, ["m1", "m2"])
    assert out["sample"]["enough"] is True
    assert out["precision_proxy"] == 0.5
    assert out["verdict"]["usable"] is True


def test_mass_low_precision_verdict():
    tasks = [_task("m%02d" % i) for i in range(20)]
    recall = {"m00": 1}
    store = ["m%02d" % i for i in range(20)]
    out = helped_analysis.analyze(tasks, recall, store)
    assert out["sample"]["enough"] is True
    assert out["precision_proxy"] == 0.05
    assert out["verdict"]["usable"] is False
    assert out["verdict"]["reason"] == "low_precision"


def test_task_without_record_is_not_a_sample():
    tasks = [{"status": "done", "verdict": "pass"}, _task("m1")]
    out = helped_analysis.analyze(tasks, {"m1": 1}, ["m1"])
    assert out["sample"]["tasks_with_candidates"] == 1
    assert out["sample"]["tasks"] == 2


def test_helped_entry_missing_from_store_is_reported_not_dropped():
    out = helped_analysis.analyze([_task("gone")], {}, ["m1"])
    assert out["entries"]["gone"]["helped"] == 1
    assert out["orphan_helped"] == ["gone"]


def test_report_is_deterministic_and_json_serializable():
    tasks = [_task("m2", "m1"), _task("m1")]
    recall = {"m2": 0, "m1": 2}
    a = helped_analysis.result_json(
        helped_analysis.analyze(tasks, recall, ["m1", "m2"]))
    b = helped_analysis.result_json(
        helped_analysis.analyze(list(reversed(tasks)), recall, ["m2", "m1"]))
    assert a == b
    assert json.loads(a)


def test_empty_input_reports_no_claim():
    out = helped_analysis.analyze([], {}, [])
    assert out["sample"]["tasks_with_candidates"] == 0
    assert out["precision_proxy"] is None
    assert out["verdict"]["usable"] is False
    assert out["verdict"]["reason"] == "no_signal"
