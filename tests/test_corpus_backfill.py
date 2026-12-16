# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Eval corpus backfill: historical terminal task records become tuning entries.

The acceptance-time harvest (``provenance.promote -> auto_harvest``) only fires on
``decide(accept=True)`` and only admits ``status=done, verdict=pass, not suspicious``. Real
landing records carry ``verdict=needs_review`` (the verifier flags any task that wrote its own
acceptance test) and are often landed by merging the branch without ``task accept`` -- so the
corpus stayed at its seed 16. ``--backfill`` scans the task store once for terminal records
(done + pass/needs_review, every recorded check passing) and feeds them through the one merge
seam, so the shape and the content-hash idempotency are the promote-harvest ones.

This file fails on pristine 0.3.17: ``eval.agate.backfill_task_store`` and the ``--backfill``
CLI flag do not exist there.
"""

from __future__ import annotations

import json
import inspect
from pathlib import Path

from eval import agate as A

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- fixtures


def _record(store: Path, tid: str, *, status: str, verdict, checks=None, accepted=None,
            rejected=None, suspicious=None, report_checks=None, usage=None) -> None:
    td = store / tid
    td.mkdir(parents=True)
    task = {"id": tid, "goal": f"slice {tid}\nsecond line ignored", "status": status,
            "verdict": verdict, "base": "abc123", "rounds": 7,
            "checks": checks if checks is not None else ["tests/test_x.py"]}
    if accepted is not None:
        task["accepted"] = accepted
    if rejected is not None:
        task["rejected"] = rejected
    if suspicious is not None:
        task["suspicious"] = suspicious
    (td / "task.json").write_text(json.dumps(task), encoding="utf-8")
    report = {"verdict": verdict, "changed": ["M a.py"]}
    if report_checks is not None:
        report["checks"] = report_checks
    if usage is not None:
        report["usage"] = usage
    (td / "report.json").write_text(json.dumps(report), encoding="utf-8")


def _store(tmp_path) -> Path:
    store = tmp_path / ".agentkit" / "tasks"
    _record(store, "tpass", status="done", verdict="pass", accepted=True)
    # The real landing shape: every check passed, the run is flagged because the worker wrote
    # its own acceptance test. Backfill admits it, honestly as verdict=needs_review.
    _record(store, "treview", status="done", verdict="needs_review",
            report_checks=[{"cmd": "pytest tests/test_x.py", "result": "pass", "exit": 0}],
            suspicious=[{"flag": "check_script_modified", "paths": ["tests/test_x.py"]}])
    # terminal but not an outcome: running / cancelled / failed / rejected
    _record(store, "trun", status="running", verdict=None)
    _record(store, "tcancel", status="cancelled", verdict=None)
    _record(store, "tfail", status="done", verdict="fail",
            report_checks=[{"cmd": "pytest tests/test_x.py", "result": "fail", "exit": 1}])
    _record(store, "treject", status="done", verdict="pass", rejected=True)
    # needs_review whose recorded check did not pass is not a verified acceptance
    _record(store, "trevbad", status="done", verdict="needs_review",
            report_checks=[{"cmd": "pytest tests/test_x.py", "result": "fail", "exit": 1}])
    return tmp_path


def _corpus(root) -> Path:
    p = root / "eval" / "corpus_real.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"schema_version": "2.0", "epsilon": A.EPSILON, "entries": []}),
                 encoding="utf-8")
    return p


def _entries(path) -> list:
    return json.loads(Path(path).read_text(encoding="utf-8"))["entries"]


def _refs(entries) -> list:
    return sorted(r for e in entries for r in e["provenance"]["refs"])


# ---------------------------------------------------------------- the backfill


def test_backfill_adds_every_terminal_verified_task(tmp_path):
    root = _store(tmp_path)
    got = A.backfill_task_store(root)

    assert _refs(got["entries"]) == ["tpass", "treview"], got
    assert got["read"] == 7 and got["read_only"] is True
    verdicts = {e["provenance"]["refs"][0]: e["outcome"]["verdict"] for e in got["entries"]}
    assert verdicts == {"tpass": "pass", "treview": "needs_review"}
    assert all(e["split"] == "tuning" for e in got["entries"])


def test_backfill_entries_validate_and_keep_the_promote_harvest_shape(tmp_path):
    root = _store(tmp_path)
    corpus = _corpus(root)
    merged = A.merge_corpus(corpus, A.backfill_task_store(root)["entries"])

    assert merged["added"] == 2
    entries = _entries(corpus)
    assert len(entries) == 2
    A.validate_corpus(json.loads(corpus.read_text(encoding="utf-8")))
    for e in entries:
        assert e["id"] == A.content_id(e)  # the content hash, exactly as promote-harvest
        assert e["split"] == "tuning"      # never heldout without a recorded decision
        assert e["provenance"]["source"] == "task-store"
        assert e["check"] and e["baseline_ref"] == "abc123"


def test_second_backfill_adds_nothing_and_does_not_rewrite(tmp_path):
    root = _store(tmp_path)
    corpus = _corpus(root)
    assert A.merge_corpus(corpus, A.backfill_task_store(root)["entries"])["added"] == 2
    before = corpus.read_bytes()

    again = A.merge_corpus(corpus, A.backfill_task_store(root)["entries"])
    assert again["added"] == 0 and again["total"] == 2
    assert corpus.read_bytes() == before  # same content ids: one entry per task


def test_non_terminal_failed_and_rejected_tasks_are_skipped_with_a_reason(tmp_path):
    root = _store(tmp_path)
    got = A.backfill_task_store(root)

    assert got["skipped"] == 5
    assert sum(got["skip_reasons"].values()) == 5
    reasons = " ".join(got["skip_reasons"])
    assert "not terminal-done" in reasons and "needs_review without a passing check" in reasons


def test_backfill_never_writes_the_task_store(tmp_path):
    root = _store(tmp_path)
    store = root / ".agentkit" / "tasks"
    before = A._tree_snapshot(store)
    A.backfill_task_store(root)
    assert A._tree_snapshot(store) == before


def test_no_usage_stays_unmeasured_never_a_number(tmp_path):
    root = _store(tmp_path)
    _record(root / ".agentkit" / "tasks", "tgw", status="done", verdict="pass",
            usage={"source": "gateway", "prompt_tokens": 100, "completion_tokens": 50})
    entries = {e["provenance"]["refs"][0]: e for e in A.backfill_task_store(root)["entries"]}

    assert entries["tpass"]["outcome"]["tokens"]["source"] == A.UNMEASURED
    assert entries["tpass"]["outcome"]["rounds"] == 7  # recorded, so kept
    assert entries["tgw"]["outcome"]["tokens"]["tokens"] == 150  # measured, so kept


# ---------------------------------------------------------------- CLI / pristine


def test_backfill_cli_writes_the_corpus_in_place_and_is_idempotent(tmp_path):
    root = _store(tmp_path)
    corpus = _corpus(root)

    assert A.main(["--backfill", "--repo", str(root), "--corpus", str(corpus)]) == 0
    assert len(_entries(corpus)) == 2
    assert A.main(["--backfill", "--repo", str(root), "--corpus", str(corpus)]) == 0
    assert len(_entries(corpus)) == 2


def test_agentkit_eval_backfill_command_writes_the_corpus(tmp_path):
    from agentkit.cli import run_cli

    root = _store(tmp_path)
    corpus = _corpus(root)
    data, code, _ = run_cli(["eval", "backfill", "--root", str(root)])
    assert code == 0 and data["data"]["backfilled"] == 2, data
    assert Path(data["data"]["corpus"]) == corpus
    assert len(_entries(corpus)) == 2
    data, code, _ = run_cli(["eval", "backfill", "--root", str(root)])
    assert code == 0 and data["data"]["backfilled"] == 0 and data["data"]["total"] == 2


def test_the_backfill_seam_exists_on_top_of_the_shared_reader():
    assert "backfill" in inspect.signature(A.harvest_task_store).parameters
    assert "--backfill" in inspect.getsource(A.main)


def test_promote_harvest_stays_strict_and_unchanged(tmp_path):
    root = _store(tmp_path)
    got = A.harvest_task_store(root)  # no backfill: the acceptance-time gate is untouched
    refs = set(_refs(got["entries"]))
    assert refs == {"tpass", "treject"}, refs  # the pre-existing gate, unchanged
    assert "treview" not in refs  # needs_review is admitted only by backfill
