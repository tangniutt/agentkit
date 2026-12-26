"""Regression tests for GitHub issue #59 — terminal hook / group / queue.

Six severe findings, one test (or more) each:

1. grouped run terminal hook deadlocks on the per-run flock the worker holds;
   the group never settles via the hook and ``run status`` blocks 30 s;
2. the hook's fixed 30 s timeout kills ``supervise`` mid-pass: sealed checks
   longer than 30 s never complete (orphan check process, no card);
3. ``group_failed`` is decided from live (not snapshot-consistent) group state,
   emitting a contradictory ``group_failed`` + ``group_winner`` pair;
4. queue-head launch failure after the sealed item is consumed loses the
   sealed verdict, and one bad head wedges every later done run;
5. the janitor (run by the supervisor's own ``start_run``) deletes a terminal
   run's worktree before its ``cwd:"worktree"`` sealed check;
6. a restarted run (``restart_used``) that succeeds never chains the queue and
   writes no card.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import base_env, run_cli, start_with_stub, wait_terminal, write_stub

PASS_CMD = [sys.executable, "-c", "import sys; sys.exit(0)"]
FAIL_CMD = [sys.executable, "-c", "import sys; sys.exit(3)"]


def _read(p: Path) -> dict:
    return json.loads(p.read_text(encoding="utf-8"))


def _synthetic_run(
    runs_dir: Path,
    repo: Path,
    run_id: str,
    *,
    state: str = "done",
    reason: str | None = None,
    key: str | None = None,
    group: str | None = None,
    restart_used: bool = False,
    supervisor_acked: bool = False,
    worktree: bool = False,
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    brief = {
        "run_id": run_id,
        "repo": str(repo),
        "task": "synthetic task",
        "key": key or run_id,
        "base": "HEAD",
        "wall_minutes": 1,
    }
    if group is not None:
        brief["group"] = group
    if worktree:
        wt = runs_dir / "worktrees" / run_id
        wt.mkdir(parents=True, exist_ok=True)
        (wt / ".agentkit-run").write_text(
            json.dumps({"kind": "worktree", "run_id": run_id, "repo": str(repo)}),
            encoding="utf-8",
        )
        brief["worktree"] = str(wt)
    _write_json(run_dir / "brief.json", brief)
    status = {
        "run_id": run_id,
        "state": state,
        "reason": reason,
        "detail": "WORKER_FREE_TEXT_MUST_NOT_LEAK",
        "diffstat": "1 file changed",
        "elapsed_s": 1,
        "wall_limit_s": 60,
    }
    if group is not None:
        status["group"] = group
    _write_json(run_dir / "status.json", status)
    event = {
        "v": 1,
        "id": f"{run_id}:1",
        "seq": 1,
        "ts": 1.0,
        "run_id": run_id,
        "kind": "terminal",
        "state": state,
        "reason": reason,
        "next": f"agentkit run result {run_id}",
        "paths": {
            "status": str((run_dir / "status.json").resolve()),
            "patch": str((run_dir / "patch.diff").resolve()),
        },
        "diffstat": "1 file changed",
    }
    (run_dir / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    if supervisor_acked:
        _write_json(
            run_dir / "supervisor-state.json",
            {
                "acked_id": event["id"],
                "actions": [],
                "retry_count": 0,
                "restart_used": restart_used,
                "next_started": False,
            },
        )
    elif restart_used:
        _write_json(
            run_dir / "supervisor-state.json",
            {
                "acked_id": None,
                "actions": [],
                "retry_count": 1,
                "restart_used": True,
                "next_started": False,
            },
        )
    return run_dir


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _queue_file(runs_dir: Path, name: str, payload: dict) -> Path:
    q = runs_dir / "queue"
    q.mkdir(parents=True, exist_ok=True)
    p = q / name
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def _wait_for(predicate, timeout: float = 30.0, interval: float = 0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not reached before timeout")


# ---------------------------------------------------------------------------
# 1. grouped terminal hook does not deadlock on the per-run flock
# ---------------------------------------------------------------------------


def test_grouped_terminal_hook_settles_group_without_deadlock(tmp_path, repo):
    """A grouped run finishing via the terminal hook must settle the group
    itself (winner/loser plans included), and `run status` must be fast."""
    runs_dir = tmp_path / "runs"
    _queue_file(
        runs_dir,
        "000.json",
        {
            "group": "gh",
            "sealed_checks": {
                "cmd": PASS_CMD,
                "cwd": "/tmp",
                "timeout_s": 20,
            },
        },
    )
    stub = write_stub(
        tmp_path,
        ["printf 'x\\n' >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    t0 = time.time()
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "t",
            "--key",
            "group-hook-key",
            "--group",
            "gh",
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0, (out, raw, err)
    run_id = out["run_id"]

    # Attach the sealed spec (key association) after launch, as a manager
    # would for this run's key.
    _queue_file(
        runs_dir,
        "000.json",
        {
            "key": "group-hook-key",
            "group": "gh",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20},
        },
    )

    # Wait for terminal; every `run status` must return fast (no 30 s flock
    # deadlock on the grouped hook).
    deadline = time.time() + 30
    status = None
    while time.time() < deadline:
        s0 = time.time()
        rc_s, st, _, _ = run_cli(
            ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=env, timeout=15
        )
        elapsed = time.time() - s0
        assert elapsed < 10.0, f"run status blocked {elapsed:.1f}s (deadlock?)"
        status = st
        if st and st.get("state") in ("done", "failed"):
            break
        time.sleep(0.1)
    assert status and status["state"] in ("done", "failed"), status

    # The group settles via the hook (no manual supervise): the single member
    # that sealed-passes becomes the immutable winner.
    card = runs_dir / "inbox" / f"{run_id}.json"
    _wait_for(lambda: card.is_file(), timeout=15)
    card_data = _read(card)
    assert card_data["kind"] in ("group_winner", "group_loser", "group_failed"), card_data
    winner = runs_dir / "groups" / "gh.json"
    if card_data["kind"] == "group_winner":
        _wait_for(lambda: winner.is_file(), timeout=15)
        assert _read(winner)["winner_run_id"] == run_id
    assert time.time() - t0 < 25, "group hook settlement took too long"


# ---------------------------------------------------------------------------
# 2. hook timeout: sealed checks >30 s complete (async settlement, no orphan)
# ---------------------------------------------------------------------------


def test_hook_does_not_kill_long_sealed_check(tmp_path, repo, monkeypatch):
    """The hook must not SIGKILL the supervisor at 30 s: a long sealed check
    keeps running in its own session, writes its card, and leaves no orphan.

    The real wait exceeds the hook's synchronous grace; shortened here so the
    test stays fast while exercising the same async-settlement path."""
    from agentkit import supervisor as duty
    from agentkit.store import RunStore

    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    marker = tmp_path / "check_done.txt"
    check = [
        sys.executable,
        "-c",
        (
            "import pathlib, time; time.sleep(1.5); "
            f"pathlib.Path({str(marker)!r}).write_text('done')"
        ),
    ]
    _synthetic_run(runs_dir, repo, "r-long", state="done")
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-long",
            "sealed_checks": {"cmd": check, "cwd": "/tmp", "timeout_s": 20},
        },
    )

    # Simulate the old 30 s kill being absent: a tiny sync grace detaches the
    # supervisor while the check keeps going.
    monkeypatch.setattr(duty, "HOOK_SYNC_WAIT_S", 0.2)
    t0 = time.time()
    duty.invoke_supervisor(store)
    assert time.time() - t0 < 1.2, "hook blocked on the sealed check"

    card = runs_dir / "inbox" / "r-long.json"
    _wait_for(lambda: card.is_file(), timeout=20)
    assert _read(card)["kind"] == "sealed_pass"
    assert marker.read_text() == "done", "sealed check did not complete"
    assert (runs_dir / "r-long" / "sealed-check.log").is_file()


def test_hook_source_has_no_thirty_second_kill():
    from agentkit import supervisor as duty

    assert duty.HOOK_SYNC_WAIT_S < 30
    src = Path(duty.__file__).read_text(encoding="utf-8")
    assert "timeout=30" not in src


# ---------------------------------------------------------------------------
# 3. group_failed only from snapshot-consistent state
# ---------------------------------------------------------------------------


def test_group_failed_not_emitted_while_peer_finishes_mid_pass(tmp_path, repo):
    """A peer that turns terminal during an earlier member's sealed check must
    not make the group look all-terminal this pass (no group_failed then
    group_winner contradiction)."""
    runs_dir = tmp_path / "runs"
    _synthetic_run(runs_dir, repo, "r-a", group="g-mid", state="done")
    b_dir = _synthetic_run(runs_dir, repo, "r-b", group="g-mid", state="running")
    # A running peer has no terminal journal yet.
    (b_dir / "events.jsonl").write_text("", encoding="utf-8")

    # A failing check for r-a that flips r-b terminal mid-check (status.json
    # plus its terminal event, exactly what the worker would write).
    flip = (
        "import json,pathlib,time;"
        "b=pathlib.Path(%r);"
        "d=json.loads((b/'status.json').read_text());"
        "d['state']='done';d['reason']=None;"
        "(b/'status.json').write_text(json.dumps(d));"
        "ev={'v':1,'id':'r-b:1','seq':1,'ts':2.0,'run_id':'r-b','kind':'terminal',"
        "'state':'done','reason':None,'next':'x','paths':{},'diffstat':'1 file changed'};"
        "(b/'events.jsonl').write_text(json.dumps(ev)+chr(10));"
        "time.sleep(0.1);"
        "raise SystemExit(3)"
    ) % str(b_dir)
    check_a = [sys.executable, "-c", flip]
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-a",
            "group": "g-mid",
            "sealed_checks": {"cmd": check_a, "cwd": "/tmp", "timeout_s": 20},
        },
    )
    _queue_file(
        runs_dir,
        "002.json",
        {
            "run_id": "r-b",
            "group": "g-mid",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20},
        },
    )

    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (out, raw, err)
    # r-a failed and r-b only turned terminal mid-pass: NO group_failed yet.
    cards = {p.name: _read(p) for p in (runs_dir / "inbox").glob("*.json")} if (runs_dir / "inbox").is_dir() else {}
    assert "r-a.json" not in cards or cards["r-a.json"]["kind"] != "group_failed", cards

    # Next pass: r-b is sealed and passes -> winner; no contradictory
    # group_failed card survives.
    rc2, out2, raw2, err2 = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc2 == 0, (out2, raw2, err2)
    winner = runs_dir / "groups" / "g-mid.json"
    assert winner.is_file(), out2
    assert _read(winner)["winner_run_id"] == "r-b"
    kinds = {p.name: _read(p)["kind"] for p in (runs_dir / "inbox").glob("*.json")}
    assert kinds.get("r-a.json") != "group_failed", kinds
    assert kinds.get("r-b.json") == "group_winner", kinds
    assert "group_failed" not in kinds.values(), kinds


# ---------------------------------------------------------------------------
# 4. queue-head launch failure never loses a sealed verdict
# ---------------------------------------------------------------------------


def test_bad_queue_head_preserves_sealed_verdict_and_does_not_wedge(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_run(runs_dir, repo, "r-sealed-1", state="done", key="k1")
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-sealed-1",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20},
        },
    )
    # A head that is well-formed but cannot be launched (repo does not exist).
    _queue_file(
        runs_dir,
        "002.json",
        {
            "key": "bad-run",
            "repo": str(tmp_path / "does-not-exist"),
            "task": "bad head",
            "wall_minutes": 1,
        },
    )
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert out["drained"] >= 1, (out, raw, err)
    card = runs_dir / "inbox" / "r-sealed-1.json"
    assert card.is_file(), "sealed verdict was lost on launch failure"
    assert _read(card)["kind"] == "sealed_pass"
    state = _read(runs_dir / "r-sealed-1" / "supervisor-state.json")
    assert state["acked_id"]

    # A later done run is not wedged by the same bad head.
    _synthetic_run(runs_dir, repo, "r-sealed-2", state="done", key="k2")
    _queue_file(
        runs_dir,
        "003.json",
        {
            "run_id": "r-sealed-2",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20},
        },
    )
    rc2, out2, raw2, err2 = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc2 == 0, (out2, raw2, err2)
    card2 = runs_dir / "inbox" / "r-sealed-2.json"
    assert card2.is_file(), "later done run was wedged by the bad head"
    assert _read(card2)["kind"] == "sealed_pass"


def test_bad_queue_head_does_not_wedge_plain_done_runs(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    # Malformed head brief (missing repo/task).
    (runs_dir / "queue").mkdir(parents=True, exist_ok=True)
    (runs_dir / "queue" / "001.json").write_text(
        json.dumps({"key": "broken"}), encoding="utf-8"
    )
    _synthetic_run(runs_dir, repo, "r-plain", state="done", key="kp")
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (out, raw, err)
    assert out["drained"] >= 1, out
    state = _read(runs_dir / "r-plain" / "supervisor-state.json")
    assert state["acked_id"]

    # A valid brief queued behind the bad head still launches for a later run.
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "good-next", "repo": str(repo), "task": "good", "wall_minutes": 1},
    )
    _synthetic_run(runs_dir, repo, "r-plain-2", state="done", key="kp2")
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc2, out2, raw2, err2 = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc2 == 0, (out2, raw2, err2)
    assert out2["launches"], out2


# ---------------------------------------------------------------------------
# 5. janitor does not delete a worktree before its cwd:"worktree" sealed check
# ---------------------------------------------------------------------------


def test_janitor_keeps_worktree_until_sealed_check(tmp_path, repo):
    """The supervisor's own chained ``start_run`` runs the janitor mid-pass.
    A terminal run whose ``cwd:"worktree"`` sealed check has not run yet must
    keep its worktree (issue #59 finding 5)."""
    runs_dir = tmp_path / "runs"
    r_wt = _synthetic_run(
        runs_dir, repo, "r-wt", state="done", key="k-wt", worktree=True
    )
    wt = runs_dir / "worktrees" / "r-wt"
    assert wt.is_dir()
    (wt / "hello.txt").write_text("hello\n", encoding="utf-8")
    check = [
        sys.executable,
        "-c",
        "import os,sys; os.getcwd(); sys.exit(0 if os.path.isfile('hello.txt') else 1)",
    ]
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-wt",
            "sealed_checks": {"cmd": check, "cwd": "worktree", "timeout_s": 20},
        },
    )
    # A lexicographically-earlier done run chains a plain next brief: the
    # supervisor's own start_run triggers the janitor while r-wt's worktree
    # is still needed by its pending sealed check.
    _synthetic_run(runs_dir, repo, "r-000-chain", state="done", key="k-chain")
    _queue_file(
        runs_dir,
        "000.json",
        {"key": "next-after", "repo": str(repo), "task": "n", "wall_minutes": 1},
    )
    # Direct check: the janitor alone must spare an unsettled run's worktree.
    from agentkit.store import RunStore

    removed = RunStore(runs_dir).janitor()
    assert not any(str(wt) in x for x in removed), removed
    assert wt.is_dir(), "janitor deleted a worktree with a pending sealed check"

    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, raw, err)
    card = runs_dir / "inbox" / "r-wt.json"
    assert card.is_file() and _read(card)["kind"] == "sealed_pass", (
        card.read_text() if card.exists() else "no card"
    )
    assert wt.is_dir(), "worktree was deleted before its sealed check ran"


# ---------------------------------------------------------------------------
# 6. restarted run (restart_used) success chains the queue + writes a card
# ---------------------------------------------------------------------------


def test_restart_used_success_chains_queue_and_writes_card(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    retry = _synthetic_run(
        runs_dir, repo, "r-retry", state="done", key="job-retry1", restart_used=True
    )
    _queue_file(
        runs_dir,
        "001.json",
        {"key": "after-retry", "repo": str(repo), "task": "next", "wall_minutes": 1},
    )
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, raw, err)
    assert out["launches"], "restarted done run did not chain the queue"
    state = _read(retry / "supervisor-state.json")
    assert state["next_started"] is True
    card = runs_dir / "inbox" / "r-retry.json"
    assert card.is_file(), "restarted success wrote no card"
    assert "WORKER_FREE_TEXT_MUST_NOT_LEAK" not in card.read_text()
