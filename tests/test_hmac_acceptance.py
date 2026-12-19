# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""HMAC acceptance isolation: task records carry MACs, never the manager secret.

The worker marker (P0-B) is still the first gate. These tests pin the second one: knowing
or editing a task record cannot retarget an accept to another task, actor, or decision.
"""
from __future__ import annotations

import json

import pytest

from agentkit import acceptance, tasks
from agentkit.core import AKError

MARKER = tasks.WORKER_TASK_ENV
ACTORS = ("system", "human", "plan")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "manager-home"
    monkeypatch.setenv("AGENTKIT_HOME", str(h))
    monkeypatch.setattr(tasks, "_land_task_changes", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "learn", lambda *a, **k: None)
    return h


def _task(root, tid, verdict="pass"):
    d = root / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True, exist_ok=True)
    rep = {"verdict": verdict, "suspicious": [], "changed": ["M calc.py"],
           "checks": [{"name": "pytest", "result": "pass"}]}
    (d / "report.json").write_text(json.dumps(rep), encoding="utf-8")
    (d / "receipt.json").write_text(json.dumps(rep), encoding="utf-8")
    t = {"id": tid, "status": "done", "verdict": verdict, "accepted": False, "model": "fake",
         "type": "bugfix", "goal": "fix add", "rounds": 1, "tokens": 10,
         "acceptance": {"checks": ["python -m pytest -q"], "allow": [], "baseline_must_fail": False},
         "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "base": "HEAD"}
    tasks.save(root, t)
    return t


def _root(tmp_path):
    root = tmp_path / "repo"
    (root / ".agentkit" / "tasks").mkdir(parents=True)
    return root


def test_secret_round_trips_even_when_random_bytes_end_in_whitespace(home, monkeypatch):
    raw_key = b"K" * 31 + b"\n"
    monkeypatch.setattr(acceptance.secrets, "token_bytes", lambda n: raw_key)
    first = acceptance._secret()
    second = acceptance._secret()
    assert first == second == raw_key
    stored = (home / "accept.secret").read_bytes().strip()
    assert len(stored) == 64 and bytes.fromhex(stored.decode("ascii")) == raw_key


def test_manager_accept_binds_mac_and_keeps_secret_out_of_repo(tmp_path, home):
    root = _root(tmp_path)
    t = _task(root, "t111aaa")
    out = tasks.decide(root, t["id"], True, actor="human")
    assert out["accepted"] is True
    rec = tasks.load(root, t["id"])
    # The MAC field must not collide with the frozen acceptance criteria already on the task.
    assert rec["acceptance"]["checks"] == ["python -m pytest -q"]
    field = rec["acceptance_mac"]
    assert field["v"] == 1
    assert {f"{actor}:{decision}" for actor in ACTORS
            for decision in ("accept", "reject")} <= set(field["tokens"])
    assert all(len(v) == 64 for v in field["tokens"].values())
    assert (home / "accept.secret").exists()
    assert not list(root.rglob("accept.secret"))


def test_worker_known_task_record_cannot_retarget_a_mac_to_another_task(tmp_path, home):
    root = _root(tmp_path)
    a = _task(root, "t111aaa")
    b = _task(root, "t222bbb")
    acceptance.bind_task(root, a)
    tasks.save(root, a)
    copied = tasks.load(root, b["id"])
    copied["acceptance_mac"] = tasks.load(root, a["id"])["acceptance_mac"]
    tasks.save(root, copied)
    with pytest.raises(AKError) as exc:
        tasks.decide(root, b["id"], True, actor="human")
    assert exc.value.code == "AK-ACCEPT-SECRET"
    assert not tasks.load(root, b["id"]).get("accepted")


def test_worker_known_task_record_cannot_change_actor_or_decision(tmp_path, home):
    root = _root(tmp_path)
    t = _task(root, "t111aaa")
    acceptance.bind_task(root, t)
    tasks.save(root, t)
    rec = tasks.load(root, t["id"])
    tokens = rec["acceptance_mac"]["tokens"]
    tokens["human:accept"] = tokens["human:reject"]
    tokens["plan:accept"] = tokens["human:reject"]
    tasks.save(root, rec)
    for actor in ("human", "plan"):
        with pytest.raises(AKError) as exc:
            tasks.decide(root, t["id"], True, actor=actor)
        assert exc.value.code == "AK-ACCEPT-SECRET"
    assert not tasks.load(root, t["id"]).get("accepted")


def test_worker_environment_never_carries_manager_home(tmp_path, home, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(home))
    from agentkit import tasks as T

    env = T.scrubbed_env({})
    assert "AGENTKIT_HOME" not in env
    assert all(str(home) not in str(v) for v in env.values())
    # The dispatcher adds the worker marker later; env scrubbing itself carries no manager state.
    assert MARKER not in env


def test_worker_marker_still_precedes_the_hmac_gate(tmp_path, home, monkeypatch):
    root = _root(tmp_path)
    t = _task(root, "t111aaa")
    acceptance.bind_task(root, t)
    tasks.save(root, t)
    rec = tasks.load(root, t["id"])
    rec["acceptance_mac"]["tokens"]["human:accept"] = "0" * 64
    tasks.save(root, rec)
    monkeypatch.setenv(MARKER, t["id"])
    with pytest.raises(AKError) as exc:
        tasks.decide(root, t["id"], True, actor="human")
    assert exc.value.code == "AK-SELF-ACCEPT"


def test_real_cli_accept_blocks_a_worker_marker(ak, home):
    res = ak("task", "accept", "t111aaa", env={MARKER: "t111aaa"})
    assert not res["ok"] and res["error"]["code"] == "AK-SELF-ACCEPT"


def test_real_cli_accept_refuses_a_forged_task_mac(ak, repo, home):
    a = _task(repo, "t111aaa")
    b = _task(repo, "t222bbb")
    acceptance.bind_task(repo, a)
    tasks.save(repo, a)
    copied = tasks.load(repo, b["id"])
    copied["acceptance_mac"] = tasks.load(repo, a["id"])["acceptance_mac"]
    tasks.save(repo, copied)
    res = ak("task", "accept", b["id"], env={"AGENTKIT_HOME": str(home)})
    assert not res["ok"] and res["error"]["code"] == "AK-ACCEPT-SECRET"
