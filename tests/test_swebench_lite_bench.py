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
        # Fixture updated in slice 0: ``resolved`` now has to carry its source (the official
        # evaluator); the old fixture's un-sourced booleans are exactly what slice 0 forbids.
        {"instance": "a", "trial": 1, "usage": measured, "resolved": True, "resolved_by": B.RESOLVED_BY},
        {"instance": "a", "trial": 2, "usage": measured, "resolved": False, "resolved_by": B.RESOLVED_BY},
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
    records = [{"instance": f"i{i}", "trial": t, "usage": usage, "resolved": True, "resolved_by": B.RESOLVED_BY}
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
    records = [{"instance": "i0", "trial": 1, "usage": usage, "resolved": True, "resolved_by": B.RESOLVED_BY}]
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


# ------------------------------------------------------------------ slice 0: preconditions


import subprocess


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "PATH": __import__("os").environ["PATH"],
                        "HOME": str(cwd)})


def _upstream(tmp_path):
    """A local 'upstream' repo with two commits; returns (path, first_sha, second_sha)."""
    up = tmp_path / "upstream"
    up.mkdir()
    _git("init", "-q", "-b", "main", cwd=up)
    (up / "a.py").write_text("x = 1\n")
    _git("add", "-A", cwd=up)
    _git("commit", "-q", "-m", "one", cwd=up)
    first = subprocess.run(["git", "rev-parse", "HEAD"], cwd=up, capture_output=True, text=True).stdout.strip()
    (up / "a.py").write_text("x = 2\n")
    _git("commit", "-q", "-am", "two", cwd=up)
    second = subprocess.run(["git", "rev-parse", "HEAD"], cwd=up, capture_output=True, text=True).stdout.strip()
    return up, first, second


def _inst(iid, repo, sha):
    return {"instance_id": iid, "repo": str(repo), "base_commit": sha, "problem_statement": "fix"}


def test_prefetch_clones_one_mirror_per_repo_and_verifies_base_commits(tmp_path):
    up, first, second = _upstream(tmp_path)
    rows = [_inst("p-1", up, first), _inst("p-2", up, second), _inst("p-3", up, "f" * 40)]
    pre = B.prefetch_repos(rows, tmp_path / "cache")
    assert len(pre["repos"]) == 1 and pre["repos"][str(up)]["ok"]
    assert [p.name for p in (tmp_path / "cache").iterdir()] == [B.repo_cache(tmp_path, str(up)).name]
    assert pre["instances"]["p-1"]["ok"] and pre["instances"]["p-2"]["ok"]
    assert not pre["instances"]["p-3"]["ok"] and "not in cache" in pre["instances"]["p-3"]["error"]
    assert pre["ok"] is False


def test_prefetch_records_clone_failure_without_raising(tmp_path):
    rows = [_inst("q-1", tmp_path / "does-not-exist", "a" * 40)]
    pre = B.prefetch_repos(rows, tmp_path / "cache")
    assert pre["ok"] is False
    assert "clone failed" in pre["instances"]["q-1"]["error"]


def test_prepare_repo_never_clones_and_verifies_checkout(tmp_path):
    up, first, _ = _upstream(tmp_path)
    inst = _inst("p-1", up, first)
    with pytest.raises(B.InfraError):
        B.prepare_repo(inst, repos_dir=tmp_path / "empty", workdir=tmp_path / "w", trial=1)
    B.prefetch_repos([inst], tmp_path / "cache")
    dest = B.prepare_repo(inst, repos_dir=tmp_path / "cache", workdir=tmp_path / "w", trial=1)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=dest, capture_output=True, text=True).stdout.strip()
    assert head == first and (dest / "a.py").read_text() == "x = 1\n"
    bad = _inst("p-9", up, "e" * 40)
    with pytest.raises(B.InfraError):
        B.prepare_repo(bad, repos_dir=tmp_path / "cache", workdir=tmp_path / "w", trial=1)


def test_missing_cache_is_an_infra_failure_not_a_worker_failure(tmp_path):
    up, first, _ = _upstream(tmp_path)
    rec = B.run_real_one(_inst("p-1", up, first), 1, workdir=tmp_path / "w",
                         repos_dir=tmp_path / "empty", home=tmp_path / "h", backend="builtin",
                         model="gw", base_url="http://127.0.0.1:9/v1", model_id="m", key_env="",
                         worker_config="", gateway_db="/nonexistent.db", usage_prefix="",
                         budget_minutes=1, timeout=5, sandbox_mode="policy")
    assert rec["infra"] is True and rec["infra_kind"] == "repo_cache"
    assert rec["worker_pass"] is False and rec["verdict"] is None
    s = B.summarize([rec], expected_instances=1, expected_trials=1, pilot=True)
    assert s["infra_excluded_runs"] == 1 and s["infra_by_kind"] == {"repo_cache": 1}


def test_token_reconciliation_fails_loudly_instead_of_reporting_zero():
    zero = {"source": "gateway", "prompt_tokens": 0, "completion_tokens": 0}
    ok = {"source": "gateway", "prompt_tokens": 5, "completion_tokens": 1}
    with pytest.raises(B.TokenReconciliationError):
        B.summarize([{"instance": "a", "trial": 1, "usage": zero}], expected_instances=1)
    with pytest.raises(B.TokenReconciliationError):
        B.summarize([{"instance": "a", "trial": 1, "usage": ok},
                     {"instance": "b", "trial": 1, "usage": zero}], expected_instances=2)
    # unmeasured is still unmeasured, not a reconciliation failure
    s = B.summarize([{"instance": "a", "trial": 1, "usage": {"source": "unmeasured"}}],
                    expected_instances=1)
    assert s["tokens"]["measured_runs"] == 0 and s["tokens"]["mean_per_measured_run"] is None


def test_resolved_without_evaluator_is_refused_and_unevaluated_is_unmeasured():
    usage = {"source": "gateway", "prompt_tokens": 1, "completion_tokens": 1}
    with pytest.raises(B.BenchError):
        B.summarize([{"instance": "a", "trial": 1, "usage": usage, "resolved": True,
                      "worker_pass": True}], expected_instances=1)
    s = B.summarize([{"instance": "a", "trial": 1, "usage": usage, "worker_pass": True,
                      "verdict": "pass"}], expected_instances=1)
    assert s["evaluated"] == 0 and s["resolved"] == B.UNMEASURED and s["resolve_rate"] is None
    assert s["status"] == "incomplete"


def test_apply_evaluation_only_trusts_a_successful_official_run():
    recs = [{"instance": "a", "trial": 1, "worker_pass": True},
            {"instance": "b", "trial": 1, "worker_pass": True},
            {"instance": "a", "trial": 2, "worker_pass": True}]
    B.apply_evaluation(recs, 1, {"ok": True, "resolved": {"a": False}})
    assert recs[0]["resolved"] is False and recs[0]["resolved_by"] == B.RESOLVED_BY
    assert "resolved" not in recs[1] and recs[1]["resolution"] == B.UNMEASURED
    assert "resolved" not in recs[2]
    B.apply_evaluation(recs, 2, {"ok": False, "skipped": "docker daemon unavailable",
                                 "resolved": {"a": True}})
    assert "resolved" not in recs[2] and recs[2]["resolution"] == B.UNMEASURED


def test_docker_preflight_reports_missing_cli(monkeypatch):
    monkeypatch.setattr(B.shutil, "which", lambda name: None)
    ok, why = B.docker_available()
    assert ok is False and "not found" in why


def test_prefetch_cli_stops_before_any_model(tmp_path):
    up, first, _ = _upstream(tmp_path)
    rows = [_inst(f"p-{i}", up, first) for i in range(3)]
    p = _write_instances(tmp_path, rows)
    out = tmp_path / "pre.json"
    rc = B.main(["--instances", str(p), "--out", str(out), "--count", "3", "--trials", "1",
                 "--pilot", "--prefetch", "--repos-dir", str(tmp_path / "cache"),
                 "--work-dir", str(tmp_path / "w")])
    assert rc == 0
    report = json.loads(out.read_text())
    assert report["prefetch"]["ok"] is True and report["records"] == []
    assert report["summary"]["status"] == "incomplete"
    rows.append(_inst("p-bad", up, "d" * 40))
    p = _write_instances(tmp_path, rows)
    rc = B.main(["--instances", str(p), "--out", str(out), "--count", "4", "--trials", "1",
                 "--pilot", "--prefetch", "--repos-dir", str(tmp_path / "cache"),
                 "--work-dir", str(tmp_path / "w")])
    assert rc == 3
