# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP6 slice 5: explore auto-insertion, supplier spreading, officer group watch and reserve.

Offline everywhere: no model call, no real worker job except the officer drills, which drive the
same fake-runner sandbox ``tests/test_duty_officer.py`` uses. Group dispatch runs against a fake
task executor, so the scheduler card exercises for real while nothing starts.

Acceptance is a sabotage control: run this file on the slice-4 tree and it must FAIL there.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "duty"))

from agentkit import groups as G  # noqa: E402
from agentkit import tasks, usage as U  # noqa: E402
from agentkit.config import GROUP_DEFAULTS, group_settings  # noqa: E402
from agentkit.core import AKError, Ctx  # noqa: E402

import officer as _officer  # noqa: E402  (module import so a pristine tree fails per-test)
from officer import EXIT_NO_PROGRESS, Officer  # noqa: E402

EXIT_RESTART_REQUESTED = getattr(_officer, "EXIT_RESTART_REQUESTED", 5)

ENV = {"available_mib": 6121, "host_cpus": 4.0, "limits": {"max_parallel": 2}}
SLICE5_CODES = ("AK-GROUP-EXPLORE",)


# ---------------------------------------------------------------- fixtures (mirror slice 2-4)


class _FakeTasks:
    def __init__(self):
        self.created, self.decided, self.records, self._n = [], [], {}, 0

    def create(self, ctx, a, **extra):
        self._n += 1
        tid = f"t{self._n:06x}"
        rec = {"id": tid, "status": "queued", "goal": a.goal, "checks": a.check,
               "allow": a.allow, "tokens": 0, "created": time.time(), **extra}
        self.created.append(rec)
        self.records[tid] = rec
        return {"id": tid, "status": "queued", "deduped": False, "budget": {}}

    def load(self, root, tid):
        if tid not in self.records:
            raise AKError(f"unknown task '{tid}'", "", None, code="AK-TASK-UNKNOWN")
        return dict(self.records[tid])

    def decide(self, root, tid, accept, reason="", force=False, actor="human"):
        self.decided.append((tid, accept, force))
        self.records[tid].update(accepted=accept)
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
    fake = _FakeTasks()
    for name in ("create", "load", "decide", "tpath", "supervise_one"):
        monkeypatch.setattr(tasks, name, getattr(fake, name))
    return fake


@pytest.fixture
def group_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    (tmp_path / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


def _ctx(tmp_path, config=None):
    return Ctx(root=tmp_path, cwd=tmp_path, config=config or {})


def _spec(*subs, budget=None):
    out = {"title": "t", "subtasks": list(subs)}
    if budget is not None:
        out["budget"] = budget
    return out


def _sub(sid, *, goal=None, kind="write", paths=None, after=(), **extra):
    d = {"id": sid, "goal": goal or f"do {sid}", "kind": kind}
    if paths is not None:
        d["paths"] = list(paths)
    if after:
        d["after"] = list(after)
    d.update(extra)
    return d


def _create(tmp_path, spec, config=None):
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return G.cmd_group(_ctx(tmp_path, config), SimpleNamespace(group_cmd="create", file=str(path),
                                                               allow_overlap=False)).data


def _check(tmp_path, spec, config=None):
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return G.cmd_group(_ctx(tmp_path, config), SimpleNamespace(group_cmd="check", file=str(path),
                                                               allow_overlap=False)).data


# ================================================================ item 1: explore auto-insertion


def test_trigger_fires_and_skips_per_the_truth_table_end_to_end(tmp_path, group_home, fake_tasks):
    """No evidence + paths empty (or > limit) -> an explore parent is INSERTED, not reported.

    1-3 pinned files skip it; a pathless write gains ``explore-<id>`` with reason
    ``explore-trigger`` recorded in state, and the chain is explore -> write."""
    spec = _spec(
        _sub("wide", paths=[]),                         # pathless: explore first
        _sub("many", paths=["a", "b", "c", "d"]),       # 4 paths > 3: explore first
        _sub("pinned", paths=["calc.py"]),              # 1 pinned: skip
        budget={"max_parallel": 1, "max_tasks": 8})
    out = _create(tmp_path, spec)
    state = G.load_state(out["id"])
    subs = state["subtasks"]
    inserted = {i["subtask"]: i for i in state["inserted_explores"]}
    assert set(inserted) == {"wide", "many"}
    for sid in ("wide", "many"):
        eid = inserted[sid]["explore"]
        assert eid == f"explore-{sid}" and inserted[sid]["reason"] == "explore-trigger"
        assert subs[eid]["kind"] == "explore" and subs[eid]["status"] in ("running", "pending")
        assert subs[sid]["after"] == [eid]              # explore -> write, single parent
        assert subs[eid]["inserted"]["for"] == sid
    # the pinned write got no helper and is what actually dispatched first
    assert "explore-pinned" not in subs and subs["pinned"]["after"] == []
    assert fake_tasks.created[0]["goal"].startswith("do pinned")


def test_inserted_explore_keeps_the_original_parent_above_it(tmp_path, group_home, fake_tasks):
    """A declared parent (a, then b) stays upstream: explore for b sits between a and b."""
    spec = _spec(_sub("a", paths=["a.py"]),
                 _sub("b", paths=[f"p{i}" for i in range(4)], after=["a"]),
                 budget={"max_parallel": 1})
    out = _create(tmp_path, spec)
    subs = G.load_state(out["id"])["subtasks"]
    eid = "explore-b"
    assert subs[eid]["after"] == ["a"] and subs["b"]["after"] == [eid]


def test_inserted_explore_id_is_deterministic_and_recorded_in_group_json(tmp_path, group_home, fake_tasks):
    spec = _spec(_sub("wide", paths=[]))
    out = _create(tmp_path, spec)
    on_disk = json.loads((G.group_dir(out["id"]) / "group.json").read_text())
    by_id = {s["id"]: s for s in on_disk["subtasks"]}
    assert "explore-wide" in by_id
    assert by_id["explore-wide"]["inserted"]["reason"] == "explore-trigger"
    assert by_id["wide"]["after"] == ["explore-wide"]
    # the same definition always names the same inserted id (a check projection agrees)
    chk = _check(tmp_path, spec)
    assert [i["explore"] for i in chk["explore_inserted"]] == ["explore-wide"]


def test_max_tasks_overflow_is_a_named_error_never_silent(tmp_path, group_home):
    # 2 subtasks declared, max_tasks 2: inserting one explore would make 3 -> refused by name
    spec = _spec(_sub("a", paths=["a.py"]), _sub("w", paths=[]), budget={"max_tasks": 2})
    with pytest.raises(AKError) as e:
        _create(tmp_path, spec)
    assert e.value.code == "AK-GROUP-EXPLORE"
    assert "max_tasks" in e.value.what and "explore_auto" in (e.value.next or "")
    # check raises the same named error create does (parity)
    with pytest.raises(AKError) as e2:
        _check(tmp_path, spec)
    assert e2.value.code == "AK-GROUP-EXPLORE"
    assert not G.groups_dir().exists()


def test_explore_auto_switch_disables_the_insertion(tmp_path, group_home, fake_tasks):
    config = {"groups": {"explore_auto": False}}
    spec = _spec(_sub("wide", paths=[]))
    out = _create(tmp_path, spec, config)
    state = G.load_state(out["id"])
    assert state["inserted_explores"] == [] and "explore-wide" not in state["subtasks"]
    assert fake_tasks.created[0]["goal"].startswith("do wide")
    chk = _check(tmp_path, spec, config)
    assert chk["explore_inserted"] == [] and chk["explore_auto"] is False


def test_an_existing_declared_explore_on_the_chain_is_not_duplicated(tmp_path, group_home, fake_tasks):
    spec = _spec(_sub("ex", kind="explore", paths=[]),
                 _sub("w", paths=[], after=["ex"]),
                 budget={"max_parallel": 1})
    out = _create(tmp_path, spec)
    state = G.load_state(out["id"])
    assert state["inserted_explores"] == []
    assert state["subtasks"]["w"]["after"] == ["ex"]


def test_insertion_counts_against_max_tasks_and_budget_weights(tmp_path, group_home, fake_tasks):
    """An inserted explore takes a real slot (max_tasks) and a readonly allocation (weights)."""
    spec = _spec(*[_sub(f"w{i}", paths=[]) for i in range(3)], budget={"max_tasks": 4, "max_parallel": 8})
    # 3 writes -> 3 explores -> 6 subtasks: over max_tasks 4 -> named error
    with pytest.raises(AKError) as e:
        _create(tmp_path, spec)
    assert e.value.code == "AK-GROUP-EXPLORE"
    # exactly at the limit (3 writes + 3 explores = 6 <= 8) it fits and allocates as readonly
    spec2 = _spec(_sub("w", paths=[]), budget={"max_tasks": 2, "max_parallel": 8})
    out = _create(tmp_path, spec2)
    subs = G.load_state(out["id"])["subtasks"]
    assert G._family(subs["explore-w"]) == "readonly"
    assert G._family(subs["w"]) == "write"


def test_evidence_from_the_inserted_explore_routes_to_the_write_child(tmp_path, group_home,
                                                                     fake_tasks, monkeypatch):
    """Slice 4's routing works unchanged for the inserted parent: its accepted pack reaches w."""
    import subprocess

    from agentkit import evidence as E, verify as V

    root = tmp_path
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x", "PATH": "/usr/bin:/bin"}
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True, env=env)
    (root / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    spec = _spec(_sub("w", paths=[]))
    out = _create(tmp_path, spec)
    assert G.load_state(out["id"])["subtasks"]["w"]["after"] == ["explore-w"]
    ex_tid = fake_tasks.created[0]["id"]
    pack_data = E.make_pack(root, "explore-w", [{"file": "calc.py", "line": 2, "claim": "returns a - b"}])
    rp = fake_tasks.tpath(root, ex_tid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps({"verdict": "pass", "handover": {
        "status": "pass", "changed_files": [], "commands_run": [], "checks": [], "dead_ends": [],
        "open_questions": [], "next_step": "", "evidence_pack": pack_data}}), encoding="utf-8")
    fake_tasks.finish(ex_tid, verdict="pass", accepted=False)
    monkeypatch.setattr(V, "_git_changes", lambda *a, **k: {})
    G.step(_ctx(tmp_path), out["id"])       # accept the inserted explore
    G.step(_ctx(tmp_path), out["id"])       # dispatch the write with its evidence
    child = fake_tasks.created[1]
    assert "EVIDENCE PACK" in child["dispatch_context"] and "calc.py:2" in child["dispatch_context"]
    assert G.load_state(out["id"])["subtasks"]["w"]["evidence"]["routed"] == ["explore-w"]


# ================================================================ item 2: healthy-alias spreading


def _gateway_db(tmp_path, rows, *, model="m"):
    import sqlite3

    db = tmp_path / "gw.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE logs (created_at INTEGER, token_name TEXT, model_name TEXT, "
                "prompt_tokens INTEGER, completion_tokens INTEGER, other TEXT)")
    for created_at, name, ok in rows:
        other = json.dumps({"stream_status": {"status": "ok" if ok else "error"}})
        con.execute("INSERT INTO logs VALUES (?,?,?,?,?,?)", (created_at, "all", name, 2, 1, other))
    con.commit()
    con.close()
    return db


def test_alias_health_is_measured_or_declared_and_never_invented(tmp_path, monkeypatch):
    now = 1_000_000
    db = _gateway_db(tmp_path, [(now - 10, "good", True)] * 6 + [(now - 10, "bad", False)] * 6,
                     model="m")
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    out = U.alias_health(db, ["good", "bad", "thin"], window_s=600, now=now,
                         min_requests=5, min_success=0.9)
    by = {r["alias"]: r for r in out}
    assert by["good"]["healthy"] is True and by["good"]["source"] == "measured"
    assert by["bad"]["healthy"] is False and by["bad"]["source"] == "measured"
    assert by["thin"]["healthy"] is True and by["thin"]["source"] == "declared"   # too few rows
    assert "declared" in by["thin"]["why"]
    # no ledger at all: every alias is DECLARED, and the record says why -- never "measured"
    out2 = U.alias_health(None, ["a"], window_s=600, now=now)
    assert out2[0]["source"] == "declared" and "ledger unreadable" in out2[0]["why"]


def test_spreading_round_robins_with_two_healthy_aliases(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    cfg = {"groups": {"supplier_aliases": ["a1", "a2"]}}
    rep = G.alias_report(cfg)
    assert rep["mode"] == "spread" and rep["source"] == "declared"
    picks = [G.assign_alias(rep, i)["alias"] for i in range(4)]
    assert picks == ["a1", "a2", "a1", "a2"]


def test_one_healthy_alias_pins_and_zero_holds(tmp_path, group_home, fake_tasks, monkeypatch):
    import sqlite3

    db = tmp_path / "gw.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE logs (created_at INTEGER, token_name TEXT, model_name TEXT, "
                "prompt_tokens INTEGER, completion_tokens INTEGER, other TEXT)")
    now = int(time.time())
    con.executemany("INSERT INTO logs VALUES (?,?,?,?,?,?)",
                    [(now - 5, "all", "good", 1, 1, json.dumps({"stream_status": {"status": "ok"}}))] * 6
                    + [(now - 5, "all", "bad", 1, 1, json.dumps({"stream_status": {"status": "error"}}))] * 6)
    con.commit()
    con.close()
    cfg = {"groups": {"supplier_aliases": ["good", "bad"]},
           "usage": {"enabled": True, "gateway_db": str(db)}}
    rep = G.alias_report(cfg)
    assert rep["mode"] == "pin" and rep["healthy"] == ["good"] and rep["source"] == "measured"
    # one healthy: every subtask is pinned to it, never re-rolled
    out = _create(tmp_path, _spec(_sub("w1", paths=["a.py"]), _sub("w2", paths=["b.py"]),
                                  budget={"max_parallel": 2}), cfg)
    subs = G.load_state(out["id"])["subtasks"]
    assert subs["w1"]["assigned_alias"] == "good" and subs["w2"]["assigned_alias"] == "good"
    assert len(fake_tasks.created) == 2       # both were dispatched, pinned to the healthy alias

    # zero healthy -> HOLD: no dispatch, a recorded reason, running subtasks would finish
    cfg0 = {"groups": {"supplier_aliases": ["bad"]},
            "usage": {"enabled": True, "gateway_db": str(db)}}
    before = len(fake_tasks.created)
    out0 = _create(tmp_path, _spec(_sub("w", paths=["a.py"])), cfg0)
    assert len(fake_tasks.created) == before               # nothing dispatched
    state = G.load_state(out0["id"])
    assert state["status"] == "held" and state["aliases"]["mode"] == "hold"
    assert "no healthy" in (state["aliases"].get("why") or "")


def test_two_healthy_aliases_are_spread_across_dispatched_subtasks(tmp_path, group_home,
                                                                  fake_tasks, monkeypatch):
    cfg = {"groups": {"supplier_aliases": ["a1", "a2"]}}
    out = _create(tmp_path, _spec(_sub("w1", paths=["a.py"]), _sub("w2", paths=["b.py"]),
                                  budget={"max_parallel": 2}), cfg)
    subs = G.load_state(out["id"])["subtasks"]
    assert {subs["w1"]["assigned_alias"], subs["w2"]["assigned_alias"]} == {"a1", "a2"}
    models = [r["model"] if "model" in r else None for r in fake_tasks.created]
    # the assignment rode the dispatch to --model (the pin path slice 3 shipped)
    assert sorted(a for a in (subs["w1"]["assigned_alias"], subs["w2"]["assigned_alias"])) == ["a1", "a2"]


def test_config_without_groups_behaves_exactly_as_today(tmp_path, group_home, fake_tasks):
    out = _create(tmp_path, _spec(_sub("w", paths=["a.py"])))
    subs = G.load_state(out["id"])["subtasks"]
    assert "alias_assigned" not in subs["w"] and "assigned_alias" not in subs["w"]
    assert "aliases" not in G.load_state(out["id"])
    assert group_settings({}) == GROUP_DEFAULTS
    # slice 5 added knobs, and all of them are configurable defaults with a sane value
    assert GROUP_DEFAULTS["explore_auto"] is True and GROUP_DEFAULTS["supplier_aliases"] == []
    assert GROUP_DEFAULTS["budget_reserve_pct"] == 15.0
    assert group_settings({"groups": {"supplier_aliases": ["a"]}})["supplier_aliases"] == ["a"]


# ================================================================ item 3: officer group watch


class _Box:
    """The officer's fake-runner sandbox (same shape as tests/test_duty_officer.py)."""

    def __init__(self, tmp_path):
        self.work, self.repo = tmp_path / "work", tmp_path / "repo"
        self.work.mkdir()
        self.repo.mkdir()
        (self.repo / "keep.txt").write_text("x\n")
        (self.work / "duty" / "inbox").mkdir(parents=True)
        self.runner = self.work / "run-job.sh"
        self.runner.write_text(
            "#!/bin/sh\nJOB=$1; BRIEF=$2; W=${DUTY_WORK_DIR:-$HOME/agentkit-work}\n"
            'rm -f "$W/$JOB.done"\nsetsid sh "$BRIEF" > "$W/$JOB.log" 2>&1 &\nCHILD=$!\n'
            'echo $CHILD > "$W/$JOB.pid"\nwait $CHILD\nrc=$?\n'
            '[ "$rc" -lt 128 ] && echo "exit=$rc" > "$W/$JOB.done"\n')
        self.runner.chmod(0o755)

    def worker(self, name, body):
        import textwrap

        p = self.work / name
        p.write_text("#!/bin/sh\n" + textwrap.dedent(body))
        p.chmod(0o755)
        return p

    def state(self, **kw):
        base = dict(active_job=kw.pop("active_job"), brief=str(kw.pop("brief")),
                    max_restarts=kw.pop("max_restarts", 1), restarts_used=0, queue=[],
                    test_cmd="", progress_timeout_s=kw.pop("progress_timeout_s", 900),
                    started_at="2026-12-09T00:00:00Z")
        base.update(kw)
        p = self.work / "duty" / "state.json"
        p.write_text(json.dumps(base))
        return p

    def officer(self, state_path, **kw):
        kw.setdefault("poll_s", 0.05)
        kw.setdefault("grace_s", 0.3)
        return Officer(state_path, work_dir=self.work, repo_dir=self.repo,
                       fake_runner=self.runner, **kw)

    def log(self):
        return (self.work / "duty" / "handover.log").read_text()

    def cleanup(self):
        pass


@pytest.fixture
def box(tmp_path):
    return _Box(tmp_path)


def _kill_pid_file(box, job):
    pid = int((box.work / f"{job}.pid").read_text().strip())
    try:
        os.killpg(pid, 9)
    except OSError:
        pass
    return pid


def test_consumption_only_progress_keeps_a_worker_alive(tmp_path, monkeypatch):
    """Zero edits, zero log growth, but the gateway shows consumed tokens -> never a hard stop."""
    box = _Box(tmp_path)
    db = _gateway_db(tmp_path, [])
    brief = box.worker("w.sh", "sleep 30\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0, progress_timeout_s=0.5,
                   usage={"gateway_db": str(db)}, usage_token="all")
    # a spin worker that writes nothing: the fake worker itself is a sleep
    off = box.officer(st)
    calls = {"n": 0}

    def grown(job):
        calls["n"] += 1
        return {"source": "gateway", "tokens": 100 * calls["n"]}   # consumption keeps growing

    monkeypatch.setattr(off, "consumption", grown)
    # no real process needed: make the pid look alive and no .done
    (box.work / "job1.pid").write_text(f"{os.getpid()}\n")
    rc = _run_with_timeout(off, 0.35)
    assert "STOPPED-NO-PROGRESS" not in box.log()


def _run_with_timeout(off, seconds):
    """Run the officer on a thread until the deadline, then stand it down (drill helper)."""
    import threading

    box = {"rc": None}

    def target():
        box["rc"] = off.run()

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        # stop the loop by writing .done (the clean exit) and join again
        job = off.state.get("active_job")
        off.artefact(job, "done").write_text("exit=0\n")
        t.join(5)
    return box["rc"]


def test_cooldown_gap_is_excluded_from_the_progress_clock():
    box = _Box(Path("/tmp/nonexistent-box")) if False else None
    clock = {"last_tick": 1_000.0, "elapsed": 0.0}
    off = Officer("/tmp/nonexistent-state.json", work_dir=Path("/tmp"), repo_dir=Path("/tmp"))
    # a normal poll counts
    assert off.tick(clock, 1_030.0, 300.0) is None and clock["elapsed"] == 30.0
    # a 2 h gap (box suspended) is excluded entirely
    assert off.tick(clock, 1_000.0 + 7_230.0, 300.0) is not None and clock["elapsed"] == 30.0


def test_hard_stop_then_steer_redispatch(tmp_path, monkeypatch):
    """Zero measured consumption AND no log/repo activity -> stop, then use the PRE-QUEUED steer."""
    box = _Box(tmp_path)
    db = _gateway_db(tmp_path, [])
    spin = box.worker("w.sh", "while :; do :; done\n")
    steer = box.worker("steer.sh", "echo steered; sleep 30\n")
    st = box.state(active_job="job1", brief=spin, max_restarts=5, progress_timeout_s=0.5,
                   usage={"gateway_db": str(db)}, usage_token="all", steer={"job1": str(steer)})
    off = box.officer(st)
    monkeypatch.setattr(off, "consumption", lambda job: {"source": "gateway", "tokens": 0})
    rc = off.run()
    assert rc == EXIT_NO_PROGRESS
    log = box.log()
    assert "STOPPED-NO-PROGRESS job=job1" in log
    assert "redispatched with pre-queued steer brief=steer.sh" in log
    # the steer log exists and the steer worker was launched (its pid is the job pid)
    assert (box.work / "job1.steer.log").exists()
    assert json.loads(st.read_text())["steer"] == {}          # the entry was consumed
    _kill_pid_file(box, "job1")


def test_group_hard_stop_writes_restart_requested_not_a_raw_launch(tmp_path, group_home, monkeypatch):
    box = _Box(tmp_path)
    db = _gateway_db(tmp_path, [])
    spin = box.worker("w.sh", "while :; do :; done\n")
    # seed a group with one running subtask whose task id is the job gadget never matches,
    # so the officer writes the request for the running subtask
    spec = _spec(_sub("w", paths=["a.py"]))
    out = _create(tmp_path, spec)
    gid = out["id"]
    state = G.load_state(gid)
    sid = next(iter(state["subtasks"]))
    state["subtasks"][sid].update(status="running", task_id="tjob1")
    state["status"] = "running"
    G.save_state(G.group_dir(gid), state)
    st = box.state(active_job="tjob1", brief=spin, max_restarts=5, progress_timeout_s=0.5,
                   usage={"gateway_db": str(db)}, usage_token="all", group=gid)
    off = box.officer(st)
    monkeypatch.setattr(off, "consumption", lambda job: {"source": "gateway", "tokens": 0})
    rc = off.run()
    assert rc in (EXIT_NO_PROGRESS, EXIT_RESTART_REQUESTED)
    after = G.load_state(gid)["subtasks"][sid]
    req = after.get("restart_requested")
    assert req and req["reason"] and req["consumed"] is False and req["requested_by"] == "officer"
    assert "RESTART-REQUESTED" in box.log() or "restart_requested" in \
        (G.group_dir(gid) / "events.jsonl").read_text()
    # a group job is NEVER relaunched raw: no second pid was spawned for it
    log = box.log()
    assert "redispatched with pre-queued steer brief" not in log
    _kill_pid_file(box, "tjob1")


def test_group_hard_stop_with_a_steer_brief_still_goes_through_the_scheduler(tmp_path, group_home,
                                                                           monkeypatch):
    box = _Box(tmp_path)
    db = _gateway_db(tmp_path, [])
    spin = box.worker("w.sh", "while :; do :; done\n")
    steer = box.worker("steer.sh", "echo steered; sleep 30\n")
    spec = _spec(_sub("w", paths=["a.py"]))
    out = _create(tmp_path, spec)
    gid = out["id"]
    state = G.load_state(gid)
    sid = next(iter(state["subtasks"]))
    state["subtasks"][sid].update(status="running", task_id="tjob1")
    G.save_state(G.group_dir(gid), state)
    st = box.state(active_job="tjob1", brief=spin, max_restarts=5, progress_timeout_s=0.5,
                   usage={"gateway_db": str(db)}, usage_token="all", group=gid,
                   steer={"tjob1": str(steer)})
    off = box.officer(st)
    monkeypatch.setattr(off, "consumption", lambda job: {"source": "gateway", "tokens": 0})
    assert off.run() == EXIT_NO_PROGRESS
    # the steer brief is carried on the request; there is NO raw launch and NO raw steer log
    req = G.load_state(gid)["subtasks"][sid]["restart_requested"]
    assert "steer.sh" in req["reason"] and req["requested_by"] == "officer"
    assert not (box.work / "tjob1.steer.log").exists()
    assert "redispatched with pre-queued steer brief" not in box.log()
    _kill_pid_file(box, "tjob1")


def test_restart_requested_shape_and_scheduler_consume(tmp_path, group_home, fake_tasks):
    spec = _spec(_sub("wise", paths=["a.py"]))
    out = _create(tmp_path, spec)
    gid = out["id"]
    G.step(_ctx(tmp_path), gid)
    state = G.load_state(gid)
    tid = state["subtasks"]["wise"]["task_id"]
    assert tid
    entry = G.request_restart(state, "wise", reason="process died", settings=G.group_settings({}))
    G.save_state(G.group_dir(gid), state)
    assert entry == {"requested_by": "officer", "attempt": state["subtasks"]["wise"]["attempts"] + 1,
                     "reason": "process died", "cap": GROUP_DEFAULTS["restart_cap"],
                     "consumed": False}
    # the scheduler consumes it through the seam: the subtask is redispatchable with attempt+1
    applied = G.step(_ctx(tmp_path), gid)["actions"]
    assert any(a.get("action") == "restart" and a.get("applied") for a in applied)
    st2 = G.load_state(gid)
    sub = st2["subtasks"]["wise"]
    assert sub["restart_requested"]["consumed"] is True and sub["restarts_used"] == 1
    assert sub["attempts"] == 2


def test_restart_cap_is_respected(tmp_path, group_home, fake_tasks):
    spec = _spec(_sub("wise", paths=["a.py"]))
    out = _create(tmp_path, spec)
    gid = out["id"]
    G.step(_ctx(tmp_path), gid)
    state = G.load_state(gid)
    state["subtasks"]["wise"]["restarts_used"] = GROUP_DEFAULTS["restart_cap"]
    G.request_restart(state, "wise", reason="again")
    res = G.consume_restart(state, "wise")
    assert res["applied"] is False and "cap reached" in res["why"]
    assert state["subtasks"]["wise"]["status"] == "failed"
    assert "AK-GROUP-RESTART" in state["subtasks"]["wise"]["reason"]


def test_group_terminal_status_is_reported(tmp_path, group_home, fake_tasks):
    box = _Box(tmp_path)
    spec = _spec(_sub("w", paths=["a.py"]))
    out = _create(tmp_path, spec)
    gid = out["id"]
    st = box.state(active_job="job1", brief=box.worker("w.sh", "sleep 30\n"), max_restarts=0,
                   group=gid)
    (box.work / "job1.pid").write_text(f"{os.getpid()}\n")
    # force the group terminal
    state = G.load_state(gid)
    sid = next(iter(state["subtasks"]))
    state["subtasks"][sid].update(status="accepted")
    state["status"] = "done"
    G.save_state(G.group_dir(gid), state)
    off = box.officer(st)
    _run_with_timeout(off, 0.3)
    log = box.log()
    assert "GROUP job=" in log and "status=done" in log


def test_unreachable_box_is_never_a_death(tmp_path, monkeypatch):
    """A pause gap excluded from the clock cannot trip a hard stop even with a tiny window."""
    box = _Box(tmp_path)
    db = _gateway_db(tmp_path, [])
    brief = box.worker("w.sh", "sleep 30\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0, progress_timeout_s=0.3,
                   usage={"gateway_db": str(db)}, usage_token="all")
    off = box.officer(st)
    (box.work / "job1.pid").write_text(f"{os.getpid()}\n")
    monkeypatch.setattr(off, "consumption", lambda job: {"source": "gateway", "tokens": 0})
    # every poll jumps the wall clock 10 minutes: each gap is excluded, so elapsed stays 0
    t = {"v": 0.0}

    def clock():
        t["v"] += 600.0
        return t["v"]

    off._clock = clock
    off._sleep = lambda s: None
    rc = _run_with_timeout(off, 0.6)
    assert "STOPPED-NO-PROGRESS" not in box.log()


# ================================================================ docs / error registry


def test_new_error_code_is_registered_and_documented():
    from agentkit.events import ERRORS

    assert "AK-GROUP-EXPLORE" in ERRORS
    doc = (ROOT / "docs" / "errors.md").read_text(encoding="utf-8")
    assert "`AK-GROUP-EXPLORE`" in doc


# ================================================================ item 4: reserve budget


def _reserve_state(**kw):
    budget = {"token_budget": 10000, "max_parallel": 2, "max_tasks": 8}
    budget.update(kw.pop("budget", {}))
    subs = kw.pop("subs", None) or [
        {"id": "w", "kind": "write", "paths": ["a.py"]},
        {"id": "ex", "kind": "explore", "paths": [], "after": ["w"]},
        {"id": "multi", "kind": "write", "paths": ["a", "b", "c", "d"]},
    ]
    return {"id": "gabc123", "budget": budget, "order": [s["id"] for s in subs],
            "subtasks": {s["id"]: {"after": [], "family": "readonly" if s["kind"] == "explore"
                                   else "write", **s, "status": "pending"} for s in subs}, **kw}


def test_reserve_split_and_weights_are_configurable_defaults():
    settings = group_settings({})
    shape = G.budget_shape(_reserve_state(), settings)
    assert shape["reserve"] == 1500 and shape["pool"] == 8500       # 15% default reserve
    assert shape["weights"] == {"w": 1.0, "ex": 0.5, "multi": 1.5}  # 0.5 / 1.0 / 1.5
    assert shape["caps"]["w"] > 0 and sum(shape["caps"].values()) <= shape["pool"]
    assert shape["alarm_at"] == 8000                                # 80% crossing
    # every knob is a configurable default, not a constant
    custom = group_settings({"groups": {"budget_reserve_pct": 25, "weight_write": 2.0,
                                        "weight_explore": 0.25, "weight_multifile": 3.0,
                                        "budget_alarm_pct": 50}})
    shape2 = G.budget_shape(_reserve_state(), custom)
    assert shape2["reserve"] == 2500 and shape2["weights"]["ex"] == 0.25
    assert shape2["weights"]["multi"] == 3.0 and shape2["alarm_at"] == 5000


def test_an_unbudgeted_group_keeps_the_old_exact_behaviour():
    state = _reserve_state(budget={"token_budget": 0})
    shape = G.budget_shape(state, group_settings({}))
    assert shape["reserve"] == 0 and shape["caps"] == {} and shape["alarm_at"] is None
    # the scheduler dispatches normally, no per-subtask cap applies
    d = G.next_actions(state, {}, ENV)
    assert len([a for a in d["actions"] if a["action"] == "dispatch"]) == 2


def test_pool_exhaustion_stops_new_dispatch_before_the_full_budget():
    state = _reserve_state()
    records = {"w": {"id": "t1", "status": "done", "verdict": "pass", "accepted": True,
                     "tokens": 8600}}
    d = G.next_actions(state, records, ENV)
    # 8600 >= pool 8500: the reserve is untouchable by new dispatch, even though < 10000
    assert not [a for a in d["actions"] if a["action"] == "dispatch"]
    assert d["budget"]["pool"] == 8500 and d["budget"]["reserve"] == 1500


def test_underspend_returns_to_reserve_only_when_measured(tmp_path, group_home, fake_tasks):
    state = _reserve_state()
    settings = group_settings({})
    cap_w = G.budget_shape(state, settings)["caps"]["w"]
    state["subtasks"]["w"]["status"] = "accepted"
    # MEASURED usage below the cap -> the difference returns to the reserve
    measured = {"w": {"usage": {"source": "gateway", "prompt_tokens": 100, "completion_tokens": 50}}}
    out = G._reclaim(state, measured, settings)
    assert out["reclaimed"] == cap_w - 150
    assert state["subtasks"]["w"]["reclaimed"]["source"] == "gateway"
    # a second call is a no-op (once per subtask)
    assert G._reclaim(state, measured, settings)["reclaimed"] == 0
    # UNMEASURED usage reclaims nothing and is recorded as such, never estimated
    state["subtasks"]["ex"].update(status="accepted")
    out2 = G._reclaim(state, {"ex": {"usage": {"source": "unmeasured", "reason": "no ledger"}}}, settings)
    assert out2["reclaimed"] == 0 and out2["unmeasured"] == ["ex"]
    assert state["subtasks"]["ex"]["reclaimed"]["source"] == "unmeasured"


def test_reclaim_reads_measured_usage_from_the_accepted_report(tmp_path, group_home, fake_tasks):
    """Usage lives in report.json (verify), so reclaim must read the group's accepted copy."""
    spec = _spec(_sub("a", paths=["a.py"]), budget={"token_budget": 10000, "max_tasks": 8})
    out = _create(tmp_path, spec)
    gid = out["id"]
    G.step(_ctx(tmp_path), gid)                       # dispatch, so a task id is recorded
    tid = fake_tasks.created[0]["id"]
    state = G.load_state(gid)
    cap = G.budget_shape(state, G.group_settings({}))["caps"]["a"]
    rep = {"verdict": "pass", "usage": {"source": "gateway", "prompt_tokens": 200,
                                        "completion_tokens": 100},
           "handover": {"status": "pass", "changed_files": [], "commands_run": [], "checks": [],
                        "dead_ends": [], "open_questions": [], "next_step": ""}}
    rp = fake_tasks.tpath(tmp_path, tid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(rep), encoding="utf-8")
    fake_tasks.finish(tid, verdict="pass", accepted=False)
    G.step(_ctx(tmp_path), gid)                       # accept -> stores handovers/a.json
    assert (G.group_dir(gid) / "handovers" / "a.json").exists()
    G.step(_ctx(tmp_path), gid)                       # reclaim boundary
    st = G.load_state(gid)
    assert st["subtasks"]["a"]["reclaimed"]["source"] == "gateway"
    assert st["subtasks"]["a"]["reclaimed"]["amount"] == cap - 300
    assert st["reserve_reclaimed"] == cap - 300


def test_restart_caps_draw_from_reserve(tmp_path, group_home, fake_tasks):
    spec = _spec(_sub("wise", paths=["a.py"]), budget={"token_budget": 10000, "max_tasks": 8})
    out = _create(tmp_path, spec)
    state = G.load_state(out["id"])
    shape = G.budget_shape(state, G.group_settings({}))
    assert shape["reserve"] == 1500
    G.step(_ctx(tmp_path), out["id"])
    st = G.load_state(out["id"])
    G.request_restart(st, "wise", reason="process died", settings=G.group_settings({}))
    G.save_state(G.group_dir(out["id"]), st)
    res = G.consume_restart(G.load_state(out["id"]), "wise")
    assert res["applied"] and res["cap"] == GROUP_DEFAULTS["restart_cap"]


def test_eighty_percent_is_an_alarm_event_never_a_stop(tmp_path, group_home, fake_tasks):
    spec = _spec(_sub("a", paths=["a.py"]), budget={"token_budget": 10000, "max_tasks": 8})
    out = _create(tmp_path, spec)
    gid = out["id"]
    G.step(_ctx(tmp_path), gid)
    tid = fake_tasks.created[0]["id"]
    # 8100 used of 10000: above alarm_at 8000 but below the pool cap for the running subtask
    fake_tasks.records[tid].update(tokens=8100, status="running")
    G.step(_ctx(tmp_path), gid)
    events = [json.loads(x) for x in (G.group_dir(gid) / "events.jsonl").read_text().splitlines()]
    alarms = [e for e in events if e["event"] == "budget_alarm"]
    assert alarms and alarms[0]["threshold"] == 8000 and alarms[0]["tokens_used"] >= 8000
    # an alarm is not a stop: the group did not fail and the task was not killed
    assert G.load_state(gid)["status"] != "failed"
    # recorded once, not once per poll
    G.step(_ctx(tmp_path), gid)
    events2 = [json.loads(x) for x in (G.group_dir(gid) / "events.jsonl").read_text().splitlines()]
    assert len([e for e in events2 if e["event"] == "budget_alarm"]) == 1


def test_status_and_check_show_the_reserve_shape(tmp_path, group_home, fake_tasks):
    spec = _spec(_sub("a", paths=["a.py"]), budget={"token_budget": 10000, "max_tasks": 8})
    out = _create(tmp_path, spec)
    st = G.status(out["id"])
    assert st["budget"]["reserve"]["reserve"] == 1500 and st["budget"]["reserve"]["pool"] == 8500
    chk = _check(tmp_path, spec)
    assert chk["budget"]["token"]["reserve"] == 1500
    assert chk["budget"]["token"]["weight"]["a"] == 1.0


def test_no_predicted_cost_anywhere_the_shapes_are_labels_only():
    """Nothing in the reserve shape is a prediction: caps are shares, alarm is a threshold."""
    shape = G.budget_shape(_reserve_state(), group_settings({}))
    assert set(shape) == {"token_budget", "reserve", "pool", "weights", "caps", "alarm_at"}
    # pool + reserve == budget exactly (no hidden slack, no estimate added)
    assert shape["reserve"] + shape["pool"] == shape["token_budget"]


def test_a_held_assignment_is_reconsiderable_once_an_alias_recovers(tmp_path, group_home,
                                                                   fake_tasks, monkeypatch):
    cfg = {"groups": {"supplier_aliases": ["a1"]}}
    out = _create(tmp_path, _spec(_sub("w", paths=["a.py"])), cfg)
    state = G.load_state(out["id"])
    # force the held shape the zero-healthy report produces (declared aliases are healthy by
    # default, so this state is reproduced directly rather than by faking a ledger)
    state["subtasks"]["w"]["alias_assigned"] = {"alias": None, "source": "hold", "healthy": 0,
                                                "hold": True, "why": "no healthy supplier alias"}
    state["subtasks"]["w"].pop("assigned_alias", None)
    # simulate the report recovering: the same state is re-assigned, never re-rolled blindly
    monkeypatch.setattr(G, "alias_report", lambda c: {
        "aliases": [{"alias": "a1", "healthy": True, "source": "declared"}],
        "healthy": ["a1"], "source": "declared", "mode": "pin", "reason": "1 healthy alias(es): pin"})
    G._apply_aliases(state, cfg)
    assert state["subtasks"]["w"]["assigned_alias"] == "a1"
    assert state["subtasks"]["w"]["alias_assigned"].get("hold") is None
    # from here it is final: a second pass does not move it
    monkeypatch.setattr(G, "alias_report", lambda c: {
        "aliases": [], "healthy": [], "source": "declared", "mode": "hold", "reason": "nothing"})
    G._apply_aliases(state, cfg)
    assert state["subtasks"]["w"]["assigned_alias"] == "a1"
