# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 5b: TDD evidence on verify (red on base for the right reason, green on diff).

Opt-in (``acceptance.tdd`` frozen at create from ``task create --tdd`` / ``[tasks] tdd_evidence``);
absent = verify output unchanged. Offline, no worker process: the task record is written directly
like ``test_task_acceptance_unit.py`` does.
"""
import json
import subprocess
import sys

from conftest import git
from agentkit import tasks

CHECK = f"{sys.executable} -m pytest -q -p no:cacheprovider tests"
PATHFIX = "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"


def _repo(repo, with_test=True):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    if with_test:
        (repo / "tests" / "test_calc.py").write_text(
            PATHFIX + "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    else:
        (repo / "tests" / "test_smoke.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n.agentkit/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()


def _task(repo, base, tdd=True, baseline_must_fail=True):
    tid = "t5bdd01"
    wt = repo / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-q", "-b", f"agentkit/{tid}", str(wt), base)
    d = repo / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True)
    acceptance = {"checks": [CHECK], "allow": [], "baseline_must_fail": baseline_must_fail}
    if tdd:
        acceptance["tdd"] = True
    task = {
        "id": tid, "goal": "fix add", "checks": [CHECK], "allow": [], "model": "fake", "tier": "low",
        "budget": {"tokens": 1000, "usd": 0, "minutes": 5}, "hash": "h", "base": base,
        "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "status": "verifying",
        "worker_status": "submitted", "created": 1, "rounds": 1, "tokens": 10, "usd": 0.0,
        "acceptance": acceptance, "acceptance_sha256": tasks._acceptance_sha(acceptance),
    }
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")
    return tid, wt


def test_red_for_the_right_reason_then_green_passes_with_evidence(repo):
    base = _repo(repo)
    tid, wt = _task(repo, base)
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    assert rep["verdict"] == "pass", rep
    ev = rep["tdd"]
    assert ev["result"] == "ok" and ev["green"] is True and ev["red_run"] == "baseline"
    assert [r["reason"] for r in ev["red"]] == ["right"] and ev["red"][0]["log"]
    receipt = json.loads((repo / ".agentkit" / "tasks" / tid / "receipt.json").read_text())
    red = [c for c in receipt["checks"] if c.get("phase") == "tdd_red"]
    assert red and red[0]["log_sha256"]


def test_worker_added_test_is_overlaid_on_base_and_red_for_the_right_reason(repo):
    base = _repo(repo, with_test=False)
    tid, wt = _task(repo, base, baseline_must_fail=False)
    (wt / "tests" / "test_add.py").write_text(
        PATHFIX + "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    # the TDD evidence is clean; the verdict is still needs_review because the existing anti-cheat
    # guard flags a worker-written file under the checked test dir -- TDD never relaxes that guard
    assert rep["verdict"] == "needs_review", rep
    assert [f["flag"] for f in rep["suspicious"]] == ["check_script_modified"]
    assert rep["tdd"]["result"] == "ok" and rep["tdd"]["overlay"] == ["tests/test_add.py"]
    assert rep["tdd"]["red_run"] == "baseline+tests" and "tests/test_add.py" in rep["tdd"]["targets"]


def test_red_for_the_wrong_reason_fails_closed_into_needs_review(repo):
    base = _repo(repo, with_test=False)
    tid, wt = _task(repo, base, baseline_must_fail=False)
    # the new test imports a function that does not exist on the base: an ImportError, not a red test
    (wt / "tests" / "test_mul.py").write_text(
        PATHFIX + "from calc import mul\n\ndef test_mul():\n    assert mul(2, 3) == 6\n", encoding="utf-8")
    (wt / "calc.py").write_text("def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a * b\n",
                                encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    assert rep["tdd"]["result"] == "wrong_reason", rep["tdd"]
    assert rep["verdict"] == "needs_review"
    assert any(f["flag"] == "tdd_evidence" and f["why"] == "wrong_reason" for f in rep["suspicious"])


def test_no_red_evidence_fails_closed(repo):
    base = _repo(repo, with_test=False)
    tid, wt = _task(repo, base, baseline_must_fail=False)
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    assert rep["tdd"]["result"] == "no_red"
    assert rep["verdict"] == "needs_review"


def test_off_by_default_report_has_no_tdd_key(repo):
    base = _repo(repo)
    tid, wt = _task(repo, base, tdd=False)
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    assert rep["verdict"] == "pass" and "tdd" not in rep
    receipt = json.loads((repo / ".agentkit" / "tasks" / tid / "receipt.json").read_text())
    assert not any(c.get("phase") == "tdd_red" for c in receipt["checks"])


def test_classifier_rules():
    from agentkit import tdd as T

    tg = ["tests/test_calc.py", "test_calc.py"]
    assert T.classify({"result": "invalid"}, "/nonexistent", tg) == "wrong"
    assert T.classify({"result": "fail", "exit": 5}, "/nonexistent", tg) == "wrong"
    assert T.classify({"result": "fail", "exit": 1, "why": "FAILED tests/test_calc.py::test_add - assert 1 == 5"},
                      "/nonexistent", tg) == "right"
    assert T.classify({"result": "fail", "exit": 1, "why": "FAILED tests/test_other.py::t - assert 0"},
                      "/nonexistent", tg) == "wrong"     # red, but not the targeted test
    assert T.classify({"result": "fail", "exit": 2, "why": "ERROR collecting tests/test_calc.py ImportError"},
                      "/nonexistent", tg) == "wrong"


import os  # noqa: E402

import pytest  # noqa: E402

POLICY = '[sandbox]\nmode = "policy"\n'


@pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")
def test_task_create_tdd_flag_and_config_freeze_acceptance(repo, ak, fake):
    from test_m2_tasks import project, tjson

    project(repo, ak, fake, cfg=POLICY)
    plain = ak("task", "create", "fix add in calc.py", "--check", "true")
    assert plain["ok"], plain
    assert "tdd" not in tjson(repo, plain["data"]["id"])["acceptance"]
    on = ak("task", "create", "fix add in calc.py", "--check", "true", "--tdd")
    assert on["ok"] and on["data"]["id"] != plain["data"]["id"]          # not deduped onto the plain task
    t = tjson(repo, on["data"]["id"])
    assert t["acceptance"]["tdd"] is True
    assert t["acceptance_sha256"] == tasks._acceptance_sha(t["acceptance"])


def test_tdd_config_key_is_validated():
    from agentkit.config import config_problems

    assert not config_problems({"tasks": {"tdd_evidence": True, "handoff_v2": False}})
    assert config_problems({"tasks": {"tdd_evidence": "yes"}})
