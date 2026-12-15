# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Inventory tests: zero-change self-exit guard (auto-resume once).

Evidence (real task t9ec52f, 2026-12-15): worker explored 59 rounds, ended its own session
with ZERO file changes; verdict honestly fail. The zero-edit brake (0.3.8) only steers
mid-run; it cannot stop a worker that simply exits. Here the supervisor resumes such a
terminal run ONCE with a steering brief, records a visible ``zero_change_resume`` event,
and a second zero-change terminal stands (structural cap, default 1 -- never a loop). A
zero-change run whose check passes is untouched.

Must fail on pristine 0.3.13: ``tasks.zero_change_guard`` / ``supervisor.zero_change_decision``
do not exist there.
"""
import json
import os
from pathlib import Path

import pytest

from agentkit import supervisor as SV
from agentkit import tasks as T

pytestmark = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")


TID = "tabc123"
NOW = 10_000.0


@pytest.fixture(autouse=True)
def _isolated_user_config(monkeypatch):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")


@pytest.fixture
def root(tmp_path):
    d = T.tpath(tmp_path, TID)
    d.mkdir(parents=True, exist_ok=True)
    return tmp_path


def _terminal_task(root, **overrides):
    """A task as the verifier leaves it: done, verdict fail, nothing changed."""
    task = {
        "id": TID, "status": "done", "state": "failed", "verdict": "fail",
        "error_code": "AK-VERIFY-FAIL", "goal": "make add work", "goal_original": "make add work",
        "worktree": f".agentkit/worktrees/{TID}", "base": "abc", "branch": f"agentkit/{TID}",
        "created": NOW - 100, "rounds": 59, "tokens": 100, "tokens_in": 80, "tokens_out": 20,
        "usd": 0.0, "worker_s": 12.0, "resumes": 0, "model": "fake", "backend": "builtin",
    }
    task.update(overrides)
    T.save(root, task)
    return task


def _report(verdict="fail", changed=None):
    return {"task": TID, "verdict": verdict, "changed": list(changed or []), "checks": []}


def _saved(root):
    return T.load(root, TID)


def _events(root, name):
    p = root / ".agentkit" / "logs" / f"events-{TID}.jsonl"
    if not p.exists():
        return []
    rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [r for r in rows if r.get("event") == name]


@pytest.fixture
def scheduled(monkeypatch):
    calls = []
    monkeypatch.setattr(T, "schedule", lambda r: calls.append(r))
    return calls


def test_zero_change_fail_triggers_exactly_one_resume(root, scheduled):
    _terminal_task(root)
    out = T.zero_change_guard(root, TID, _report(), cfg={})
    assert out and out["event"] == "zero_change_resume"
    saved = _saved(root)
    assert saved["status"] == "queued", "the unchanged failed run is queued again"
    assert saved["zero_change_resumes"] == 1
    assert saved["resumes"] == 1
    assert "STEER:" in saved["goal"] and saved["steering"]
    assert "10 tool calls" in saved["steering"][-1] and "test file" in saved["steering"][-1]
    assert saved.get("verdict") is None and saved.get("error_code") is None
    assert saved["prior"]["rounds"] == 59 and saved["prior"]["tokens_in"] == 80
    assert scheduled, "the guard relaunches through schedule()"
    events = _events(root, "zero_change_resume")
    assert len(events) == 1 and events[0]["zero_change_resumes"] == 1
    assert events[0]["verdict"] == "fail"


def test_second_zero_change_terminal_does_not_resume(root, scheduled):
    _terminal_task(root)
    assert T.zero_change_guard(root, TID, _report(), cfg={})
    # The resumed run ends the same way: zero changes, check fails again.
    again = _saved(root)
    again.update(status="done", state="failed", verdict="fail", error_code="AK-VERIFY-FAIL")
    T.save(root, again)
    assert T.zero_change_guard(root, TID, _report(), cfg={}) is None
    saved = _saved(root)
    assert saved["status"] == "done" and saved["verdict"] == "fail", "verdict fail stands"
    assert saved["zero_change_resumes"] == 1, "the cap is structural: no second auto-resume"
    assert len(_events(root, "zero_change_resume")) == 1


def test_zero_change_pass_is_untouched(root, scheduled):
    _terminal_task(root, verdict="pass", state="passed", error_code=None)
    assert T.zero_change_guard(root, TID, _report("pass")) is None
    saved = _saved(root)
    assert saved["status"] == "done" and saved["verdict"] == "pass"
    assert not saved.get("zero_change_resumes") and not scheduled
    assert not _events(root, "zero_change_resume")
    # The report's verdict is authoritative: even a record still reading failed (a stale write
    # between verify and this hook) must not be requeued when the check really passed.
    _terminal_task(root, verdict="pass", state="failed")
    assert T.zero_change_guard(root, TID, _report("pass")) is None
    assert not _saved(root).get("zero_change_resumes")


def test_changed_failure_is_not_a_zero_change_run(root, scheduled):
    """A run that DID edit files and failed is an ordinary failure: no steering resume."""
    _terminal_task(root)
    assert T.zero_change_guard(root, TID, _report("fail", changed=["M calc.py"])) is None
    assert _saved(root)["status"] == "done"
    assert not scheduled


def test_cap_is_config_and_zero_disables(root, scheduled):
    _terminal_task(root)
    assert T.zero_change_guard(root, TID, _report(), cfg={"tasks": {"zero_change_resumes": 0}}) is None
    assert _saved(root)["status"] == "done"
    assert not _events(root, "zero_change_resume")


def test_budget_stop_is_never_auto_resumed(root, scheduled):
    _terminal_task(root, stopped="budget", error_code="AK-BUDGET")
    assert T.zero_change_guard(root, TID, _report(), cfg={}) is None
    assert _saved(root)["status"] == "done"


def test_decision_is_pure_and_capped():
    assert SV.zero_change_decision({}, changed=False, verdict="fail", cap=1)["action"] == "resume"
    assert SV.zero_change_decision({"zero_change_resumes": 1}, changed=False, verdict="fail",
                                   cap=1)["action"] == "none"
    assert SV.zero_change_decision({}, changed=True, verdict="fail", cap=1)["action"] == "none"
    assert SV.zero_change_decision({}, changed=False, verdict="pass", cap=1)["action"] == "none"
    assert SV.zero_change_decision({}, changed=False, verdict="needs_review", cap=1)["action"] == "none"
    two = SV.zero_change_decision({}, changed=False, verdict="fail", cap=2)
    assert two == {"action": "resume", "zero_change_resumes": 1, "steer": SV.ZERO_CHANGE_STEER}


def test_readonly_role_is_never_pressed_to_edit(root, scheduled):
    """An explore/review helper exiting with no diff is its normal result, not a zero-edit run."""
    _terminal_task(root, dispatch_role="explore")
    assert T.zero_change_guard(root, TID, _report(), cfg={}) is None
    assert _saved(root)["status"] == "done"


def test_cap_is_a_config_value_with_a_safe_default():
    """``[tasks] zero_change_resumes`` is structural: default 1, 0 disables, bad values fall back."""
    from agentkit.config import task_settings

    assert task_settings({})["zero_change_resumes"] == 1
    assert task_settings({"tasks": {"zero_change_resumes": 3}})["zero_change_resumes"] == 3
    assert task_settings({"tasks": {"zero_change_resumes": 0}})["zero_change_resumes"] == 0
    assert task_settings({"tasks": {"zero_change_resumes": -1}})["zero_change_resumes"] == 1
    assert task_settings({"tasks": {"zero_change_resumes": "x"}})["zero_change_resumes"] == 1


def test_terminal_state_is_never_written_before_the_requeue(root, scheduled, monkeypatch):
    """Atomicity: the runner never persists `done/fail` first. If it did, a `task wait` poll
    could see a terminal verdict that is about to be auto-resumed."""
    _terminal_task(root)
    written = []
    real = T.update_state

    def spy(r, tid, state, **kw):
        written.append(state)
        return real(r, tid, state, **kw)

    monkeypatch.setattr(T, "update_state", spy)
    out = T.zero_change_guard(root, TID, _report(), cfg={}, final_fields={"worker_status": "submitted"})
    assert out and not written, "the guard must requeue without a prior terminal write"
    saved = _saved(root)
    assert saved["status"] == "queued" and saved["zero_change_resumes"] == 1
    # The caller then skips its own terminal write; an observer sees `queued`, never `failed`.
    assert saved.get("verdict") is None
    # Without final_fields (an observer caller on a record already reading failed) it still works.
    again = _saved(root)
    again.update(status="done", state="failed", verdict="fail", zero_change_resumes=0)
    T.save(root, again)
    assert T.zero_change_guard(root, TID, _report("fail"), cfg={})


# ---------------------------------------------------------------- end to end at the real boundary

_DRIVER = r'''
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])          # the checkout under test, not an installed copy
from agentkit import tasks as T
import agentkit.worker as W

class FakeWorker:
    runs = 0
    def __init__(self, *a, **k):
        self.rounds = 0; self.last_component = "worker"; self.last_step = 0
        self.denied = []; self.deferred = None
    def capabilities(self):
        return {}
    def run(self, brief, resume=None):
        FakeWorker.runs += 1
        self.rounds = 3
        return W.Outcome("submitted", "worker called finish", claim="gave up")
    def stats(self):
        return {"rounds": self.rounds, "tokens_in": 10, "tokens_out": 5, "usd": 0.0, "compactions": 0,
                "repairs": 0, "compression": None, "round_details": [], "image_tokens_estimated": 0,
                "cost_known": True}

root, tid = Path(sys.argv[2]), sys.argv[3]
scheduled = []
W.Worker = FakeWorker
W.resume_context = lambda *a, **k: ""
T.schedule = lambda r: scheduled.append(1)
T.run_task(root, tid)
first = T.load(root, tid)
T.run_task(root, tid)                    # the queued auto-resume runs as its own segment
second = T.load(root, tid)
print(json.dumps({"first": {k: first.get(k) for k in ("status", "verdict", "zero_change_resumes", "steering")},
                  "second": {k: second.get(k) for k in ("status", "verdict", "zero_change_resumes")},
                  "runs": FakeWorker.runs, "scheduled": len(scheduled)}))
'''


def _dispatch_repo(repo):
    """A git repo with a real failing check, a task worktree and the task record the runner
    needs. ``run_task`` is driven in a CHILD process: it chdirs and scrubs the environment,
    and the detached runner would spawn ``python -I`` (which ignores PYTHONPATH and imports
    an installed copy instead of this checkout).

    Commits here are throwaway fixtures under ``tmp_path``; an AgentKit worker's commit-guard
    (``GIT_CONFIG_*`` pointing at refusing hooks) is irrelevant to them and is dropped, exactly
    as ``conftest.git`` does, so the test behaves the same inside a worker as outside one.
    """
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
                       check=True, capture_output=True, env=env)

    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n.agentkit/\n", encoding="utf-8")
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n[sandbox]\nmode = "policy"\n',
        encoding="utf-8")
    check = f"{sys.executable} -m pytest -q -p no:cacheprovider tests"
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True, env=env).stdout.strip()
    wt = repo / ".agentkit" / "worktrees" / TID
    wt.parent.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "worktree", "add", "-q",
                    "-b", f"agentkit/{TID}", str(wt), base], check=True, capture_output=True, env=env)
    acc = {"checks": [check], "allow": [], "baseline_must_fail": True}
    T.save(repo, {"id": TID, "status": "queued", "goal": "make add work", "goal_original": "make add work",
                  "checks": [check], "allow": [], "model": "fake", "tier": "low", "created": 1,
                  "rounds": 0, "tokens": 0, "tokens_in": 0, "tokens_out": 0, "usd": 0.0,
                  "base": base, "branch": f"agentkit/{TID}", "worktree": f".agentkit/worktrees/{TID}",
                  "backend": "builtin", "budget": {"tokens": 0, "usd": 0, "minutes": 5},
                  "acceptance": acc, "acceptance_sha256": T._acceptance_sha(acc), "dispatch_role": "write"})
    return wt


def test_end_to_end_run_boundary_resumes_once_and_then_stands(repo, tmp_path):
    """The real terminal boundary of ``run_task``: the first unchanged failure is requeued
    with the steer and a visible event; the second unchanged failure stands (verdict fail)."""
    import os
    import subprocess
    import sys

    checkout = str(Path(__file__).resolve().parent.parent)
    _dispatch_repo(repo)
    driver = tmp_path / "drive_run_task.py"
    driver.write_text(_DRIVER, encoding="utf-8")
    env = {**os.environ, "AGENTKIT_USER_CONFIG_SNAPSHOT": "{}"}
    for k in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
        env.pop(k, None)
    r = subprocess.run([sys.executable, str(driver), checkout, str(repo), TID],
                       capture_output=True, text=True, env=env, cwd=str(repo), timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["first"]["status"] == "queued" and out["first"]["zero_change_resumes"] == 1
    assert out["first"].get("verdict") is None and out["first"]["steering"]
    assert out["second"]["status"] == "done" and out["second"]["verdict"] == "fail"
    assert out["second"]["zero_change_resumes"] == 1, "no second auto-resume: the cap is structural"
    assert out["runs"] == 2, "exactly two segments ran (original + one auto-resume)"
    assert out["scheduled"] >= 1, "the guard relaunches the resumed task"
    assert len(_events(repo, "zero_change_resume")) == 1

