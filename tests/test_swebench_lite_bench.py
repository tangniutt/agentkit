# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""SWE-bench Lite benchmark harness contract: no answer leakage, honest measurement."""
import json

import pytest

from eval import swebench_lite_bench as B


def _instances(n=50):
    return [{"instance_id": f"proj__repo-{i:05d}", "repo": "proj/repo",
             "base_commit": "a" * 40, "problem_statement": f"Issue {i}: fix the bug.",
             "patch": f"GOLD_PATCH_{i}", "test_patch": f"TEST_PATCH_{i}",
             "hints_text": f"HINT_{i}", "FAIL_TO_PASS": [f"test_{i}"],
             "PASS_TO_PASS": [f"other_{i}"], "version": "3.10",
             "environment_setup_commit": "b" * 40, "created_at": "2026-01-01"} for i in range(n)]


def _write_instances(tmp_path, rows):
    p = tmp_path / "instances.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return p


def test_benchmark_shape_is_pre_registered():
    assert B.MIN_INSTANCES <= B.INSTANCE_COUNT <= B.MAX_INSTANCES
    assert B.INSTANCE_COUNT == 40
    assert B.TRIALS == 3


def test_selection_is_deterministic_and_uses_only_test_rows(tmp_path):
    rows = _instances(50)
    p = _write_instances(tmp_path, rows)
    loaded = B.load_instances(p)
    a = B.select_instances(loaded, count=40)
    b = B.select_instances(loaded, count=40)
    assert [r["instance_id"] for r in a] == [r["instance_id"] for r in b]
    assert len(a) == 40 and len({r["instance_id"] for r in a}) == 40
    with pytest.raises(B.BenchError):
        B.select_instances(loaded, count=51)


def test_worker_goal_never_contains_answer_or_acceptance_fields():
    row = _instances(1)[0]
    text = B.goal(row)
    assert text == row["problem_statement"].strip()
    assert B.goal_is_clean(row, text)
    for field in B.FORBIDDEN_GOAL_FIELDS:
        value = row.get(field)
        if isinstance(value, (list, dict)):
            value = json.dumps(value, sort_keys=True)
        if value:
            assert str(value) not in text


def test_predictions_carry_only_model_patch_and_identity():
    row = _instances(1)[0]
    pred = B.predictions(row, 2, "diff --git a/x b/x\n", "agentkit-test")
    assert set(pred) == {"instance_id", "model_name_or_path", "model_patch"}
    assert pred["model_patch"].startswith("diff --git")
    assert row["test_patch"] not in json.dumps(pred)


def test_summary_never_counts_unmeasured_as_zero():
    measured = {"source": "gateway", "prompt_tokens": 100, "completion_tokens": 20}
    unmeasured = {"source": "unmeasured", "reason": "no usage key"}
    records = [
        {"instance": "a", "trial": 1, "usage": measured, "resolved": True},
        {"instance": "a", "trial": 2, "usage": measured, "resolved": False},
        {"instance": "b", "trial": 1, "usage": unmeasured},
        {"instance": "b", "trial": 2, "usage": unmeasured, "infra": True},
    ]
    s = B.summarize(records, expected_instances=2)
    assert s["runs"] == 4 and s["expected_runs"] == 6
    assert s["tokens"]["measured_runs"] == 2
    assert s["tokens"]["unmeasured_runs"] == 2
    assert s["tokens"]["prompt_tokens"] == 200
    assert s["tokens"]["completion_tokens"] == 40
    assert s["tokens"]["total"] == 240
    assert s["tokens"]["mean_per_measured_run"] == 120
    assert s["resolved"] == 1 and s["resolve_rate"] == 0.5
    assert s["infra_excluded_runs"] == 1
    assert s["status"] == "incomplete"


def test_summary_is_complete_only_with_all_trials_evaluations_and_tokens():
    usage = {"source": "gateway", "prompt_tokens": 1, "completion_tokens": 1}
    records = [{"instance": f"i{i}", "trial": t, "usage": usage, "resolved": True}
               for i in range(2) for t in range(1, 4)]
    s = B.summarize(records, expected_instances=2)
    assert s["status"] == "complete" and s["resolve_rate"] == 1.0


def test_real_config_enables_metering_only_with_gateway_db():
    cfg = B.real_config("builtin", "gw", base_url="http://x/v1", model_id="m",
                        key_env="GW_KEY", gateway_db="/tmp/gw.db")
    assert "[usage]" in cfg and "enabled = true" in cfg
    assert "[models.gw]" in cfg and "GW_KEY" in cfg
    bare = B.real_config("builtin", "gw", base_url="http://x/v1", model_id="m")
    assert "[usage]" not in bare
    with pytest.raises(B.BenchError):
        B.real_config("builtin", "gw")


def test_parse_results_accepts_nested_instance_results(tmp_path):
    p = tmp_path / "results.json"
    p.write_text(json.dumps({"proj__repo-00001": {"resolved": True},
                             "proj__repo-00002": {"resolved": False}}), encoding="utf-8")
    assert B.parse_results(p) == {"proj__repo-00001": True, "proj__repo-00002": False}


def test_dry_run_writes_selection_report_without_quota(tmp_path):
    rows = _instances(30)
    p = _write_instances(tmp_path, rows)
    out = tmp_path / "report.json"
    rc = B.main(["--instances", str(p), "--out", str(out), "--count", "30"])
    assert rc == 0


def test_pilot_dry_run_allows_five_instances_one_trial_and_marks_mode(tmp_path):
    rows = _instances(30)
    p = _write_instances(tmp_path, rows)
    out = tmp_path / "report.json"
    rc = B.main(["--instances", str(p), "--out", str(out), "--count", "5",
                 "--trials", "1", "--pilot"])
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["count"] == 5 and report["trials"] == 1
    assert report["mode"] == "pilot-dry-run"
    assert report["pilot"] is True
    assert report["summary"]["status"] == "incomplete"
    assert report["summary"]["reason"] == "pilot"


def test_pilot_summary_is_never_complete_even_when_all_runs_land():
    usage = {"source": "gateway", "prompt_tokens": 1, "completion_tokens": 1}
    records = [{"instance": "i0", "trial": 1, "usage": usage, "resolved": True}]
    s = B.summarize(records, expected_instances=1, expected_trials=1, pilot=True)
    assert s["status"] == "incomplete" and s["reason"] == "pilot"
    assert s.get("pilot") is True


def test_non_pilot_five_instances_still_raises(tmp_path):
    rows = _instances(30)
    p = _write_instances(tmp_path, rows)
    out = tmp_path / "report.json"
    with pytest.raises(B.BenchError):
        B.main(["--instances", str(p), "--out", str(out), "--count", "5"])
    with pytest.raises(B.BenchError):
        B.select_instances(B.load_instances(p), count=5)


def test_non_pilot_non_default_trials_raises(tmp_path):
    rows = _instances(30)
    p = _write_instances(tmp_path, rows)
    out = tmp_path / "report.json"
    with pytest.raises(B.BenchError):
        B.main(["--instances", str(p), "--out", str(out), "--trials", "1"])
    with pytest.raises(B.BenchError):
        B.main(["--instances", str(p), "--out", str(out), "--count", "30", "--trials", "2"])
    rc = B.main(["--instances", str(p), "--out", str(out), "--count", "30"])
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["mode"] == "dry-run" and report["trials"] == 3
    assert len(report["selected"]) == 30
    assert report["records"] == [] and report["summary"]["status"] == "incomplete"
