# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Harness reliability: retry a blip once, drop a pair that is still infra-broken, checkpoint.

The rules this file pins down:
  * an *infra* failure (HTTP 429/503 or the network dying) is retried exactly once, so a
    transient blip never gets recorded as a worker failure and never silently burns quota;
  * an instance that is still infra-failing afterwards is marked ``pair_excluded`` (not
    ``unresolved``), so paired arms drop it instead of crediting or blaming a worker;
  * ``--block-size N`` writes a checkpoint JSON after every finished block, so a killed run
    loses at most one block of work.
"""
import json
from pathlib import Path

import pytest

from eval import swebench_lite_bench as B


def _instance(i=0):
    return {"instance_id": f"proj__repo-{i:05d}", "repo": "proj/repo",
            "base_commit": "a" * 40,
            "problem_statement": f"Issue {i}: the parser drops trailing commas.",
            "patch": f"GOLD_PATCH_{i}", "test_patch": f"TEST_PATCH_{i}", "version": "3.10"}


def _write_instances(tmp_path, rows):
    p = tmp_path / "instances.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return p


def _ok_rec(**extra):
    rec = {"instance": "proj__repo-00000", "trial": 1, "mode": "real", "infra": False,
           "error": None, "patch_file": None, "patch_bytes": 0, "status": "done",
           "usage": {"source": "gateway", "prompt_tokens": 5, "completion_tokens": 7}}
    rec.update(extra)
    return rec


def _infra_rec(error, kind="gateway", **extra):
    rec = {"instance": "proj__repo-00000", "trial": 1, "mode": "real", "infra": True,
           "infra_kind": kind, "error": error, "patch_file": None, "patch_bytes": 0,
           "usage": {"source": B.UNMEASURED, "reason": "infra: " + str(error)}}
    rec.update(extra)
    return rec


def _noop_sleep(_seconds):
    return None


# ------------------------------------------------------------------ classification


def test_retryable_infra_covers_429_503_and_network_only():
    assert B.is_retryable_infra(_infra_rec("gateway HTTP 429: rate limited"))
    assert B.is_retryable_infra(_infra_rec("gateway HTTP 503: Service Unavailable"))
    assert B.is_retryable_infra(_infra_rec("gateway unreachable: Network is unreachable"))
    assert B.is_retryable_infra(_infra_rec("HTTP 429 too many requests"))
    # A broken checkout is not a blip: re-running would only spend quota again.
    assert not B.is_retryable_infra(_infra_rec("clone failed: bad object", kind="repo_cache"))
    # A worker failure is never retried, and a non-infra record is never retryable.
    assert not B.is_retryable_infra(_ok_rec(error="acceptance failed", status="failed"))
    assert not B.is_retryable_infra(_ok_rec())
    assert not B.is_retryable_infra({})


# ------------------------------------------------------------------ retry once


def test_infra_blip_is_retried_once_and_then_succeeds():
    calls = []

    def attempt():
        calls.append(1)
        if len(calls) == 1:
            return _infra_rec("gateway HTTP 429: rate limited")
        return _ok_rec()

    rec = B.run_with_retry(attempt, sleep=_noop_sleep)
    assert len(calls) == 2
    assert rec["attempts"] == 2
    assert rec["infra"] is False
    assert rec.get("pair_excluded") is not True
    assert rec["usage"]["source"] == "gateway"


def test_second_infra_failure_marks_pair_excluded_and_stops_retrying():
    calls = []

    def attempt():
        calls.append(1)
        return _infra_rec("gateway HTTP 503: Service Unavailable")

    rec = B.run_with_retry(attempt, sleep=_noop_sleep)
    assert len(calls) == 2, "exactly one retry, never a retry loop"
    assert rec["attempts"] == 2
    assert rec["infra"] is True
    assert rec["pair_excluded"] is True
    assert rec["resolution"] == B.PAIR_EXCLUDED
    assert "resolved" not in rec and "resolved_by" not in rec
    assert rec["pair_excluded_reason"]


def test_network_failure_is_retried_once():
    calls = []

    def attempt():
        calls.append(1)
        if len(calls) == 1:
            return _infra_rec("gateway unreachable: Connection reset by peer")
        return _ok_rec()

    rec = B.run_with_retry(attempt, sleep=_noop_sleep)
    assert len(calls) == 2
    assert rec["attempts"] == 2
    assert rec["infra"] is False


def test_worker_failure_is_not_retried_and_not_pair_excluded():
    calls = []

    def attempt():
        calls.append(1)
        return _ok_rec(error="acceptance failed: 1 test still failing", status="failed")

    rec = B.run_with_retry(attempt, sleep=_noop_sleep)
    assert len(calls) == 1
    assert rec["attempts"] == 1
    assert rec.get("pair_excluded") is not True


def test_broken_checkout_is_not_retried_but_is_pair_excluded():
    calls = []

    def attempt():
        calls.append(1)
        return _infra_rec("clone failed: bad object", kind="repo_cache")

    rec = B.run_with_retry(attempt, sleep=_noop_sleep)
    assert len(calls) == 1
    assert rec["attempts"] == 1
    assert rec["pair_excluded"] is True


def test_retries_can_be_disabled():
    calls = []

    def attempt():
        calls.append(1)
        return _infra_rec("gateway HTTP 429: rate limited")

    rec = B.run_with_retry(attempt, retries=0, sleep=_noop_sleep)
    assert len(calls) == 1
    assert rec["pair_excluded"] is True


def test_pair_exclusion_strips_any_worker_verdict():
    rec = _infra_rec("gateway HTTP 429: rate limited", verdict="pass", worker_pass=True,
                     resolved=True, resolved_by=B.RESOLVED_BY)
    B.mark_pair_excluded(rec)
    assert rec["pair_excluded"] is True
    assert "resolved" not in rec and "resolved_by" not in rec
    assert rec["resolution"] == B.PAIR_EXCLUDED


# ------------------------------------------------------------------ summary semantics


def test_summary_drops_pair_excluded_instead_of_counting_unresolved():
    records = [_ok_rec(instance="proj__repo-00000", resolved=True, resolved_by=B.RESOLVED_BY),
               B.mark_pair_excluded(_infra_rec("gateway HTTP 429: rate limited",
                                              instance="proj__repo-00001"))]
    s = B.summarize(records, expected_instances=2, expected_trials=1)
    assert s["pair_excluded_runs"] == 1
    assert s["pair_excluded_instances"] == ["proj__repo-00001"]
    assert s["resolved"] == 1
    # The excluded pair is dropped, so the rest of the run can still be complete.
    assert s["status"] == "complete"
    # And it is not listed as an unresolved/unmeasured run.
    assert all(r["instance"] != "proj__repo-00001" for r in s["unmeasured_reasons"])


def test_summary_without_pair_exclusion_is_unchanged():
    records = [_ok_rec(instance="proj__repo-00000", resolved=True, resolved_by=B.RESOLVED_BY)]
    s = B.summarize(records, expected_instances=1, expected_trials=1)
    assert s["pair_excluded_runs"] == 0
    assert s["status"] == "complete"


# ------------------------------------------------------------------ blocks / checkpoint


def test_iter_blocks_respects_size():
    items = list(range(5))
    assert B.iter_blocks(items, 2) == [[0, 1], [2, 3], [4]]
    assert B.iter_blocks(items, 0) == [[0, 1, 2, 3, 4]]
    assert B.iter_blocks(items, None) == [[0, 1, 2, 3, 4]]
    assert B.iter_blocks([], 3) == [[]]


def test_write_checkpoint_records_progress(tmp_path):
    report = {"dataset": "princeton-nlp/SWE-bench_Lite", "trials": 1}
    path = tmp_path / "ckpt.json"
    B.write_checkpoint(path, report, records=[_ok_rec()], trial=1, block=1, blocks_total=2)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["checkpoint"] == {"trial": 1, "block": 1, "blocks_total": 2,
                                  "records": 1, "complete": False}
    assert len(data["records"]) == 1
    assert data["dataset"] == report["dataset"]


def test_block_size_writes_one_checkpoint_per_block(tmp_path, monkeypatch):
    rows = [_instance(i) for i in range(4)]
    instances = _write_instances(tmp_path, rows)
    out = tmp_path / "report.json"
    ckpt = tmp_path / "ckpt.json"
    work = tmp_path / "work"

    monkeypatch.setattr(B, "prefetch_repos", lambda selected, repos_dir, **kw: {
        "repos": {}, "instances": {str(r["instance_id"]): {"ok": True} for r in selected}})
    monkeypatch.setenv("GW_URL", "http://127.0.0.1:1/v1")

    calls = {"n": 0}

    def fake_run_bare(instance, trial, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:  # the first attempt is a 429 blip
            return _infra_rec("gateway HTTP 429: rate limited",
                              instance=str(instance["instance_id"]), trial=int(trial))
        return _ok_rec(instance=str(instance["instance_id"]), trial=int(trial))

    monkeypatch.setattr(B, "run_bare_one", fake_run_bare)
    snapshots = []
    real_write = B.write_checkpoint

    def spy(path, report, **kwargs):
        written = real_write(path, report, **kwargs)
        snapshots.append(json.loads(Path(written).read_text(encoding="utf-8"))["checkpoint"])
        return written

    monkeypatch.setattr(B, "write_checkpoint", spy)

    rc = B.main(["--instances", str(instances), "--out", str(out), "--count", "4",
                 "--pilot", "--trials", "1", "--real", "--gateway-db", str(tmp_path / "gw.db"),
                 "--arm", "bare", "--block-size", "2", "--checkpoint", str(ckpt),
                 "--work-dir", str(work)])
    assert rc == 0
    assert [s["block"] for s in snapshots] == [1, 2]
    assert [s["records"] for s in snapshots] == [2, 4]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert len(report["records"]) == 4
    assert report["summary"]["pair_excluded_runs"] == 0
    # The 429 blip was retried inside the loop, not recorded as a worker failure.
    assert report["records"][0]["attempts"] == 2
    assert calls["n"] == 5


def test_block_size_flag_is_in_help():
    with pytest.raises(SystemExit) as exc:
        B.main(["--help"])
    assert exc.value.code == 0
