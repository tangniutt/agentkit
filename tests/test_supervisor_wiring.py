# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Fix C part 2b (issue #34): the stall supervisor wired into the task record.

Fake clock (``now`` is passed in), fake kill/resume callables and tmp_path
directories: no real worker process and no model is involved.
"""
import json
import subprocess

import pytest

from agentkit import tasks as T


TID = "tabc123"
NOW = 10_000.0


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _isolated_user_config(monkeypatch):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")


def _make_task(root, **overrides):
    wt = root / ".agentkit" / "worktrees" / TID
    wt.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", cwd=wt)
    _git("config", "user.email", "t@example.com", cwd=wt)
    _git("config", "user.name", "t", cwd=wt)
    (wt / "a.txt").write_text("start\n")
    _git("add", "-A", cwd=wt)
    _git("commit", "-q", "-m", "init", cwd=wt)
    d = T.tpath(root, TID)
    d.mkdir(parents=True, exist_ok=True)
    (d / "transcript.jsonl").write_text("frozen\n")
    task = {
        "id": TID, "status": "running", "pid": 999_999, "started": NOW - 61,
        "goal": "x", "rounds": 0, "backend": "builtin",
        "worktree": str(wt.relative_to(root)),
    }
    task.update(overrides)
    (d / "task.json").write_text(json.dumps(task))
    return d / "task.json"


def _saved(root):
    return json.loads((root / ".agentkit" / "tasks" / TID / "task.json").read_text())


@pytest.fixture
def root(tmp_path):
    return tmp_path


class _Spy:
    def __init__(self):
        self.killed = []
        self.resumed = []

    def kill(self, pid):
        self.killed.append(pid)

    def resume(self, ctx, args):
        self.resumed.append(list(args.ids))
        return {"id": args.ids[0]}


def test_frozen_segment_past_2x_is_killed_and_resumed(root):
    _make_task(root, started=NOW - 61)  # baseline 1 round * 30 s -> stall window 60 s
    spy = _Spy()
    out = T.supervise_one(root, T.load(root, TID), NOW, kill=spy.kill, resume_fn=spy.resume)
    assert out["verdict"] == "stalled"
    assert spy.killed == [999_999]
    assert spy.resumed == [[TID]]
    saved = _saved(root)
    assert saved["supervisor_resumes"] == 1


def test_slow_but_growing_segment_is_never_killed(root):
    stored = {"transcript_bytes": 1, "transcript_mtime": 1.0, "diff_fingerprint": "old"}
    _make_task(root, started=NOW - 10_000, supervisor_snapshot=stored,
               supervisor_last_growth=NOW - 10_000)
    spy = _Spy()
    out = T.supervise_one(root, T.load(root, TID), NOW, kill=spy.kill, resume_fn=spy.resume)
    assert out["verdict"] == "growing"
    assert spy.killed == []
    assert spy.resumed == []
    assert _saved(root)["status"] == "running"


def test_third_stall_fails_with_evidence_after_two_resumes(root):
    _make_task(root, started=NOW - 61, supervisor_resumes=2, supervisor_last_growth=NOW - 61)
    spy = _Spy()
    out = T.supervise_one(root, T.load(root, TID), NOW, kill=spy.kill, resume_fn=spy.resume)
    assert out["verdict"] == "stalled"
    assert spy.killed == [999_999]
    assert spy.resumed == []  # the cap forbids a third resume
    saved = _saved(root)
    assert saved["status"] == "failed"
    assert saved["error_code"] == "AK-STALL"
    assert saved["supervisor_resumes"] == 2
    ev = saved["stall_evidence"]
    assert ev["detected_at"] == pytest.approx(NOW)
    assert ev["frozen_fingerprint"]
    assert ev["baseline_seconds"] > 0


def test_documented_backoff_is_never_killed(root):
    _make_task(root, started=NOW - 10_000, supervisor_last_growth=NOW - 10_000,
               backoff_until=NOW + 1_000)
    spy = _Spy()
    out = T.supervise_one(root, T.load(root, TID), NOW, kill=spy.kill, resume_fn=spy.resume)
    assert out["verdict"] == "waiting"
    assert spy.killed == []
    assert spy.resumed == []
    assert _saved(root)["status"] == "running"
