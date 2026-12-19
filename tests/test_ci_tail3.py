# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the 8 CI tail part 3 failures in tests/test_m2_tasks.py.

Runs with sandbox mode = "policy" so all 8 execute without requiring bubblewrap userns.
"""
import json
import subprocess
import sys
from pathlib import Path

from conftest import git

PY = sys.executable
KEY = "fk" + "-" + "task" + "5" * 20
CHECK = f"{PY} -m pytest -q -p no:cacheprovider tests"
POLICY = '\n[sandbox]\nmode = "policy"\n'

FIX = [{"call": "read", "args": {"spec": "calc.py"}},
       {"call": "edit", "args": {"path": "calc.py", "old": "a - b", "new": "a + b"}},
       {"call": "run", "args": {"command": CHECK}},
       {"call": "finish", "args": {"summary": "fixed"}}]


def project(repo, ak, fake, cfg: str = "", context: int = 32000):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (repo / ".gitignore").write_text("__pycache__/\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    ak.env["XDG_CONFIG_HOME"] = str(repo.parent / "xdg-config")
    ak.env["FAKE_KEY"] = KEY
    r = ak("model", "add", "fake", "--base-url", fake.url, "--key-env", "FAKE_KEY",
           "--price-in", "1", "--price-out", "2", "--context", str(context))
    assert r["ok"], r
    p = repo / ".agentkit" / "config.toml"
    text = p.read_text()
    text += "\n[worker]\nbackoff_s = 0.05\n" + cfg + "\n" + POLICY
    p.write_text(text)


def create(ak, goal, *extra):
    r = ak("task", "create", goal, "--check", CHECK, *extra)
    assert r["ok"], r
    return r["data"]["id"]


def wait(ak, tid, timeout=90):
    r = ak("task", "wait", tid, "--timeout", str(timeout), "--no-report")
    assert r["data"]["done"], r
    return r["data"]["tasks"][0]


def tjson(repo, tid):
    return json.loads((repo / ".agentkit" / "tasks" / tid / "task.json").read_text())


def auto_retries(repo, tid):
    path = repo / ".agentkit" / "logs" / f"events-{tid}.jsonl"
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [e for e in events if e.get("event") == "auto_retry"]


def test_ci_tail3_lean_create(ak, repo, fake):
    project(repo, ak, fake)
    fake.add("[LEAN]", FIX)
    r = ak("task", "create", "fix add [LEAN]", "--check", CHECK)
    assert {"id", "status", "deduped", "budget"} <= set(r["data"]) and r["data"]["deduped"] is False
    assert r["data"]["language"]["summary_missing"] is True
    assert r["data"]["budget"]["minutes"] == 30
    assert r["next"].startswith("agentkit task wait " + r["data"]["id"])
    w = ak("task", "wait", r["data"]["id"], "--timeout", "90")
    d = w["data"]
    assert d["done"] and d["verdict"] == "pass" and d["changed"] == ["M calc.py"] and d["suspicious"] == []
    assert d["checks"] == [{"result": "pass", "exit": 0, "s": d["checks"][0]["s"]}]
    assert "env" not in d and "branch" not in d and "claim_untrusted" not in d and w["next"] is None
    assert len(w["_raw"]) <= 1200
    full = ak("task", "report", r["data"]["id"])["data"]
    assert {k: v for k, v in full.items()} == {k: v for k, v in d.items() if k != "done"}
    stored = json.loads((repo / ".agentkit" / "tasks" / r["data"]["id"] / "report.json").read_text(encoding="utf-8"))
    details = stored["round_details"]
    assert details and all({"round", "tokens_in", "tokens_out", "model_s", "actions"} <= set(item) for item in details)
    assert sum(item["tokens_in"] + item["tokens_out"] for item in details) == stored["cost"]["tokens"]
    assert "round_details" not in d and "round_details" not in full
    detailed = ak("task", "report", r["data"]["id"], "--details", budget=4000)["data"]
    assert detailed["round_details"] == details


def test_ci_tail3_explore_watchdog(ak, repo, fake):
    project(repo, ak, fake, cfg="explore_limit = 2\nmax_handoffs = 0\n")
    (repo / "notes.txt").write_text("".join(f"line {i}\n" for i in range(60)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "notes")
    explore = [{"call": "read", "args": {"spec": f"notes.txt:{i * 5 + 1}-{i * 5 + 5}"}} for i in range(10)]
    fake.add("[WATCHDOG]", explore)
    tid = create(ak, "fix add [WATCHDOG]")
    s = wait(ak, tid)
    assert s["status"] == "failed" and "without any edit" in s["why"], s
    assert len(fake.requests_for("[WATCHDOG]")) == 5


def test_ci_tail3_explore_nudge(ak, repo, fake):
    project(repo, ak, fake, cfg="max_handoffs = 0\n")
    (repo / "notes.txt").write_text("".join(f"line {i}\n" for i in range(40)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "notes")
    fake.add("[NUDGE]", [{"call": "read", "args": {"spec": "notes.txt:1-5"}}])
    tid = create(ak, "fix add [NUDGE]")
    s = wait(ak, tid)
    reqs = fake.requests_for("[NUDGE]")
    nudged = [i for i, r in enumerate(reqs) if "Write your changes now" in json.dumps(r["body"]["messages"])]
    assert nudged, "explore nudge never fired before the task stopped"
    assert s["status"] == "failed" and "stuck" in s["why"], s


def test_ci_tail3_rounds_worker_auto_retries(ak, repo, fake):
    project(repo, ak, fake, cfg="max_rounds = 4\nmax_handoffs = 1\n")
    (repo / "notes.txt").write_text("".join(f"line {i}\n" for i in range(60)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "notes")
    explore = [{"call": "read", "args": {"spec": f"notes.txt:{i * 5 + 1}-{i * 5 + 5}"}} for i in range(12)]
    fake.add("[ROUNDS]", explore)
    tid = create(ak, "fix add [ROUNDS]")
    s = wait(ak, tid)
    assert s["status"] == "failed" and s["stopped"] == "stuck" and "without any edit" in s["why"], s
    assert tjson(repo, tid).get("auto_retries") == 1


def test_ci_tail3_retry_rounds_floor(ak, repo, fake):
    project(repo, ak, fake, cfg="max_handoffs = 2\n")
    (repo / "notes.txt").write_text("".join(f"line {i}\n" for i in range(60)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "notes")
    explore = [{"call": "read", "args": {"spec": f"notes.txt:{i * 5 + 1}-{i * 5 + 5}"}} for i in range(12)]
    fake.add("[FLOOR40]", explore)
    tid = create(ak, "fix add [FLOOR40]")
    wait(ak, tid)
    evs = auto_retries(repo, tid)
    assert [(e.get("retry"), e.get("stopped"), e.get("max_rounds")) for e in evs] == [
        (1, "stuck", None),
        (2, "stuck", None),
    ]


def test_ci_tail3_retry_rounds_floor_small_budget(ak, repo, fake):
    project(repo, ak, fake, cfg="max_rounds = 10\nmax_handoffs = 1\n")
    (repo / "notes.txt").write_text("".join(f"line {i}\n" for i in range(60)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "notes")
    explore = [{"call": "read", "args": {"spec": f"notes.txt:{i * 5 + 1}-{i * 5 + 5}"}} for i in range(12)]
    fake.add("[FLOOR10]", explore)
    tid = create(ak, "fix add [FLOOR10]")
    wait(ak, tid)
    evs = auto_retries(repo, tid)
    assert [(e.get("retry"), e.get("stopped"), e.get("max_rounds")) for e in evs] == [
        (1, "stuck", None),
    ]


def test_ci_tail3_context_compaction(ak, repo, fake):
    project(repo, ak, fake, context=3000)
    (repo / "big.py").write_text("".join(f"VALUE_{i} = {i}  # filler line to make the file large\n" for i in range(300)))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "big")
    reads = [{"call": "read", "args": {"spec": f"big.py:{1 + 40 * i}-{40 + 40 * i}"}} for i in range(5)]
    fake.add("[COMPACT]", reads + FIX)
    tid = create(ak, "fix add [COMPACT]")
    s = wait(ak, tid)
    assert s["verdict"] == "pass"
    assert tjson(repo, tid)["compactions"] >= 1
    reqs = fake.requests_for("[COMPACT]")
    last = reqs[-1]["body"]["messages"]
    assert "fix add [COMPACT]" in last[0]["content"] and "PROJECT MEMORY" in last[0]["content"]
    assert any("[folded]" in str(m.get("content")) for m in last)
    est = (len(json.dumps(last)) + len(json.dumps(reqs[-1]["body"]["tools"]))) // 4
    assert est < 3000 * 0.85


def test_ci_tail3_auto_memory(ak, repo, fake):
    project(repo, ak, fake)
    fake.add("[MEMPASS]", FIX)
    fake.add("[MEMFAIL]", [{"call": "finish", "args": {"summary": "all good"}}])
    t1 = create(ak, "fix add [MEMPASS]")
    wait(ak, t1)
    assert not ak("memory", "show", "model-stats")["ok"]
    ak("task", "accept", t1)
    stats = ak("memory", "show", "model-stats")["data"]["body"]
    assert "fake | bugfix: 1 pass / 0 fail" in stats
    t2 = create(ak, "fix add [MEMFAIL]")
    assert wait(ak, t2)["verdict"] == "fail"
    ak("task", "reject", t2, "checks failed")
    stats = ak("memory", "show", "model-stats")["data"]["body"]
    assert "fake | bugfix: 1 pass / 0 fail" in stats
    assert not ak("memory", "show", f"outcome-{t2}")["ok"]
