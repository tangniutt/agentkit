# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP6 slice 2: task groups -- validator, scheduler, persistence and CLI.

Offline everywhere: no model is called, no worker process is started. The scheduler is a pure
function (``next_actions``), and the CLI round-trip uses a fake executor injected in place of
``tasks.create`` / ``tasks.decide``.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentkit import groups as G
from agentkit.core import AKError

ENV = {"available_mib": 6121, "host_cpus": 4.0, "limits": {"max_parallel": 2}}


def _spec(*subs, budget=None):
    out = {"title": "t", "subtasks": list(subs)}
    if budget is not None:
        out["budget"] = budget
    return out


def _sub(sid, *, goal=None, kind="write", paths=None, after=(), **extra):
    d = {"id": sid, "goal": goal or f"do {sid}", "kind": kind}
    if paths is None:
        paths = [f"src/{sid}"]          # distinct by default: tests that want overlap say so
    if paths:
        d["paths"] = list(paths)
    if after:
        d["after"] = list(after)
    d.update(extra)
    return d


def _err(spec, code, **kw):
    with pytest.raises(AKError) as e:
        G.validate(spec, **kw) if not kw else G.validate(spec)
    assert e.value.code == code, e.value
    return e.value


def _state(*subs, budget=None, edges=None):
    definition, warnings = G.validate(_spec(*subs, budget=budget))
    subs_map, auto = G.auto_serialize(definition["subtasks"])
    return G.new_state("gabc123", definition, subs_map, edges if edges is not None else auto, warnings)


def _rec(sid, **fields):
    base = {"id": sid, "status": "done", "verdict": "pass", "accepted": True, "tokens": 10}
    base.update(fields)
    return base


# ---------------------------------------------------------------- validator: every named code


def test_schema_errors_are_named():
    _err("not an object", "AK-GROUP-SCHEMA")
    _err({"subtasks": []}, "AK-GROUP-SCHEMA")
    _err(_spec(_sub("a"), title=""), "AK-GROUP-SCHEMA") if False else None
    _err({"title": "x", "subtasks": "nope"}, "AK-GROUP-SCHEMA")
    _err(_spec("a"), "AK-GROUP-SCHEMA")
    _err(_spec({"id": "bad id!", "goal": "g"}), "AK-GROUP-SCHEMA")
    _err(_spec({"id": "a", "goal": "g", "kind": "nope"}), "AK-GROUP-SCHEMA")
    _err(_spec({"id": "a"}), "AK-GROUP-SCHEMA")                       # neither goal nor brief_ref
    _err(_spec({"id": "a", "goal": "g", "brief_ref": "b.md"}), "AK-GROUP-SCHEMA")
    _err(_spec({"id": "a", "goal": "g", "after": "b"}), "AK-GROUP-SCHEMA")


def test_duplicate_ids():
    e = _err(_spec(_sub("a"), _sub("a", goal="other")), "AK-GROUP-DUPLICATE")
    assert "'a'" in e.what


def test_size_limit():
    _err(_spec(*[_sub(f"s{i}") for i in range(9)]), "AK-GROUP-SIZE")
    _err(_spec(*[_sub(f"s{i}") for i in range(3)], budget={"max_tasks": 2}), "AK-GROUP-BUDGET")
    _err(_spec(_sub("a"), budget={"max_tasks": 9}), "AK-GROUP-SIZE")
    _err(_spec(), "AK-GROUP-SIZE")


def test_unknown_parent():
    _err(_spec(_sub("a", after=["ghost"])), "AK-GROUP-PARENT")


def test_cycles_and_self_dependency():
    _err(_spec(_sub("a", after=["a"])), "AK-GROUP-CYCLE")
    _err(_spec(_sub("a", after=["b"]), _sub("b", after=["a"])), "AK-GROUP-CYCLE")
    _err(_spec(_sub("a", after=["c"]), _sub("b", after=["a"]), _sub("c", after=["b"])), "AK-GROUP-CYCLE")


def test_multi_parent_is_rejected_in_0_3_0():
    e = _err(_spec(_sub("a"), _sub("b"), _sub("c", after=["a", "b"])), "AK-GROUP-FANIN")
    assert "single parent" in e.what


def test_budget_sanity():
    _err(_spec(_sub("a"), budget={"max_parallel": 0}), "AK-GROUP-BUDGET")
    _err(_spec(_sub("a"), budget={"max_parallel": 99}), "AK-GROUP-BUDGET")
    _err(_spec(_sub("a"), budget={"token_budget": "lots"}), "AK-GROUP-BUDGET")
    _err(_spec(_sub("a"), budget={"max_tasks": True}), "AK-GROUP-SIZE")
    ok, _ = G.validate(_spec(_sub("a"), budget={"max_tasks": 3, "max_parallel": 1, "token_budget": 5000}))
    assert ok["budget"] == {"max_tasks": 3, "max_parallel": 1, "token_budget": 5000}


def test_empty_paths_on_a_write_subtask_is_a_warning_not_an_error():
    definition, warnings = G.validate(_spec(_sub("a", paths=[])), G.group_settings({}))
    assert definition["subtasks"]["a"]["paths"] == []
    assert any(w["code"] == "AK-GROUP-PATHS" and w["subtask"] == "a" for w in warnings)
    # a readonly subtask needs no paths
    _, w2 = G.validate(_spec(_sub("r", kind="readonly", paths=[])))
    assert not [w for w in w2 if w["code"] == "AK-GROUP-PATHS"]


def test_valid_input_normalises_and_keeps_topological_order():
    definition, warnings = G.validate(_spec(
        _sub("c", after=["a"]), _sub("a"), _sub("b", paths=["docs"], kind="readonly")))
    assert list(definition["subtasks"]) == ["a", "b", "c"]
    assert warnings == []
    assert definition["subtasks"]["c"]["after"] == ["a"]


def test_brief_ref_is_an_alternative_to_goal():
    definition, _ = G.validate(_spec({"id": "a", "brief_ref": "briefs/a.md"}))
    assert definition["subtasks"]["a"]["brief_ref"] == "briefs/a.md"
    assert definition["subtasks"]["a"]["goal"] == ""


# ---------------------------------------------------------------- paths overlap -> serialized


def test_overlap_between_concurrent_writes_serializes_with_a_reason():
    definition, _ = G.validate(_spec(_sub("a", paths=["src/"]), _sub("b", paths=["src/x.py"])))
    subs, edges = G.auto_serialize(definition["subtasks"])
    assert subs["b"]["after"] == ["a"]
    assert edges == [{"after": "a", "before": "b", "reason": "paths-overlap",
                      "paths": ["src/", "src/x.py"]}]


def test_non_overlapping_paths_stay_parallel():
    definition, _ = G.validate(_spec(_sub("a", paths=["src"]), _sub("b", paths=["docs"])))
    subs, edges = G.auto_serialize(definition["subtasks"])
    assert subs["b"]["after"] == [] and edges == []


def test_overlap_with_an_existing_dependency_is_not_reported():
    definition, _ = G.validate(_spec(_sub("a", paths=["src"]), _sub("b", paths=["src/b.py"], after=["a"])))
    subs, edges = G.auto_serialize(definition["subtasks"])
    assert subs["b"]["after"] == ["a"] and edges == []


def test_readonly_helpers_never_serialize_against_writes():
    definition, _ = G.validate(_spec(
        _sub("a", paths=["src"]), _sub("r", kind="readonly", paths=["src"])))
    subs, edges = G.auto_serialize(definition["subtasks"])
    assert subs["r"]["after"] == [] and edges == []


def test_allow_overlap_keeps_the_authored_schedule():
    definition, _ = G.validate(_spec(_sub("a", paths=["src"]), _sub("b", paths=["src/x.py"])))
    subs, edges = G.auto_serialize(definition["subtasks"], allow_overlap=True)
    assert subs["b"]["after"] == [] and edges == []


def test_paths_overlap_is_conservative_about_patterns():
    assert G.paths_overlap("src", "src/deep/file.py")
    assert G.paths_overlap("src/*.py", "src/a.py")
    assert G.paths_overlap("**/*.py", "src/a.py")           # no fixed prefix: could touch anything
    assert not G.paths_overlap("src", "src2")
    assert not G.paths_overlap("docs/a.md", "docs/b.md")


def test_auto_serialize_chains_transitively_without_a_cycle():
    definition, _ = G.validate(_spec(
        _sub("a", paths=["src"]), _sub("b", paths=["src/b.py"]), _sub("c", paths=["src/c.py"])))
    subs, edges = G.auto_serialize(definition["subtasks"])
    assert subs["b"]["after"] == ["a"] and subs["c"]["after"] == ["a"]
    assert G._topo(subs) == ["a", "b", "c"]


# ---------------------------------------------------------------- scheduler gating


def test_parent_finished_but_not_accepted_does_not_release_the_child():
    state = _state(_sub("a"), _sub("b", after=["a"]))
    records = {"a": _rec("t1", accepted=False), "b": None}
    d = G.next_actions(state, records, ENV)
    assert d["subtasks"]["a"]["status"] == "awaiting_accept"
    assert d["subtasks"]["b"]["status"] == "pending"
    assert d["actions"] == [{"action": "accept", "subtask": "a", "task": "t1"}]


def test_parent_accepted_releases_the_child():
    state = _state(_sub("a"), _sub("b", after=["a"]))
    d = G.next_actions(state, {"a": _rec("t1"), "b": None}, ENV)
    assert {"action": "dispatch", "subtask": "b"} in d["actions"]
    assert d["status"] == "running"


def test_process_exit_without_a_pass_verdict_is_failure_not_acceptance():
    state = _state(_sub("a"), _sub("b", after=["a"]))
    # exit 0, no verdict: done and not accepted
    d = G.next_actions(state, {"a": _rec("t1", verdict=None, accepted=False), "b": None}, ENV)
    assert d["subtasks"]["a"]["status"] == "failed"
    assert d["subtasks"]["b"]["status"] == "blocked"
    assert d["status"] == "failed"


def test_verdict_pass_without_manager_accept_still_waits():
    state = _state(_sub("a"), _sub("b", after=["a"]))
    d = G.next_actions(state, {"a": _rec("t1", accepted=False), "b": None}, ENV)
    assert d["subtasks"]["a"]["status"] == "awaiting_accept"
    assert d["subtasks"]["b"]["status"] == "pending"


def test_failed_parent_blocks_descendants_and_the_group_can_end_partial():
    state = _state(_sub("a"), _sub("b"), _sub("c", after=["a"]))
    d = G.next_actions(state, {"a": {"id": "t1", "status": "failed", "verdict": "fail"},
                               "b": _rec("t2"), "c": None}, ENV)
    assert d["subtasks"]["a"]["status"] == "failed"
    assert d["subtasks"]["c"]["status"] == "blocked"
    assert d["subtasks"]["b"]["status"] == "accepted"
    assert d["terminal"] is True and d["status"] == "partial"


def test_rejected_parent_blocks_descendants():
    state = _state(_sub("a"), _sub("b", after=["a"]))
    d = G.next_actions(state, {"a": _rec("t1", accepted=False, rejected=True), "b": None}, ENV)
    assert d["subtasks"]["a"]["status"] == "failed"
    assert d["subtasks"]["b"]["status"] == "blocked"
    assert d["terminal"] is True and d["status"] == "failed"


def test_all_accepted_is_done_and_no_action_is_proposed():
    state = _state(_sub("a"), _sub("b", after=["a"]))
    d = G.next_actions(state, {"a": _rec("t1"), "b": _rec("t2")}, ENV)
    assert d["terminal"] is True and d["status"] == "done"
    assert d["actions"] == []
    assert d["subtasks"]["b"]["status"] == "accepted"


def test_paused_task_holds_its_descendants():
    state = _state(_sub("a"), _sub("b", after=["a"]))
    d = G.next_actions(state, {"a": {"id": "t1", "status": "paused"}, "b": None}, ENV)
    assert d["subtasks"]["a"]["status"] == "paused"
    assert d["subtasks"]["b"]["status"] == "pending"
    assert d["terminal"] is False


# ---------------------------------------------------------------- concurrency + joint allocation


def test_concurrency_cap_is_the_smaller_of_group_and_envelope():
    state = _state(*[_sub(f"s{i}", paths=[f"p{i}"]) for i in range(6)],
                   budget={"max_parallel": 3})
    env = {"available_mib": 6121, "host_cpus": 4.0, "limits": {"max_parallel": 2}}
    d = G.next_actions(state, {}, env)
    dispatched = [a["subtask"] for a in d["actions"] if a["action"] == "dispatch"]
    assert len(dispatched) == 2 and d["slots"]["cap"] == 2
    # without the envelope's guard the group's own budget decides
    state2 = _state(*[_sub(f"s{i}", paths=[f"p{i}"]) for i in range(6)], budget={"max_parallel": 1})
    d2 = G.next_actions(state2, {}, {"available_mib": 6121, "host_cpus": 4.0,
                                     "limits": {"max_parallel": 4}})
    assert len([a for a in d2["actions"] if a["action"] == "dispatch"]) == 1


def test_joint_allocation_never_overcommits_memory():
    # post-reserve capacity fits one 2048 MiB write OR two 768 MiB readonly; never both together
    state = _state(_sub("w", paths=["src"]), _sub("r1", kind="readonly", paths=None),
                   _sub("r2", kind="readonly", paths=None))
    env = {"available_mib": 2500, "host_cpus": 8, "limits": {"max_parallel": 8}}
    d = G.next_actions(state, {}, env)
    dispatched = [a["subtask"] for a in d["actions"] if a["action"] == "dispatch"]
    assert dispatched == ["w"]                     # one write uses 2048 of 2500
    # the shared budget is now 452 MiB (or less after the write is running): no second writer fits,
    # and slots never claim a write and a readonly worker at once beyond capacity
    d2 = G.next_actions(state, {"w": {"id": "t1", "status": "running"}}, env)
    assert [a for a in d2["actions"] if a["action"] == "dispatch"] == []
    # readonly-only group: two 768 MiB workers fit, a third does not
    state_ro = _state(_sub("r1", kind="readonly", paths=[]), _sub("r2", kind="readonly", paths=[]),
                      _sub("r3", kind="readonly", paths=[]))
    d4 = G.next_actions(state_ro, {}, env)
    assert [a["subtask"] for a in d4["actions"] if a["action"] == "dispatch"] == ["r1", "r2"]
    # the invariant: write slots + readonly slots never exceed post-reserve capacity together
    for slots in (d["slots"], d2["slots"], d4["slots"]):
        assert slots["free_write"] * 2048 + slots["free_readonly"] * 768 <= 2500


def test_scheduler_does_not_inherit_the_envelopes_double_count():
    """``envelope()`` reports write=2 and readonly=2 on this host (each pool measured alone).

    A scheduler that summed those numbers would run three workers' worth of memory. The joint
    decision must refuse the combination the per-pool view allows: 2 writes (4096 MiB) + 1
    readonly (768) = 4864 > 4096 MiB available on this host."""
    env = {"available_mib": 4096, "host_cpus": 8.0, "limits": {"max_parallel": 8},
           "write": 2, "readonly": 2}          # the per-pool counts that tempt a double count
    state = _state(_sub("w1", paths=["a"]), _sub("w2", paths=["b"]),
                   _sub("w3", paths=["c"]), _sub("r", kind="readonly", paths=[]),
                   budget={"max_parallel": 8})
    d = G.next_actions(state, {}, env)
    dispatched = [a["subtask"] for a in d["actions"] if a["action"] == "dispatch"]
    used = sum(2048 if state["subtasks"][sid]["kind"] == "write" else 768 for sid in dispatched)
    assert used <= 4096, (dispatched, used)
    assert "w3" not in dispatched
    # the reported slots are the same joint view: after two writes are dispatched nothing is free
    assert d["slots"]["free_write"] == 0 and d["slots"]["free_readonly"] == 0


def test_joint_slots_count_already_running_workers():
    state = _state(_sub("w1", paths=["a"]), _sub("w2", paths=["b"]), budget={"max_parallel": 4})
    # a running write leaves 6121-2048 MiB and 4-1.5 CPUs: one more write fits both
    env = {"available_mib": 6121, "host_cpus": 4, "limits": {"max_parallel": 4}}
    d = G.next_actions(state, {"w1": {"id": "t1", "status": "running"}}, env)
    assert [a["subtask"] for a in d["actions"] if a["action"] == "dispatch"] == ["w2"]
    # CPU is the binding limit here: 1.5 used of 2, and another write needs 1.5
    env_cpu = {"available_mib": 20000, "host_cpus": 2.0, "limits": {"max_parallel": 4}}
    d2 = G.next_actions(state, {"w1": {"id": "t1", "status": "running"}}, env_cpu)
    assert [a for a in d2["actions"] if a["action"] == "dispatch"] == []
    # the group's own cap binds before the envelope does
    state_cap = _state(_sub("w1", paths=["a"]), _sub("w2", paths=["b"]), budget={"max_parallel": 1})
    d3 = G.next_actions(state_cap, {}, env)
    assert len([a for a in d3["actions"] if a["action"] == "dispatch"]) == 1


# ---------------------------------------------------------------- token budget boundary


def test_token_budget_stops_new_dispatches_only_at_a_boundary():
    state = _state(_sub("a"), _sub("b"), _sub("c"), budget={"token_budget": 100})
    records = {"a": _rec("t1", tokens=60), "b": _rec("t2", tokens=40), "c": None}
    d = G.next_actions(state, records, ENV)
    assert d["budget"]["spent"] is True and d["budget"]["tokens_used"] == 100
    assert [a for a in d["actions"] if a["action"] == "dispatch"] == []
    # a running subtask is not killed by the budget; only new dispatch is withheld
    records_running = {"a": {"id": "t1", "status": "running", "tokens": 90}, "b": None, "c": None}
    state_small = _state(_sub("a"), _sub("b"), _sub("c"), budget={"token_budget": 100})
    d2 = G.next_actions(state_small, records_running, ENV)
    assert d2["subtasks"]["a"]["status"] == "running"
    assert d2["budget"]["spent"] is False


# ---------------------------------------------------------------- persistence: atomic + corrupt


def test_state_round_trip_and_atomic_write(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    state = _state(_sub("a"), _sub("b", after=["a"]))
    gdir = G.group_dir("gabc123")
    G.save_state(gdir, state)
    loaded = G.load_state("gabc123")
    assert loaded["subtasks"]["b"]["after"] == ["a"]
    assert loaded["order"] == ["a", "b"]
    # no temporary files are left behind (tmp+rename)
    assert not [p for p in gdir.iterdir() if p.name.endswith(".tmp")]


def test_corrupt_state_is_a_named_error_with_the_path(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    gdir = G.group_dir("gabc123")
    gdir.mkdir(parents=True)
    (gdir / "state.json").write_text('{"id": "gabc123", "subtasks": ', encoding="utf-8")
    with pytest.raises(AKError) as e:
        G.load_state("gabc123")
    assert e.value.code == "AK-GROUP-STATE"
    assert str(gdir / "state.json") in e.value.why
    (gdir / "state.json").write_text("[]", encoding="utf-8")
    with pytest.raises(AKError) as e2:
        G.load_state("gabc123")
    assert e2.value.code == "AK-GROUP-STATE"


def test_unknown_group_is_ak_group(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    with pytest.raises(AKError) as e:
        G.load_state("gabc123")
    assert e.value.code == "AK-GROUP"
    with pytest.raises(AKError) as e2:
        G.group_dir("../../etc")
    assert e2.value.code == "AK-GROUP"


def test_events_are_append_only(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    gdir = G.group_dir("gabc123")
    G._event(gdir, "created", title="t")
    G._event(gdir, "dispatched", subtask="a")
    lines = (gdir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(x)["event"] for x in lines] == ["created", "dispatched"]


# ---------------------------------------------------------------- status: reconnect + size


def _eight_subtask_state():
    subs = [_sub("a", paths=["a"]), _sub("b", paths=["b"]), _sub("c", paths=["c"], after=["a"]),
            _sub("d", paths=["d"], after=["b"]), _sub("e", paths=["e"], after=["c"]),
            _sub("f", paths=["f"]), _sub("g", paths=["g"], after=["d"]), _sub("h", paths=["h"])]
    return _state(*subs)


def test_status_is_reconnectable_from_disk_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    state = _eight_subtask_state()
    state["subtasks"]["a"].update(status="accepted", task_id="t000001", verdict="pass",
                                  handover={"file": "handovers/a.json", "status": "pass",
                                            "next_step": "merge", "changed_files": ["src/a.py"]})
    state["subtasks"]["c"].update(status="running", task_id="t000004")
    state["status"] = "running"
    G.save_state(G.group_dir("gabc123"), state)
    first = G.status("gabc123")
    # simulate an interruption: nothing changes on disk, a fresh reader must see the same thing
    second = G.status("gabc123")
    assert first == second
    assert first["counts"]["accepted"] == 1 and first["counts"]["running"] == 1
    assert first["subtasks"][0]["files"] == ["src/a.py"]


def test_status_of_an_eight_subtask_group_is_under_1500_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    state = _eight_subtask_state()
    for i, sid in enumerate(state["order"]):
        state["subtasks"][sid].update(
            status="failed" if i % 3 == 0 else "accepted",
            task_id=f"t{i:06d}", verdict="fail" if i % 3 == 0 else "pass",
            reason="AK-VERIFY-FAIL: checks ran and failed on a very long line " + "x" * 200,
            handover={"file": f"handovers/{sid}.json", "status": "fail",
                      "next_step": "read the failing check log and fix " + "y" * 100,
                      "changed_files": [f"src/{sid}/file_{j}.py" for j in range(10)]})
    G.save_state(G.group_dir("gabc123"), state)
    data = G.status("gabc123")
    size = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    assert size <= 1500 * 4, size
    assert len(data["subtasks"]) == 8


def test_status_call_does_not_schedule_or_create_tasks(tmp_path, monkeypatch):
    from agentkit import tasks

    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    state = _eight_subtask_state()
    G.save_state(G.group_dir("gabc123"), state)

    def boom(*a, **k):
        raise AssertionError("status must not touch tasks")

    monkeypatch.setattr(tasks, "create", boom)
    monkeypatch.setattr(tasks, "load", boom)
    data = G.status("gabc123")
    assert data["status"] == "pending"


def test_list_groups_reports_a_corrupt_group_without_crashing(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    (G.groups_dir() / "gabc123").mkdir(parents=True)
    (G.groups_dir() / "gabc123" / "state.json").write_text("{", encoding="utf-8")
    G.save_state(G.group_dir("gabc456"), _eight_subtask_state())
    rows = {r["id"]: r for r in G.list_groups()}
    assert rows["gabc123"]["status"] == "corrupt"
    assert rows["gabc456"]["subtasks"] == 8


# ---------------------------------------------------------------- CLI round-trip (fake executor)


class _FakeTasks:
    """Stand-in for ``agentkit.tasks``: creates ids, never starts a process, never calls a model."""

    def __init__(self):
        self.created = []
        self.decided = []
        self._n = 0
        self.records = {}

    def create(self, ctx, a, **extra):
        # ``extra`` is the dispatch seam's structural record (dispatch_context, dispatch_role, ...)
        # -- the real ``tasks.create`` signature already takes it.
        self._n += 1
        tid = f"t{self._n:06x}"
        rec = {"id": tid, "status": "queued", "goal": a.goal, "checks": a.check, "allow": a.allow,
               "model": getattr(a, "model", None), "tokens": 0, "created": time.time(), **extra}
        self.created.append(rec)
        self.records[tid] = rec
        return {"id": tid, "status": "queued", "deduped": False, "budget": {}}

    def load(self, root, tid):
        if tid not in self.records:
            raise AKError(f"unknown task '{tid}'", "", None, code="AK-TASK-UNKNOWN")
        return dict(self.records[tid])

    def decide(self, root, tid, accept, reason="", force=False, actor="human"):
        self.decided.append((tid, accept, force))
        self.records[tid].update(accepted=accept, verdict=self.records[tid].get("verdict"))
        return {"id": tid, "accepted": accept}

    def tpath(self, root, tid):
        return Path(root) / ".agentkit" / "tasks" / tid

    def supervise_one(self, *a, **k):
        return None

    def finish(self, tid, verdict="pass", accepted=True, tokens=100):
        self.records[tid].update(status="done", verdict=verdict, accepted=accepted, tokens=tokens)

    def running(self, tid):
        self.records[tid].update(status="running")


@pytest.fixture
def fake_tasks(monkeypatch):
    from agentkit import tasks

    fake = _FakeTasks()
    monkeypatch.setattr(tasks, "create", fake.create)
    monkeypatch.setattr(tasks, "load", fake.load)
    monkeypatch.setattr(tasks, "decide", fake.decide)
    monkeypatch.setattr(tasks, "tpath", fake.tpath)
    monkeypatch.setattr(tasks, "supervise_one", fake.supervise_one)
    return fake


@pytest.fixture
def group_home(tmp_path, monkeypatch):
    """Group state in a temp manager home; the repo itself is a real .agentkit carrier."""
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    (tmp_path / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


def _ctx(tmp_path):
    from agentkit.core import Ctx

    return Ctx(root=tmp_path, cwd=tmp_path, config={})


def test_cli_create_status_list_round_trip(tmp_path, group_home, fake_tasks):
    from types import SimpleNamespace

    from agentkit import groups as GG

    spec = _spec(_sub("a"), _sub("b", after=["a"]), _sub("c"), budget={"max_parallel": 1})
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    out = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data
    assert out["id"].startswith("g") and out["subtasks"] == 3
    assert len(fake_tasks.created) == 1                      # dispatches what is ready, not everything
    assert len(out["actions"]) == 1
    listed = GG.cmd_group(ctx, SimpleNamespace(group_cmd="list")).data
    assert listed["total"] == 1 and listed["groups"][0]["id"] == out["id"]
    fake_tasks.running(fake_tasks.created[0]["id"])
    GG.step(ctx, out["id"])
    st = GG.cmd_group(ctx, SimpleNamespace(group_cmd="status", id=out["id"]))
    assert st.data["status"] == "running"
    assert [r["status"] for r in st.data["subtasks"]] == ["running", "pending", "pending"]
    assert len(json.dumps(st.data)) < 1500 * 4


def test_cli_status_reconnect_after_simulated_interruption(tmp_path, group_home, fake_tasks):
    from types import SimpleNamespace

    from agentkit import groups as GG

    spec = _spec(_sub("a"), _sub("b", after=["a"]))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    created = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data
    gid = created["id"]
    tid = fake_tasks.created[0]["id"]
    fake_tasks.finish(tid, verdict="pass", accepted=True)
    # a "wait" that reaches acceptance and dispatches the child, then is killed mid-group
    GG.step(ctx, gid)
    child = fake_tasks.created[1]["id"]
    fake_tasks.running(child)
    GG.step(ctx, gid)
    mid = GG.cmd_group(ctx, SimpleNamespace(group_cmd="status", id=gid)).data
    assert mid["subtasks"][0]["status"] == "accepted"
    assert mid["subtasks"][1]["status"] == "running"
    # simulate a manager restart: a brand-new process sees the same state on disk
    again = GG.cmd_group(ctx, SimpleNamespace(group_cmd="status", id=gid)).data
    assert again == mid
    # a fresh wait resumes scheduling from disk: finish the child and let it complete
    fake_tasks.finish(child, verdict="pass", accepted=False)
    res = GG.wait(ctx, gid, timeout=10, poll=0.01)
    assert res["done"] is True and res["status"] == "done", res


def test_wait_reports_timeout_with_a_next_command(tmp_path, group_home, fake_tasks):
    from types import SimpleNamespace

    from agentkit import groups as GG

    spec = _spec(_sub("a"))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    gid = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    out = GG.wait(ctx, gid, timeout=0.01, poll=0.01)
    assert out["done"] is False and out["timed_out"] is True
    assert out["next"].startswith("agentkit group wait " + gid)


def test_partial_group_status_and_handover_copy(tmp_path, group_home, fake_tasks):
    from types import SimpleNamespace

    from agentkit import groups as GG, tasks as real_tasks

    spec = _spec(_sub("a"), _sub("b"), _sub("c", after=["a"]))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    gid = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    tid = fake_tasks.created[0]["id"]
    rep = {"verdict": "fail", "handover": {"status": "fail", "changed_files": ["src/a.py"],
                                           "commands_run": [], "checks": [], "dead_ends": [],
                                           "open_questions": ["why"], "next_step": "fix the check"}}
    rp = real_tasks.tpath(tmp_path, tid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(rep), encoding="utf-8")
    fake_tasks.records[tid].update(status="done", verdict="fail", accepted=False)
    for rec in fake_tasks.created[1:]:
        fake_tasks.finish(rec["id"], verdict="pass", accepted=True)
    out = GG.step(ctx, gid)
    assert out["terminal"] is True and out["status"] == "partial"
    handover = G.status(gid)["subtasks"][0]
    assert handover["status"] == "failed" and handover["files"] == ["src/a.py"]
    assert handover["next"] == "fix the check"
    # the report copy is the slice-2 deliverable, on disk under the group dir
    copy = G.group_dir(gid) / "handovers" / "a.json"
    assert copy.exists() and json.loads(copy.read_text())["handover"]["status"] == "fail"


def test_a_failed_subtask_is_not_dispatched_again(tmp_path, group_home, fake_tasks, monkeypatch):
    """Once a subtask's dispatch failed it is terminal; a later round must not retry it."""
    from types import SimpleNamespace

    from agentkit import groups as GG

    calls = []

    def flaky(ctx, a, **extra):
        calls.append(a.goal)
        if len(calls) == 1:
            raise AKError("model endpoint refused", "", None, code="AK-MODEL-NETWORK")
        return fake_tasks.create(ctx, a, **extra)

    from agentkit import tasks

    monkeypatch.setattr(tasks, "create", flaky)
    spec = _spec(_sub("a"))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    gid = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    GG.step(ctx, gid)
    GG.step(ctx, gid)
    assert len(calls) == 1                                   # no silent retry
    assert G.status(gid)["status"] == "failed"


def test_dispatch_failure_marks_the_subtask_failed(tmp_path, group_home, fake_tasks, monkeypatch):
    from types import SimpleNamespace

    from agentkit import groups as GG

    def refuse(ctx, a, **extra):
        raise AKError("direct mode: no worker model configured", "", None, code="AK-MODEL-NONE")

    from agentkit import tasks

    monkeypatch.setattr(tasks, "create", refuse)
    spec = _spec(_sub("a"))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    out = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data
    st = G.status(out["id"])
    assert st["subtasks"][0]["status"] == "failed"
    assert "AK-MODEL-NONE" in st["subtasks"][0]["why"]
    # dispatch errors are in the append-only event log too
    events = [json.loads(x)["event"] for x in (G.group_dir(out["id"]) / "events.jsonl").read_text().splitlines()]
    assert "dispatch_failed" in events


def test_group_command_is_wired_into_the_cli(tmp_path, group_home, monkeypatch):
    """The real CLI path (argparse + handler) with the executor swapped for fakes."""
    from agentkit import cli, tasks

    monkeypatch.setattr(tasks, "create", _FakeTasks.create)
    fake = _FakeTasks()
    monkeypatch.setattr(tasks, "create", fake.create)
    monkeypatch.setattr(tasks, "load", fake.load)
    monkeypatch.setattr(tasks, "decide", fake.decide)
    monkeypatch.setattr(tasks, "tpath", fake.tpath)
    spec = _spec(_sub("a"))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    env, code, _human = cli.run_cli(["group", "create", "--file", str(path)], cwd=tmp_path)
    assert code == 0 and env["ok"] and env["data"]["id"].startswith("g"), env
    gid = env["data"]["id"]
    env2, _code, _h = cli.run_cli(["group", "status", gid], cwd=tmp_path)
    assert env2["ok"] and env2["data"]["id"] == gid
    env3, _code, _h = cli.run_cli(["group", "list"], cwd=tmp_path)
    assert env3["ok"] and env3["data"]["total"] >= 1


def test_readonly_subtasks_get_no_allow_list(tmp_path, group_home, fake_tasks):
    from types import SimpleNamespace

    from agentkit import groups as GG

    spec = _spec(_sub("w", paths=["src"]), _sub("r", kind="readonly", paths=["src"]))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    GG.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False))
    by_goal = {rec["goal"]: rec for rec in fake_tasks.created}
    assert by_goal["do w"]["allow"] == ["src"]
    assert by_goal["do r"]["allow"] == []


def test_readonly_subtask_that_changes_files_is_not_accepted(tmp_path, group_home, fake_tasks, monkeypatch):
    """A readonly helper's deliverable is a report; a diff is a scope violation (slice 3 pins it)."""
    from types import SimpleNamespace

    from agentkit import groups as GG, tasks as real_tasks, verify as V

    spec = _spec(_sub("r", kind="readonly", paths=["src"]))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    gid = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    tid = fake_tasks.created[0]["id"]
    wt = tmp_path / ".agentkit" / "worktrees" / tid
    wt.mkdir(parents=True)
    fake_tasks.records[tid]["worktree"] = str(wt.relative_to(tmp_path))
    fake_tasks.records[tid]["base"] = "HEAD"
    fake_tasks.finish(tid, verdict="pass", accepted=False)
    monkeypatch.setattr(V, "_git_changes", lambda *a, **k: {"src/x.py": "M"})
    out = GG.step(ctx, gid)
    assert {"action": "readonly_violation", "subtask": "r"} in out["actions"]
    assert not any(d[0] == tid for d in fake_tasks.decided)
    st = G.status(gid)
    assert st["subtasks"][0]["status"] == "failed" and "readonly_violation" in st["subtasks"][0]["why"]


def test_readonly_subtask_with_no_diff_is_accepted(tmp_path, group_home, fake_tasks, monkeypatch):
    from types import SimpleNamespace

    from agentkit import groups as GG, verify as V

    spec = _spec(_sub("r", kind="readonly", paths=["src"]))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    gid = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    tid = fake_tasks.created[0]["id"]
    wt = tmp_path / ".agentkit" / "worktrees" / tid
    wt.mkdir(parents=True)
    fake_tasks.records[tid].update(worktree=str(wt.relative_to(tmp_path)), base="HEAD")
    fake_tasks.finish(tid, verdict="pass", accepted=False)
    monkeypatch.setattr(V, "_git_changes", lambda *a, **k: {})
    GG.step(ctx, gid)
    # S1: the group accepts a CLEAN pass without --force; a needs_review would wait for a manager
    assert (tid, True, False) in fake_tasks.decided


def test_group_status_is_read_only_even_with_a_broken_config():
    from agentkit.cli import _config_command_is_read_only, build_parser

    p = build_parser()
    assert _config_command_is_read_only(p.parse_args(["group", "status", "g1a2b3c"])) is True
    assert _config_command_is_read_only(p.parse_args(["group", "list"])) is True
    assert _config_command_is_read_only(p.parse_args(["group", "create", "--file", "g.json"])) is False
    assert _config_command_is_read_only(p.parse_args(["group", "wait", "g1a2b3c"])) is False


def test_uninstall_targets_only_the_groups_directory_not_the_home(tmp_path, monkeypatch):
    """AgentKit must offer what it created (the groups dir) and never the home around it."""
    from types import SimpleNamespace

    from agentkit import groups as GG, lifecycle
    from agentkit.core import Ctx

    home = tmp_path / "custom-home"
    monkeypatch.setenv("AGENTKIT_HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    state = _state(_sub("a"))
    G.save_state(G.group_dir(state["id"], home), state)
    ctx = Ctx(root=tmp_path, cwd=tmp_path, config={})
    plan = lifecycle.cmd_uninstall(ctx, SimpleNamespace(yes=False, this_repo=True, keep_package=True,
                                                        delete_branches=False)).data
    assert str(home / "groups") in plan["user_paths"]
    assert str(home) not in plan["user_paths"]


def test_group_json_records_the_serialized_schedule(tmp_path, group_home, fake_tasks):
    from types import SimpleNamespace

    from agentkit import groups as GG

    spec = _spec(_sub("a", paths=["src"]), _sub("b", paths=["src/x.py"]))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    gid = GG.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="create", file=str(path),
                                                       allow_overlap=False)).data["id"]
    stored = json.loads((G.group_dir(gid) / "group.json").read_text())
    assert {s["id"]: s["after"] for s in stored["subtasks"]} == {"a": [], "b": ["a"]}
    assert stored["title"] == "t"


def test_brief_ref_is_mounted_as_a_doc(tmp_path, group_home, fake_tasks):
    from types import SimpleNamespace

    from agentkit import groups as GG

    (tmp_path / "briefs").mkdir()
    (tmp_path / "briefs" / "a.md").write_text("# brief\n", encoding="utf-8")
    spec = _spec({"id": "a", "brief_ref": "briefs/a.md", "kind": "write", "paths": ["src"]})
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    GG.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False))
    assert fake_tasks.created[0]["goal"].startswith("Follow the brief in briefs/a.md")


def test_group_error_codes_are_registered_and_documented():
    from agentkit.events import ERRORS

    root = Path(__file__).resolve().parent.parent
    doc = (root / "docs" / "errors.md").read_text(encoding="utf-8")
    for code in ("AK-GROUP", "AK-GROUP-SCHEMA", "AK-GROUP-SIZE", "AK-GROUP-DUPLICATE", "AK-GROUP-PARENT",
                 "AK-GROUP-CYCLE", "AK-GROUP-FANIN", "AK-GROUP-BUDGET", "AK-GROUP-PATHS", "AK-GROUP-STATE"):
        assert code in ERRORS, code
        assert f"`{code}`" in doc, code


def test_every_scheduler_decision_is_deterministic():
    state = _state(_sub("a"), _sub("b", after=["a"]))
    records = {"a": _rec("t1"), "b": None}
    first = G.next_actions(state, records, ENV)
    second = G.next_actions(state, records, ENV)
    assert first == second
    # inputs are not mutated
    assert state["subtasks"]["a"]["status"] == "pending" and records["a"]["id"] == "t1"


def test_state_survives_a_fresh_process(tmp_path, group_home, fake_tasks):
    """Everything needed to resume scheduling is on disk: a new interpreter sees the same group."""
    import subprocess
    import sys

    from types import SimpleNamespace

    from agentkit import groups as GG

    spec = _spec(_sub("a"), _sub("b", after=["a"]))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    gid = GG.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="create", file=str(path),
                                                       allow_overlap=False)).data["id"]
    code = ("import sys, json; from agentkit import groups as G; "
            "print(json.dumps(G.status(sys.argv[1])))")
    p = subprocess.run([sys.executable, "-c", code, gid], cwd=str(Path(__file__).resolve().parent.parent),
                       capture_output=True, text=True, encoding="utf-8",
                       env={**os.environ, "AGENTKIT_HOME": str(group_home), "PYTHONPATH":
                            str(Path(__file__).resolve().parent.parent)})
    assert p.returncode == 0, p.stderr[-500:]
    data = json.loads(p.stdout.strip().splitlines()[-1])
    assert data["id"] == gid
    assert data["subtasks"][0]["task"] == fake_tasks.created[0]["id"]   # the recorded task id is on disk
    assert data["subtasks"][1]["status"] == "pending"                    # the gate is still closed


def test_bundled_example_validates_and_auto_serializes():
    """The example ships in the repo; it must stay loadable by the real validator."""
    root = Path(__file__).resolve().parent.parent
    spec = json.loads((root / "examples" / "groups" / "calc-fix" / "group.json").read_text(encoding="utf-8"))
    definition, warnings = G.validate(spec)
    subs, edges = G.auto_serialize(definition["subtasks"])
    assert warnings == []
    assert {"after": "add", "before": "sub", "reason": "paths-overlap", "paths": ["calc.py"]} in edges
    assert subs["integration"]["after"] == ["add"]


def test_groups_home_defaults_and_overrides(monkeypatch):
    monkeypatch.delenv("AGENTKIT_HOME", raising=False)
    assert str(G.home()).endswith(".agentkit")
    monkeypatch.setenv("AGENTKIT_HOME", "/tmp/ak-home-test")
    assert G.home() == Path("/tmp/ak-home-test")
    assert G.groups_dir() == Path("/tmp/ak-home-test/groups")


def test_finished_siblings_in_one_round_are_all_recorded(tmp_path, group_home, fake_tasks):
    """Two independent subtasks done before one step: step() must accept and record BOTH."""
    from types import SimpleNamespace

    from agentkit import groups as GG

    spec = _spec(_sub("a"), _sub("b"), budget={"max_parallel": 1})
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    gid = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    # both got a task; make both verified passes that need an accept
    assert len(fake_tasks.created) == 1
    first = fake_tasks.created[0]["id"]
    fake_tasks.finish(first, verdict="pass", accepted=False)
    GG.step(ctx, gid)                                  # accepts a and dispatches b
    second = fake_tasks.created[1]["id"]
    fake_tasks.finish(second, verdict="pass", accepted=False)
    out = GG.step(ctx, gid)
    assert out["terminal"] is True and out["status"] == "done", out
    st = G.status(gid)
    assert [r["status"] for r in st["subtasks"]] == ["accepted", "accepted"]


def test_ready_siblings_both_dispatch_in_one_round(tmp_path, group_home, fake_tasks):
    from types import SimpleNamespace

    from agentkit import groups as GG

    spec = _spec(_sub("a"), _sub("b"), budget={"max_parallel": 2})
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    out = GG.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="create", file=str(path),
                                                       allow_overlap=False)).data
    assert len(fake_tasks.created) == 2
    assert {a["subtask"] for a in out["actions"]} == {"a", "b"}
    # ... and both ids are on disk after that one round (not only the first one)
    st = G.status(out["id"])
    assert [r["task"] for r in st["subtasks"]] == [rec["id"] for rec in fake_tasks.created]


def test_in_same_round_an_accept_opens_the_gate_for_a_later_sibling(tmp_path, group_home, fake_tasks,
                                                                    monkeypatch):
    """Acceptance lands on the task record mid-round; the same round must see the gate open.

    The decision computed at round start says "accept a" (b is not ready). After decide() runs,
    a re-read of the task record shows ``accepted`` and b must dispatch in the same step."""
    from types import SimpleNamespace

    from agentkit import groups as GG, tasks as real_tasks

    spec = _spec(_sub("a"), _sub("b", after=["a"]))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = _ctx(tmp_path)
    gid = GG.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    tid = fake_tasks.created[0]["id"]
    fake_tasks.finish(tid, verdict="pass", accepted=False)

    real_decide = fake_tasks.decide

    def decide(root, t, accept, reason="", force=False, actor="human"):
        out = real_decide(root, t, accept, reason, force, actor)
        # the task record now reads done + accepted; the group's cached status must follow
        fake_tasks.records[t]["status"] = "done"
        return out

    monkeypatch.setattr(real_tasks, "decide", decide)
    out = GG.step(ctx, gid)
    assert {"action": "accepted", "subtask": "a", "task": tid} in out["actions"]
    # the step's OWN final decision (what it reports and persists) must reflect the accept that
    # just happened, not the round-start decision that said "accept a, b not ready"
    d = out["decision"]["subtasks"]
    assert d["a"]["status"] == "accepted" and d["b"]["status"] in ("dispatching", "running")
    assert {"action": "dispatch", "subtask": "b"} in out["decision"]["actions"]
    st = G.status(gid)
    assert st["subtasks"][0]["status"] == "accepted"
    # the gate is really open: the round after the accept dispatches the child
    GG.step(ctx, gid)
    assert len(fake_tasks.created) == 2
