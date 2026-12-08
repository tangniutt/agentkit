# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Prompt condenser: slice plans + gated sequential dispatch (offline, scripted fake model)."""
import json
import os
import sys

import pytest

from conftest import git

PY = sys.executable
KEY = "fk" + "-" + "plan" + "7" * 20  # fake, assembled at runtime
pytestmark = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")
HDR = "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
T_ADD = f"{PY} -m pytest -q -p no:cacheprovider tests/test_add.py"
T_SUB = f"{PY} -m pytest -q -p no:cacheprovider tests/test_sub.py"
T_ALL = f"{PY} -m pytest -q -p no:cacheprovider tests"


def _project(repo, ak, fake):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a + b\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_add.py").write_text(HDR + "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (repo / "tests" / "test_sub.py").write_text(HDR + "from calc import sub\n\n\ndef test_sub():\n    assert sub(5, 3) == 2\n")
    (repo / ".gitignore").write_text("__pycache__/\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    ak.env["FAKE_KEY"] = KEY
    assert ak("model", "add", "fake", "--base-url", fake.url, "--key-env", "FAKE_KEY")["ok"]
    p = repo / ".agentkit" / "config.toml"
    p.write_text(p.read_text() + "\n[worker]\nbackoff_s = 0.05\n\n[sandbox]\nmode = \"policy\"\n")
    fake.add("[S1]", [{"call": "create", "args": {"path": "EVIDENCE.md",
                                                  "content": "calc.py:2 - add returns a - b\ncalc.py:6 - sub returns a + b\n"}},
                      {"call": "finish", "args": {"summary": "evidence map written"}}])
    fake.add("[S2]", [{"call": "edit", "args": {"path": "calc.py", "old": "return a - b", "new": "return a + b"}},
                      {"call": "run", "args": {"command": T_ADD}},
                      {"call": "finish", "args": {"summary": "add fixed"}}])
    fake.add("[S3]", [{"call": "edit", "args": {"path": "calc.py", "old": "def sub(a, b):\n    return a + b",
                                                "new": "def sub(a, b):\n    return a - b"}},
                      {"call": "finish", "args": {"summary": "sub fixed"}}])
    fake.add("[S4]", [{"call": "run", "args": {"command": T_ALL}}, {"call": "finish", "args": {"summary": "all green"}}])
    fake.add("[BAD]", [{"call": "finish", "args": {"summary": "I fixed it (I did not)"}}])


def _plan(ak, *slices):
    pid = ak("plan", "create", "fix calc", "--context", "calc.py has two sign bugs")["data"]["id"]
    for goal, kind, checks, extra in slices:
        argv = ["plan", "add", pid, "--goal", goal, "--kind", kind]
        for c in checks:
            argv += ["--check", c]
        r = ak(*argv, *extra)
        assert r["ok"], r
    return pid


def test_sliced_plan_runs_gated_in_order_and_carries_only_artifacts(repo, ak, fake):
    _project(repo, ak, fake)
    pid = _plan(ak,
                ("map the two bugs [S1]", "survey", [], []),
                ("fix add() [S2]", "build", [T_ADD], ["--allow", "calc.py"]),
                ("fix sub() [S3]", "build", [T_SUB], ["--allow", "calc.py"]),
                ("all tests pass together [S4]", "integration", [T_ALL], []))
    shown = ak("plan", "show", pid, "--slice", "2")["data"]
    assert shown["measure"]["tokens"] > 0 and "SLICE 2/4" in shown["prompt"]
    r = ak("plan", "run", pid, "--timeout", "240")
    assert r["ok"] and r["data"]["status"] == "done", r
    plan = json.loads((repo / ".agentkit" / "plans" / f"{pid}.json").read_text())
    assert [s["status"] for s in plan["slices"]] == ["accepted"] * 4
    assert plan["evidence_map"] == ["calc.py:2 - add returns a - b", "calc.py:6 - sub returns a + b"]
    assert (repo / "calc.py").read_text().count("return a + b") == 1 and "return a - b" in (repo / "calc.py").read_text()
    # slice 2 started fresh: its first request carries the evidence map, none of slice 1's conversation
    s2 = json.dumps(fake.requests_for("[S2]")[0]["body"]["messages"])
    assert "calc.py:2 - add returns a - b" in s2
    assert "[S1]" not in s2 and "evidence map written" not in s2
    s3 = json.dumps(fake.requests_for("[S3]")[0]["body"]["messages"])
    assert "relay card" in s3 and "calc.py" in s3 and "[S2]" not in s3 and "add fixed" not in s3
    events = [h["event"] for h in plan["history"]]
    assert events.count("accepted") == 4 and "slice_failed" not in events


def test_a_failing_slice_never_opens_the_gate_and_halts_after_two_retries(repo, ak, fake):
    _project(repo, ak, fake)
    pid = _plan(ak,
                ("pretend to fix add [BAD]", "build", [T_ADD], ["--allow", "calc.py"]),
                ("all tests pass together [S4]", "integration", [T_ALL], []))
    r = ak("plan", "run", pid, "--timeout", "240")
    assert r["ok"] and r["data"]["status"] == "halted", r
    plan = json.loads((repo / ".agentkit" / "plans" / f"{pid}.json").read_text())
    first, last = plan["slices"]
    assert first["status"] == "halted" and first["attempts"] == 3 and len(set(first["task_ids"])) == 3
    assert last["status"] == "pending" and last["attempts"] == 0        # the gate never opened
    assert not fake.requests_for("[S4]")


def test_over_budget_slice_is_flagged_before_dispatch(repo, ak, fake):
    _project(repo, ak, fake)
    cfg = repo / ".agentkit" / "config.toml"
    cfg.write_text(cfg.read_text() + "\n[plans]\nslice_prompt_tokens = 50\nrefuse_over_budget = true\n")
    pid = _plan(ak, ("fix add() [S2] " + "with lots of words " * 40, "build", [T_ADD], []))
    m = ak("plan", "show", pid, "--slice", "1")["data"]["measure"]
    assert m["lint"][0].startswith("AK-PLAN-BUDGET")
    r = ak("plan", "run", pid, "--once")
    assert not r["ok"] and r["error"]["code"] == "AK-PLAN"
    assert not fake.requests_for("[S2]")


def test_copy_reuses_slice_shapes_and_bad_input_is_refused(repo, ak, fake):
    _project(repo, ak, fake)
    pid = _plan(ak, ("fix add() [S2]", "build", [T_ADD], []))
    cp = ak("plan", "create", "again", "--from", pid)["data"]
    assert cp["status"] == "draft" and len(cp["slices"]) == 1 and cp["id"] != pid
    assert ak("plan", "add", pid, "--goal", "no check")["error"]["code"] == "AK-VERIFY-NOCHECK"
    assert ak("plan", "show", "p000000")["error"]["code"] == "AK-PLAN"
    assert ak("plan", "show")["data"]["total"] == 2
    long = ak("plan", "create", "x", "--context", "a\nb\nc")
    assert not long["ok"] and long["error"]["code"] == "AK-USAGE"
