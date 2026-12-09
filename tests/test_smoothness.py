# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Smoothness WP3 (code evidence packs), WP4 (resume pack), WP5 (dispatch lint)."""
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agentkit import evidence, pack, resumepack, tasks
from agentkit.core import Ctx
from agentkit.tokens import estimate
from conftest import git

PY = sys.executable
KEY = "fk" + "-" + "smooth" + "3" * 20  # fake, assembled at runtime
CHECK = f"{PY} -m pytest -q -p no:cacheprovider tests"


# ---------------------------------------------------------------- WP3


@pytest.fixture
def code(tmp_path):
    (tmp_path / "net").mkdir()
    (tmp_path / "net" / "fetch.py").write_text(
        "import time\n\nRETRIES = 3\n\n\ndef fetch_with_retry(url, retries=RETRIES):\n    for i in range(retries):\n"
        "        time.sleep(0.1 * i)\n    return url\n\n\nclass Cache:\n    def get(self, key):\n        return None\n")
    (tmp_path / "net" / "parse.py").write_text("def parse_title(html):\n    return html.split('<title>')[1]\n")
    (tmp_path / "README.md").write_text("# demo\n\nfetching and parsing\n")
    return Ctx(root=tmp_path, cwd=tmp_path)


def test_python_is_chunked_by_symbol_with_line_ranges(code):
    chunks = evidence.index(code, ["net/fetch.py", "net/parse.py", "README.md"])
    syms = {c["symbol"]: (c["start"], c["end"]) for c in chunks if c["symbol"]}
    assert syms["fetch_with_retry"] == (6, 9) and syms["Cache"][0] == 12 and syms["parse_title"] == (1, 2)


def test_pack_puts_the_relevant_function_first_within_budget(code):
    out = evidence.build(code, "make fetch_with_retry back off exponentially", tokens=120,
                         files=["net/fetch.py", "net/parse.py", "README.md"])
    assert out["passages"][0] == "net/fetch.py:6-9"
    assert out["tokens"] <= 120 and "def fetch_with_retry" in out["text"]


def test_cli_writes_a_mountable_pack(ak, repo):
    (repo / "m.py").write_text("def alpha():\n    return 1\n")
    r = ak("pack", "--query", "change alpha", "--tokens", "300", "--out", "ev.md")
    assert r["ok"] and r["data"]["out"] == "ev.md" and "m.py:1-2" in r["data"]["passages"]
    assert "--doc ev.md" in r["data"]["next"] and (repo / "ev.md").read_text().startswith("# Code evidence")
    assert not ak("pack")["ok"]


# ---------------------------------------------------------------- WP5


def _args(**kw):
    base = dict(goal="fix add", check=["pytest -q"], allow=["calc.py"], budget_tokens=1000, budget_usd=None,
                budget_minutes=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_lint_names_each_missing_piece():
    assert tasks.dispatch_lint({}, _args(), "fix add") == []
    got = tasks.dispatch_lint({}, _args(check=[], allow=[], budget_tokens=None), "fix add")
    assert [g.split(":")[0] for g in got] == ["LINT-CHECK", "LINT-BUDGET", "LINT-BOUNDARIES"]
    long = "Refactor the parser so that " + "it handles more cases and " * 12
    assert any(g.startswith("LINT-STEPS") for g in tasks.dispatch_lint({}, _args(goal=long), long))
    stepped = long + "\nSteps:\n1. read parse.py\n2. edit it"
    assert not any(g.startswith("LINT-STEPS") for g in tasks.dispatch_lint({}, _args(goal=stepped), stepped))
    wide = "x " * 4000
    assert any(g.startswith("LINT-WIDE") for g in tasks.dispatch_lint({}, _args(goal=wide), wide))
    assert tasks.dispatch_lint({"tasks": {"lint": "off"}}, _args(check=[]), "fix add") == []


# ---------------------------------------------------------------- C-24 c: advisory hints

def test_lint_off_never_opens_a_decision_call(tmp_path, monkeypatch):
    """[tasks] lint=off returns before the seat, so a configured model is never called."""
    from agentkit import decision

    calls = []
    monkeypatch.setattr(decision, "seat_call", lambda *a, **k: calls.append(a) or None)
    ctx = Ctx(root=tmp_path, cwd=tmp_path)
    ctx.config = {"tasks": {"lint": "off"},
                  "decision_model": {"enabled": True, "endpoint": "http://127.0.0.1:9/v1"}}
    assert tasks.dispatch_lint(ctx.config, _args(check=[]), "fix add", ctx) == []
    assert calls == []


def test_lint_without_ctx_is_the_pre_feature_path(tmp_path, monkeypatch):
    from agentkit import decision

    monkeypatch.setattr(decision, "seat_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    a = _args(check=[], allow=[], budget_tokens=None)
    got = tasks.dispatch_lint({}, a, "fix add", None)
    assert got == tasks.dispatch_lint({}, a, "fix add") == [
        "LINT-CHECK: no --check; the verifier has nothing to run",
        "LINT-BUDGET: no explicit --budget-tokens/--budget-usd/--budget-minutes (the default applies)",
        "LINT-BOUNDARIES: no --allow paths and no boundaries in the goal"]


def _project(repo, ak, fake, extra_cfg=""):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a + b\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add, mul\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n")
    (repo / ".gitignore").write_text("__pycache__/\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    ak.env["FAKE_KEY"] = KEY
    assert ak("model", "add", "fake", "--base-url", fake.url, "--key-env", "FAKE_KEY")["ok"]
    p = repo / ".agentkit" / "config.toml"
    p.write_text(p.read_text() + "\n[worker]\nbackoff_s = 0.05\n\n[sandbox]\nmode = \"policy\"\n" + extra_cfg)


@pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")
def test_lint_is_reported_and_can_refuse(repo, ak, fake):
    _project(repo, ak, fake)
    fake.add("[LINT]", [{"call": "finish", "args": {"summary": "x"}}])
    r = ak("task", "create", "fix add [LINT]", "--check", CHECK)
    assert r["ok"] and [x.split(":")[0] for x in r["data"]["lint"]] == ["LINT-BUDGET", "LINT-BOUNDARIES"]
    cfg = repo / ".agentkit" / "config.toml"
    cfg.write_text(cfg.read_text().replace('[worker]', '[tasks]\nlint = "refuse"\n\n[worker]', 1))
    bad = ak("task", "create", "fix mul [LINT]", "--check", CHECK)
    assert not bad["ok"] and bad["error"]["code"] == "AK-LINT"
    ok = ak("task", "create", "fix mul [LINT]", "--check", CHECK, "--allow", "calc.py", "--budget-tokens", "50000")
    assert ok["ok"] and "lint" not in ok["data"]


# ---------------------------------------------------------------- WP4


def test_resume_state_from_transcript_and_git(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "a.py").write_text("x = 1\n")
    (root / "b.py").write_text("y = 1\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (root / "a.py").write_text("x = 2\n")
    tr = tmp_path / "transcript.jsonl"
    rows = [{"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "plan", "arguments": json.dumps(
        {"plan": "1. change a.py\n2. change b.py\n3. run tests"})}}]},
            {"role": "tool", "tool_call_id": "1", "content": "ok"},
            {"role": "assistant", "tool_calls": [{"id": "e", "function": {"name": "edit", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "e", "content": "{\"ok\": true}"},
            {"role": "assistant", "tool_calls": [{"id": "2", "function": {"name": "run", "arguments": '{"command": "pytest"}'}}]},
            {"role": "tool", "tool_call_id": "2", "content": "1 failed: AssertionError in test_b"}]
    tr.write_text("\n".join(json.dumps(r) for r in rows))
    st = resumepack.compute({"base": base, "reason": "token budget"}, root, tr, 7)
    assert st["files_changed"] == ["a.py"] and st["done_steps"] == ["change a.py"]
    assert st["current_step"] == "change b.py" and st["next_step"] == "run tests"
    assert "AssertionError" in st["blockers"][0] and st["stopped_because"] == "token budget"
    text = resumepack.render(st)
    assert text.startswith("RESUME PACK") and "current step: change b.py" in text and estimate(text) < 150


@pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")
def test_killed_task_resumes_with_the_pack_and_edits_in_its_first_round(repo, ak, fake):
    _project(repo, ak, fake)
    # segment 1: plans, fixes add, then runs out of budget before mul
    fake.add("[RES]", [{"call": "plan", "args": {"plan": "1. fix add in calc.py\n2. fix mul in calc.py\n3. run tests"}},
                       {"call": "edit", "args": {"path": "calc.py", "old": "return a - b", "new": "return a + b"}},
                       {"call": "read", "args": {"spec": "calc.py"}, "usage": {"prompt_tokens": 9000, "completion_tokens": 10}},
                       {"call": "read", "args": {"spec": "calc.py"}}])
    # a model that follows the resume pack edits at once (round 1 of the new session)
    fake.add("RESUME PACK", [{"call": "edit", "args": {"path": "calc.py", "old": "def mul(a, b):\n    return a + b",
                                                        "new": "def mul(a, b):\n    return a * b"}},
                              {"call": "run", "args": {"command": CHECK}}, {"call": "finish", "args": {"summary": "done"}}])
    r = ak("task", "create", "fix add and mul [RES]", "--check", CHECK, "--allow", "calc.py", "--budget-tokens", "9500")
    tid = r["data"]["id"]
    w = ak("task", "wait", tid, "--timeout", "90", "--no-report")
    assert w["data"]["done"]
    t = json.loads((repo / ".agentkit" / "tasks" / tid / "task.json").read_text())
    assert t["status"] in ("stopped", "paused", "done") and t["resume_state"]["files_changed"] == ["calc.py"]
    assert t["resume_state"]["current_step"].startswith("fix mul")
    ak("task", "resume", tid, "--budget-tokens", "200000")
    w = ak("task", "wait", tid, "--timeout", "90", "--no-report")
    t = json.loads((repo / ".agentkit" / "tasks" / tid / "task.json").read_text())
    assert t.get("verdict") == "pass", t.get("reason")
    resumed = [rq for rq in fake.requests if "RESUME PACK" in json.dumps(rq["body"].get("messages", []))]
    first = resumed[0]["body"]["messages"]
    assert sum(1 for m in first if m.get("role") == "assistant") == 0   # the pack is there before round 1
    assert "current step: fix mul in calc.py" in json.dumps(first)
    man = json.loads((repo / ".agentkit" / "tasks" / tid / "pack.json").read_text())
    assert man["resume"]["resume_pack"] is True
