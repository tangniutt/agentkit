# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""The three harness bugs a real pilot run exposed, pinned down with a fake filesystem and DB.

1. **Patch extraction was empty.** AgentKit dispatches every task into
   ``<root>/.agentkit/worktrees/<task-id>/``, so diffing the checkout the harness cloned found a
   clean tree and wrote a 0-byte prediction for every trial. The patch must come from the task
   worktree (untracked files included, ``.agentkit/`` never), with the checkout as a fallback.
2. **Token reconciliation was 0.** The gateway records the name of the *API key it served*, not
   the ``--usage-token`` name the harness passed, so an exact name lookup matched nothing even for
   fully metered runs. The lookup now walks token+model -> token -> window+model and reports which
   one matched.
3. **The evaluator raised from ``make_test_spec``.** ``json.loads(instance["PASS_TO_PASS"])``
   fails when a locally loaded dataset already holds a list; a local ``--dataset`` file is now
   normalised into the form the harness expects before it is handed over.
"""
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from eval import swebench_lite_bench as B


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)


def _repo(tmp_path) -> Path:
    """A checkout at HEAD, plus one AgentKit task worktree with the worker's edit in it."""
    root = tmp_path / "co"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "t", cwd=root)
    _git("add", "-A", cwd=root)
    _git("commit", "-qm", "init", cwd=root)
    return root


def _worktree(root: Path, tid: str) -> Path:
    wt = root / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git("worktree", "add", "-q", str(wt), "-b", f"agentkit/{tid}", "HEAD", cwd=root)
    return wt


# ------------------------------------------------------------------ 1. patch extraction


def test_patch_comes_from_the_task_worktree_not_the_checkout(tmp_path):
    root = _repo(tmp_path)
    base = _git("rev-parse", "HEAD", cwd=root).stdout.strip()
    wt = _worktree(root, "t123abc")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    before = B._worker_patch(root, base)              # what the buggy version did
    assert before.strip(), "the worktree candidate must be found even without a task id"

    found = B.worker_patch(root, base, task_id="t123abc")
    assert found["source"] == "worktree"
    assert Path(found["tree"]) == wt
    assert "-    return a - b" in found["patch"]
    assert "+    return a + b" in found["patch"]


def test_untracked_files_in_the_worktree_reach_the_patch(tmp_path):
    root = _repo(tmp_path)
    base = _git("rev-parse", "HEAD", cwd=root).stdout.strip()
    wt = _worktree(root, "tnewfile")
    (wt / "helper.py").write_text("VALUE = 7\n", encoding="utf-8")

    found = B.worker_patch(root, base, task_id="tnewfile")
    assert "diff --git a/helper.py b/helper.py" in found["patch"]
    assert "+VALUE = 7" in found["patch"]


def test_agentkit_admin_directory_never_enters_a_prediction(tmp_path):
    root = _repo(tmp_path)
    base = _git("rev-parse", "HEAD", cwd=root).stdout.strip()
    wt = _worktree(root, "tadmin")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    # the harness itself writes config/log/task state into the checkout, never into a patch
    (root / ".agentkit").mkdir(exist_ok=True)
    (root / ".agentkit" / "config.toml").write_text("[models.x]\n", encoding="utf-8")
    (wt / ".agentkit").mkdir(exist_ok=True)
    (wt / ".agentkit" / "note.txt").write_text("worker scratch\n", encoding="utf-8")

    found = B.worker_patch(root, base, task_id="tadmin")
    assert "+    return a + b" in found["patch"]
    assert ".agentkit" not in found["patch"]


def test_clean_trees_report_an_empty_patch_with_a_source_of_none(tmp_path):
    root = _repo(tmp_path)
    base = _git("rev-parse", "HEAD", cwd=root).stdout.strip()
    _worktree(root, "tidle")

    found = B.worker_patch(root, base, task_id="tidle")
    assert found["patch"] == "" and found["source"] is None


def test_patch_falls_back_to_the_checkout_when_no_worktree_holds_it(tmp_path):
    root = _repo(tmp_path)
    base = _git("rev-parse", "HEAD", cwd=root).stdout.strip()
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    found = B.worker_patch(root, base, task_id="tmissing")
    assert found["source"] == "checkout"
    assert "+    return a + b" in found["patch"]


def test_task_worktree_wins_over_other_worktrees(tmp_path):
    root = _repo(tmp_path)
    base = _git("rev-parse", "HEAD", cwd=root).stdout.strip()
    other = _worktree(root, "tother")
    (other / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
    mine = _worktree(root, "tmine")
    (mine / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    found = B.worker_patch(root, base, task_id="tmine")
    assert Path(found["tree"]) == mine
    assert "return a + b" in found["patch"] and "return a * b" not in found["patch"]


def test_strip_agentkit_sections_keeps_other_files_and_their_bytes():
    patch = ("diff --git a/calc.py b/calc.py\nindex 1..2 100644\n--- a/calc.py\n+++ b/calc.py\n"
             "@@ -1 +1 @@\n-    return a - b\n+    return a + b\n"
             "diff --git a/sub/.agentkit/x.json b/sub/.agentkit/x.json\nnew file mode 100644\n"
             "--- /dev/null\n+++ b/sub/.agentkit/x.json\n@@ -0,0 +1 @@\n+{}\n")
    out = B.strip_agentkit_sections(patch)
    assert "+    return a + b" in out
    assert ".agentkit" not in out
    assert not out.endswith("\n+{}\n")


def test_a_patch_without_git_headers_is_returned_untouched():
    plain = "--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-x\n+y\n"
    assert B.strip_agentkit_sections(plain) == plain
    assert B.strip_agentkit_sections("") == ""


# ------------------------------------------------------------------ 2. token reconciliation


def _ledger(tmp_path, rows) -> Path:
    """A miniature new-api ``logs`` table: what the gateway actually records."""
    db = tmp_path / "one-api.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, token_name TEXT, model_name TEXT, "
                "created_at INTEGER, prompt_tokens INT, completion_tokens INT, other TEXT)")
    con.executemany("INSERT INTO logs (token_name, model_name, created_at, prompt_tokens, "
                    "completion_tokens, other) VALUES (?, ?, ?, ?, ?, NULL)", rows)
    con.commit()
    con.close()
    return db


def test_lookup_falls_back_to_model_and_window_when_the_token_name_is_the_keys(tmp_path):
    """The real bug: the bench asks for ``swelite-<instance>-t1``, the gateway logged its key."""
    now = int(time.time())
    db = _ledger(tmp_path, [("bench-key", "gpt-x", now - 20, 100, 20),
                            ("bench-key", "gpt-x", now - 10, 50, 5)])
    got = B.gateway_usage(db, token_name="swelite-proj__repo-1-t1", models=["gpt-x"],
                          start_epoch=now - 60, end_epoch=now)
    assert got["source"] == "gateway"
    assert got["requests"] == 2 and got["prompt_tokens"] == 150 and got["completion_tokens"] == 25
    assert got["attribution"] == "window+model"


def test_exact_token_and_model_wins_when_the_key_really_carries_the_name(tmp_path):
    now = int(time.time())
    db = _ledger(tmp_path, [("swelite-1-t1", "gpt-x", now - 20, 7, 3),
                            ("other-key", "gpt-x", now - 20, 900, 900)])
    got = B.gateway_usage(db, token_name="swelite-1-t1", models=["gpt-x"],
                          start_epoch=now - 60, end_epoch=now)
    assert got["attribution"] == "token+model"
    assert got["prompt_tokens"] == 7 and got["requests"] == 1


def test_token_only_attribution_when_the_model_id_changed(tmp_path):
    now = int(time.time())
    db = _ledger(tmp_path, [("bench-key", "gpt-y", now - 20, 11, 4)])
    got = B.gateway_usage(db, token_name="bench-key", models=["gpt-x"],
                          start_epoch=now - 60, end_epoch=now)
    assert got["attribution"] == "token"
    assert got["prompt_tokens"] == 11


def test_rows_outside_the_trial_window_are_not_attributed(tmp_path):
    now = int(time.time())
    db = _ledger(tmp_path, [("bench-key", "gpt-x", now - 7200, 500, 500)])
    got = B.gateway_usage(db, token_name="bench-key", models=["gpt-x"],
                          start_epoch=now - 60, end_epoch=now)
    assert got["source"] == B.UNMEASURED
    assert got["attempts"] == {"token+model": 0, "token": 0, "window+model": 0}


def test_a_missing_or_unreadable_ledger_stays_unmeasured_never_zero(tmp_path):
    got = B.gateway_usage(tmp_path / "nope.db", token_name="t", models=["m"],
                          start_epoch=1, end_epoch=2)
    assert got["source"] == B.UNMEASURED and got["reason"]
    assert "tokens" not in got and "prompt_tokens" not in got


def test_ledger_is_opened_read_only(tmp_path):
    now = int(time.time())
    db = _ledger(tmp_path, [("k", "m", now - 1, 1, 1)])
    con, why = B._open_ledger(db)
    assert con is not None, why
    try:
        with pytest.raises(sqlite3.Error):
            con.execute("INSERT INTO logs (token_name) VALUES ('x')")
    finally:
        con.close()


def test_reconcile_refills_a_zero_report_from_the_ledger(tmp_path):
    now = int(time.time())
    db = _ledger(tmp_path, [("bench-key", "gpt-x", now - 5, 30, 10)])
    usage = {"source": "gateway", "prompt_tokens": 0, "completion_tokens": 0,
             "reason": "no gateway rows for this task's token name and window"}
    got = B.reconcile_usage(usage, gateway_db=str(db), token_name="swelite-1-t1",
                            models=["gpt-x"], start_epoch=now - 60, end_epoch=now)
    assert B.usage_tokens(got) == 40
    assert got["attribution"] == "window+model"
    assert got["report_reason"] == usage["reason"]


def test_reconcile_keeps_a_measured_report_untouched(tmp_path):
    db = _ledger(tmp_path, [])
    usage = {"source": "gateway", "prompt_tokens": 5, "completion_tokens": 6}
    assert B.reconcile_usage(usage, gateway_db=str(db), start_epoch=1, end_epoch=2) is usage


def test_reconcile_without_a_ledger_keeps_the_reason_and_adds_what_was_tried(tmp_path):
    now = int(time.time())
    empty = _ledger(tmp_path, [])
    got = B.reconcile_usage({"source": B.UNMEASURED, "reason": "no usage key"},
                            gateway_db=str(empty), models=["gpt-x"],
                            start_epoch=now - 10, end_epoch=now)
    assert got["source"] == B.UNMEASURED
    assert "no usage key" in got["reason"] and "ledger fallback" in got["reason"]


def test_a_refilled_zero_cannot_slip_through_reconcile_tokens():
    with pytest.raises(B.TokenReconciliationError):
        B.reconcile_tokens([{"instance": "i", "trial": 1,
                             "usage": {"source": "gateway", "prompt_tokens": 0,
                                       "completion_tokens": 0}}])


# ------------------------------------------------------------------ 3. evaluator invocation


def _rows(n=1):
    return [{"instance_id": f"proj__repo-{i:05d}", "repo": "proj/repo", "base_commit": "a" * 40,
             "problem_statement": "the parser drops trailing commas",
             "PASS_TO_PASS": ["proj/repo::a", "proj/repo::b"],
             "FAIL_TO_PASS": ["proj/repo::c"], "version": "3.10"} for i in range(n)]


def test_a_local_dataset_file_is_normalised_for_make_test_spec(tmp_path):
    src = tmp_path / "instances.jsonl"
    src.write_text("".join(json.dumps(r) + "\n" for r in _rows()), encoding="utf-8")

    arg, split = B.evaluator_dataset(str(src), tmp_path / "eval")
    assert split == "test"
    out = json.loads(Path(arg).read_text(encoding="utf-8"))
    assert isinstance(out[0]["PASS_TO_PASS"], str)
    assert json.loads(out[0]["PASS_TO_PASS"]) == ["proj/repo::a", "proj/repo::b"]
    assert out[0]["split"] == "test"


def test_a_huggingface_id_is_passed_through(tmp_path):
    arg, split = B.evaluator_dataset(B.DATASET, tmp_path / "eval")
    assert arg == B.DATASET and split == "test"


def test_a_missing_dataset_file_is_a_clear_error_not_a_traceback(tmp_path):
    with pytest.raises(B.BenchError):
        B.evaluator_dataset(str(tmp_path / "gone.jsonl"), tmp_path / "eval")


def test_evaluate_trial_passes_the_normalised_dataset_and_split(tmp_path, monkeypatch):
    src = tmp_path / "instances.jsonl"
    src.write_text("".join(json.dumps(r) + "\n" for r in _rows()), encoding="utf-8")
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    monkeypatch.setattr(B.subprocess, "run", fake_run)
    monkeypatch.setattr(B.shutil, "which", lambda name: "")
    B.evaluate_trial(tmp_path / "p.jsonl", run_id="r1", eval_dir=tmp_path / "eval",
                     dataset=str(src), max_workers=2, cache_level="", timeout=5)
    cmd = seen["cmd"]
    assert cmd[:3] == [sys.executable, "-m", "swebench.harness.run_evaluation"]
    assert cmd[cmd.index("--split") + 1] == "test"
    assert cmd[cmd.index("--dataset_name") + 1].endswith("dataset-normalized.json")


def test_evaluate_trial_hints_the_make_test_spec_cause(tmp_path, monkeypatch):
    out = ("Traceback (most recent call last):\n"
           '  File ".../test_spec.py", line 266, in make_test_spec\n'
           "TypeError: the JSON object must be str, bytes or bytearray, not list\n")

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", out)  # noqa: ARG001

    monkeypatch.setattr(B.subprocess, "run", fake_run)
    monkeypatch.setattr(B.shutil, "which", lambda name: "")
    ev = B.evaluate_trial(tmp_path / "p.jsonl", run_id="r2", eval_dir=tmp_path / "eval",
                          dataset=B.DATASET, max_workers=1, cache_level="", timeout=5)
    assert ev["ok"] is False
    assert "make_test_spec" in ev["hint"] and "PASS_TO_PASS" in ev["hint"]


def test_evaluator_hint_is_empty_for_an_unrelated_failure():
    assert B.evaluator_hint("docker: command not found") == ""


# ------------------------------------------------------------------ checkpoint read side


def _records():
    return [{"instance": "proj__repo-00000", "trial": 1, "infra": False,
             "usage": {"source": "gateway", "prompt_tokens": 5, "completion_tokens": 5},
             "verdict": "pass", "worker_pass": True}]


def test_checkpoint_round_trips_and_points_at_the_next_block(tmp_path):
    path = tmp_path / "cp.json"
    B.write_checkpoint(path, {"count": 1, "records": []}, records=_records(), trial=1,
                       block=2, blocks_total=5)
    got = B.read_checkpoint(path)
    assert got["exists"] is True and got["complete"] is False
    assert got["records"] == _records()
    assert got["next"] == {"trial": 1, "block": 3, "blocks_total": 5}
    assert "records" not in got["report"] and "checkpoint" not in got["report"]


def test_a_complete_checkpoint_has_no_next_block(tmp_path):
    path = tmp_path / "cp.json"
    B.write_checkpoint(path, {"count": 1}, records=_records(), trial=3, block=2,
                       blocks_total=2, complete=True)
    assert B.read_checkpoint(path)["next"] is None


def test_a_torn_checkpoint_is_refused(tmp_path):
    path = tmp_path / "cp.json"
    B.write_checkpoint(path, {"count": 1}, records=_records(), trial=1, block=1, blocks_total=2)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["records"].append({"instance": "half-written"})
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(B.BenchError):
        B.read_checkpoint(path)


def test_no_checkpoint_yet_is_an_empty_state_not_an_error(tmp_path):
    assert B.read_checkpoint(tmp_path / "absent.json") == {
        "report": {}, "records": [], "next": None, "exists": False}
    assert B.read_checkpoint("")["exists"] is False
