"""Regression tests for GitHub issue #64 — crash-safe duty settlement.

Covers:
1. queue-head launch/unlink is intent-first and idempotent (plain + sealed);
2. best-of-N group settlement writes winner/cards/state before deleting seals;
3. restarted ``<key>-retry1`` inherits the original sealed association;
4. full queue briefs carrying ``sealed_checks`` are launched and gated;
5. status/list wait bound, detached supervisor reaping, sealed-check process
   group/orphan handling, quota classification, janitor retention, duplicate
   queue keys.

The crash tests SIGKILL a subprocess at each ``write_state`` / ``_write_card``
/ ``_write_group_winner`` call and assert a rerun reaches the same outcome as
an uninterrupted pass.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import NEXT, VENDOR, base_env, make_repo, run_cli, wait_terminal, write_stub
from test_issue59 import _queue_file, _read, _synthetic_run, _wait_for

PASS_CMD = [sys.executable, "-c", "import sys; sys.exit(0)"]
FAIL_CMD = [sys.executable, "-c", "import sys; sys.exit(3)"]


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _supervise_with_sigkill(
    runs_dir: Path,
    target: str,
    nth: int,
    *,
    after: bool = False,
    env: dict | None = None,
    must_exist: list[Path] | None = None,
) -> int:
    """Run ``supervise_once`` in a child and SIGKILL it at call *nth* of *target*.

    The child monkeypatches the supervisor function, optionally invoking the
    original first (``after=True`` covers a kill after the atomic write landed),
    then kills itself with SIGKILL.  A real kill -9 cannot run finally blocks.
    """
    code = (
        "import os, signal, sys\n"
        f"sys.path.insert(0, {str(NEXT)!r})\n"
        f"sys.path.insert(0, {str(VENDOR)!r})\n"
        "from agentkit import supervisor\n"
        "from agentkit.store import RunStore\n"
        f"orig = getattr(supervisor, {target!r})\n"
        "counter = {'n': 0}\n"
        "def wrapped(*args, **kwargs):\n"
        "    counter['n'] += 1\n"
        f"    if counter['n'] == {int(nth)} and not {bool(after)!r}:\n"
        f"        for _p in {[str(x) for x in (must_exist or [])]!r}:\n"
        "            if not os.path.exists(_p): raise SystemExit(77)\n"
        "        os.kill(os.getpid(), signal.SIGKILL)\n"
        "    result = orig(*args, **kwargs)\n"
        f"    if counter['n'] == {int(nth)} and {bool(after)!r}:\n"
        f"        for _p in {[str(x) for x in (must_exist or [])]!r}:\n"
        "            if not os.path.exists(_p): raise SystemExit(77)\n"
        "        os.kill(os.getpid(), signal.SIGKILL)\n"
        "    return result\n"
        f"setattr(supervisor, {target!r}, wrapped)\n"
        f"supervisor.supervise_once(RunStore({str(runs_dir)!r}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env or base_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode


def _keys_for_run(runs_dir: Path, key: str) -> str | None:
    data = _read(runs_dir / "keys.json") if (runs_dir / "keys.json").is_file() else {}
    rid = data.get(key) if isinstance(data, dict) else None
    return rid if isinstance(rid, str) and (runs_dir / rid).is_dir() else None


def _state(run_dir: Path) -> dict:
    return _read(run_dir / "supervisor-state.json")


def _cancel_runs(runs_dir: Path, run_ids: list[str], env: dict) -> None:
    for rid in run_ids:
        if not rid or not (runs_dir / rid).is_dir():
            continue
        try:
            run_cli(
                ["run", "cancel", rid, "--runs-dir", str(runs_dir)],
                env=env,
                timeout=10,
            )
        except Exception:
            pass


def _blocking_stub(tmp_path: Path) -> tuple[Path, dict]:
    """A stub transcript whose worker blocks in a shell sleep (cancelled later)."""
    stub = write_stub(tmp_path, ["sleep 5"], name="blocking-stub.json")
    return stub, base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})


def _success_stub(tmp_path: Path, name: str = "success-stub.json") -> dict:
    stub = write_stub(
        tmp_path,
        ["printf 'x\\n' >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name=name,
    )
    return base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})


def _child_zombies(parent_pid: int) -> list[int]:
    out: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            fields = stat.rsplit(")", 1)[1].split()
            state, ppid = fields[0], int(fields[1])
        except (OSError, IndexError, ValueError):
            continue
        if ppid == parent_pid and state == "Z":
            out.append(int(entry.name))
    return out


# ---------------------------------------------------------------------------
# 1a. plain queue head: intent persisted before unlink / idempotent launch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target,nth,after",
    [
        ("write_state", 1, False),
        ("write_state", 1, True),
        ("write_state", 2, False),
        ("write_state", 2, True),
    ],
)
def test_plain_queue_chain_sigkill_write_points(tmp_path, repo, target, nth, after):
    runs_dir = tmp_path / "runs"
    _synthetic_run(runs_dir, repo, "r-plain-parent", state="done", key="parent-key")
    _queue_file(
        runs_dir,
        "001.json",
        {"key": "next-one", "repo": str(repo), "task": "one", "wall_minutes": 1},
    )
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "next-two", "repo": str(repo), "task": "two", "wall_minutes": 1},
    )
    stub, env = _blocking_stub(tmp_path)
    launched: list[str] = []
    try:
        require = [runs_dir / "queue" / "001.json"] if nth == 1 else []
        rc = _supervise_with_sigkill(
            runs_dir, target, nth, after=after, env=env, must_exist=require
        )
        assert rc == -signal.SIGKILL, f"expected SIGKILL at {target}#{nth}, rc={rc}"

        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
        )
        assert rc2 == 0, (out2, raw2, err2)

        # Exactly one next brief was claimed; the following head was not.
        assert not (runs_dir / "queue" / "001.json").exists()
        assert (runs_dir / "queue" / "002.json").exists()
        next_one = _keys_for_run(runs_dir, "next-one")
        assert next_one, "queued head was not launched"
        launched.append(next_one)
        assert _keys_for_run(runs_dir, "next-two") is None, "following brief was launched too"
        state = _state(runs_dir / "r-plain-parent")
        assert state["acked_id"]
        assert state["next_started"] is True
    finally:
        _cancel_runs(runs_dir, launched, env)


# ---------------------------------------------------------------------------
# 1b. sealed path: verdict/intent persisted before deleting either queue item
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target,nth,after",
    [
        ("write_state", 1, False),
        ("write_state", 1, True),
        ("write_state", 2, False),
        ("write_state", 2, True),
    ],
)
def test_sealed_queue_chain_sigkill_write_points(tmp_path, repo, target, nth, after):
    runs_dir = tmp_path / "runs"
    _synthetic_run(runs_dir, repo, "r-sealed-parent", state="done", key="sealed-parent")
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-sealed-parent",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20},
        },
    )
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "sealed-next", "repo": str(repo), "task": "next", "wall_minutes": 1},
    )
    _queue_file(
        runs_dir,
        "003.json",
        {"key": "after-sealed", "repo": str(repo), "task": "after", "wall_minutes": 1},
    )
    stub, env = _blocking_stub(tmp_path)
    launched: list[str] = []
    try:
        require = (
            [runs_dir / "queue" / "001.json", runs_dir / "queue" / "002.json"]
            if nth == 1
            else []
        )
        rc = _supervise_with_sigkill(
            runs_dir, target, nth, after=after, env=env, must_exist=require
        )
        assert rc == -signal.SIGKILL, f"expected SIGKILL at {target}#{nth}, rc={rc}"
        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
        )
        assert rc2 == 0, (out2, raw2, err2)

        nxt = _keys_for_run(runs_dir, "sealed-next")
        assert nxt, "sealed pass did not launch the head"
        launched.append(nxt)
        assert _keys_for_run(runs_dir, "after-sealed") is None, (
            "rerun launched a second brief after the sealed head"
        )
        assert not (runs_dir / "queue" / "002.json").exists()
        assert not (runs_dir / "queue" / "001.json").exists()
        assert (runs_dir / "queue" / "003.json").exists()
        card = _read(runs_dir / "inbox" / "r-sealed-parent.json")
        assert card["kind"] == "sealed_pass"
        state = _state(runs_dir / "r-sealed-parent")
        assert state["acked_id"]
        assert state["next_started"] is True
    finally:
        _cancel_runs(runs_dir, launched, env)


# ---------------------------------------------------------------------------
# 2. group settlement: winner/cards/state durable before sealed item deletion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target,nth,after",
    [
        ("_write_group_winner", 1, False),
        ("_write_group_winner", 1, True),
        ("_write_card", 1, False),
        ("_write_card", 2, True),
        ("write_state", 1, False),
        ("write_state", 2, True),
    ],
)
def test_group_settlement_sigkill_write_points(tmp_path, repo, target, nth, after):
    runs_dir = tmp_path / "runs"
    _synthetic_run(runs_dir, repo, "r-ga", state="done", group="gkill")
    _synthetic_run(runs_dir, repo, "r-gb", state="done", group="gkill")
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-ga",
            "group": "gkill",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20},
        },
    )
    _queue_file(
        runs_dir,
        "002.json",
        {
            "run_id": "r-gb",
            "group": "gkill",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20},
        },
    )
    env = base_env()
    rc = _supervise_with_sigkill(
        runs_dir,
        target,
        nth,
        after=after,
        env=env,
        must_exist=[runs_dir / "queue" / "001.json", runs_dir / "queue" / "002.json"],
    )
    assert rc == -signal.SIGKILL, f"expected SIGKILL at {target}#{nth}, rc={rc}"

    rc2, out2, raw2, err2 = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc2 == 0, (out2, raw2, err2)
    winner = _read(runs_dir / "groups" / "gkill.json")
    assert winner["winner_run_id"] == "r-ga"
    cards = {
        p.name: _read(p)["kind"]
        for p in (runs_dir / "inbox").glob("*.json")
    }
    assert cards == {"r-ga.json": "group_winner", "r-gb.json": "group_loser"}
    assert not (runs_dir / "queue" / "001.json").exists()
    assert not (runs_dir / "queue" / "002.json").exists()
    assert "group_failed" not in cards.values()


# ---------------------------------------------------------------------------
# 3. retry inherits original sealed association; chain is gated; no strand
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("binding", ["run_id", "key"])
def test_retry_inherits_sealed_association_and_gates_chain(tmp_path, repo, binding):
    runs_dir = tmp_path / "runs"
    original = _synthetic_run(
        runs_dir,
        repo,
        "r-orig-retry",
        state="failed",
        reason="model_error",
        key="retry-job",
        worktree=True,
    )
    q_assoc = {"sealed_checks": {"cmd": FAIL_CMD, "cwd": "worktree", "timeout_s": 20}}
    if binding == "run_id":
        q_assoc["run_id"] = "r-orig-retry"
    else:
        q_assoc["key"] = "retry-job"
    _queue_file(runs_dir, "001.json", q_assoc)
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "after-retry", "repo": str(repo), "task": "next", "wall_minutes": 1},
    )
    env = _success_stub(tmp_path, name=f"retry-stub-{binding}.json")
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=30
    )
    assert rc == 0, (out, raw, err)
    assert out["restarts"], out
    retry_id = out["restarts"][0]
    wait_terminal(runs_dir, retry_id, env, timeout=30)
    # Give the retry terminal hook a chance, then make sure a pass is done.
    _wait_for(lambda: (runs_dir / "inbox" / f"{retry_id}.json").is_file(), timeout=20)

    card = _read(runs_dir / "inbox" / f"{retry_id}.json")
    assert card["kind"] == "sealed_fail", card
    assert (runs_dir / "queue" / "002.json").exists(), "failed sealed check chained next"
    assert _keys_for_run(runs_dir, "after-retry") is None
    assert not (runs_dir / "queue" / "001.json").exists(), "sealed item was stranded"
    retry_state = _state(runs_dir / retry_id)
    assert retry_state["acked_id"] and retry_state["next_started"] is False

    # Original worktree is no longer pinned by the consumed/stranded seal.
    from agentkit.store import RunStore

    RunStore(runs_dir).janitor()
    assert not (runs_dir / "worktrees" / original.name).exists()


@pytest.mark.parametrize(
    "nth,after",
    [(1, False), (1, True), (2, False), (2, True)],
)
def test_retry_launch_sigkill_write_points(tmp_path, repo, nth, after):
    """Killing during ``_start_restart``/parent ack still yields one retry with
    the inherited sealed association and never re-arms a settled retry."""
    runs_dir = tmp_path / "runs"
    _synthetic_run(
        runs_dir,
        repo,
        "r-retry-crash",
        state="failed",
        reason="model_error",
        key="retry-crash",
        worktree=True,
    )
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-retry-crash",
            "sealed_checks": {"cmd": FAIL_CMD, "cwd": "worktree", "timeout_s": 20},
        },
    )
    stub, env = _blocking_stub(tmp_path)
    launched: list[str] = []
    try:
        rc = _supervise_with_sigkill(
            runs_dir,
            "write_state",
            nth,
            after=after,
            env=env,
            must_exist=[runs_dir / "queue" / "001.json"],
        )
        assert rc == -signal.SIGKILL, f"expected SIGKILL at write_state#{nth}, rc={rc}"

        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
        )
        assert rc2 == 0, (out2, raw2, err2)
        retries = [
            d
            for d in runs_dir.iterdir()
            if d.is_dir()
            and (d / "brief.json").is_file()
            and _read(d / "brief.json").get("key") == "retry-crash-retry1"
        ]
        assert len(retries) == 1, [d.name for d in retries]
        launched.append(retries[0].name)
        retry_brief = _read(retries[0] / "brief.json")
        assert retry_brief.get("sealed_checks"), retry_brief
        assert retry_brief.get("sealed_source_queue") == str(
            (runs_dir / "queue" / "001.json").resolve()
        )
        parent_state = _state(runs_dir / "r-retry-crash")
        assert parent_state["acked_id"]
        assert parent_state["restart_used"] is True
        # The retry has not finished, so its acceptance item must still be
        # present for that retry to consume.
        assert (runs_dir / "queue" / "001.json").exists()
    finally:
        _cancel_runs(runs_dir, launched, env)


# ---------------------------------------------------------------------------
# 4. full queue brief carrying sealed_checks: launch it, then gate on it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sealed_ok", [True, False])
def test_full_brief_with_sealed_checks_launches_and_gates(tmp_path, repo, sealed_ok):
    runs_dir = tmp_path / "runs"
    _synthetic_run(runs_dir, repo, "r-starter", state="done", key="starter")
    _queue_file(
        runs_dir,
        "001.json",
        {
            "key": "full-sealed",
            "repo": str(repo),
            "task": "full sealed brief",
            "wall_minutes": 1,
            "sealed_checks": {
                "cmd": PASS_CMD if sealed_ok else FAIL_CMD,
                "cwd": "/tmp",
                "timeout_s": 20,
            },
        },
    )
    _queue_file(
        runs_dir,
        "002.json",
        {
            "key": "after-full",
            "repo": str(repo),
            "task": "after full",
            "wall_minutes": 1,
        },
    )
    env = _success_stub(tmp_path, name=f"full-sealed-{'ok' if sealed_ok else 'bad'}.json")
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=30
    )
    assert rc == 0, (out, raw, err)
    launched = out["launches"]
    assert launched, out
    launched_id = launched[0]
    assert _read(runs_dir / launched_id / "brief.json")["key"] == "full-sealed", (
        "full brief with sealed_checks was skipped"
    )
    assert not (runs_dir / "queue" / "001.json").exists()
    wait_terminal(runs_dir, launched_id, env, timeout=30)
    _wait_for(lambda: (runs_dir / "inbox" / f"{launched_id}.json").is_file(), timeout=20)
    card = _read(runs_dir / "inbox" / f"{launched_id}.json")
    if sealed_ok:
        assert card["kind"] == "sealed_pass", card
        _wait_for(lambda: _keys_for_run(runs_dir, "after-full") is not None, timeout=20)
        assert not (runs_dir / "queue" / "002.json").exists()
    else:
        assert card["kind"] == "sealed_fail", card
        assert (runs_dir / "queue" / "002.json").exists()
        assert _keys_for_run(runs_dir, "after-full") is None


@pytest.mark.parametrize("nth,after", [(1, False), (1, True), (2, True)])
def test_full_brief_launch_sigkill_write_points(tmp_path, repo, nth, after):
    runs_dir = tmp_path / "runs"
    _synthetic_run(runs_dir, repo, "r-full-parent", state="done", key="full-parent")
    _queue_file(
        runs_dir,
        "001.json",
        {
            "key": "full-crash",
            "repo": str(repo),
            "task": "full crash",
            "wall_minutes": 1,
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20},
        },
    )
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "after-full-crash", "repo": str(repo), "task": "after", "wall_minutes": 1},
    )
    stub, env = _blocking_stub(tmp_path)
    launched: list[str] = []
    try:
        require = [runs_dir / "queue" / "001.json"] if nth == 1 else []
        rc = _supervise_with_sigkill(
            runs_dir, "write_state", nth, after=after, env=env, must_exist=require
        )
        assert rc == -signal.SIGKILL, f"expected SIGKILL at write_state#{nth}, rc={rc}"
        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
        )
        assert rc2 == 0, (out2, raw2, err2)
        rid = _keys_for_run(runs_dir, "full-crash")
        assert rid, "full sealed brief was not launched"
        launched.append(rid)
        assert _keys_for_run(runs_dir, "after-full-crash") is None
        assert _read(runs_dir / rid / "brief.json").get("sealed_checks")
        assert not (runs_dir / "queue" / "001.json").exists()
        assert (runs_dir / "queue" / "002.json").exists()
    finally:
        _cancel_runs(runs_dir, launched, env)


# ---------------------------------------------------------------------------
# 5a. run list bounds the total duty-settle wait, not per unacked run
# ---------------------------------------------------------------------------


def test_run_list_bounds_total_unacked_wait(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    for i in range(6):
        _synthetic_run(runs_dir, repo, f"r-wait-{i}", state="done", key=f"wait-{i}")
    env = base_env()
    t0 = time.monotonic()
    rc, out, raw, err = run_cli(
        ["run", "list", "--runs-dir", str(runs_dir)], env=env, timeout=20
    )
    elapsed = time.monotonic() - t0
    assert rc == 0, (out, raw, err)
    assert len(out["runs"]) == 6
    assert elapsed < 5.0, f"run list waited {elapsed:.2f}s (per-run settle wait leaked)"


# ---------------------------------------------------------------------------
# 5b. detached supervisors are reaped (no zombies in a long-lived caller)
# ---------------------------------------------------------------------------


def test_detached_supervisors_are_reaped(tmp_path):
    from agentkit import supervisor as duty
    from agentkit.store import RunStore

    store = RunStore(tmp_path / "runs")
    store.ensure()
    try:
        for _ in range(8):
            duty.invoke_supervisor(store, wait_s=0.0)
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if not duty._DETACHED_SUPERVISORS and not _child_zombies(os.getpid()):
                break
            time.sleep(0.05)
        assert not _child_zombies(os.getpid()), "detached supervisor left a zombie"
        assert not duty._DETACHED_SUPERVISORS, "detached supervisors not reaped"
    finally:
        for proc in list(duty._DETACHED_SUPERVISORS):
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
        duty._DETACHED_SUPERVISORS.clear()


# ---------------------------------------------------------------------------
# 5c. sealed-check timeout kills the process group; SIGKILL supervisor leaves
#     no orphan and rerun does not start a duplicate live check
# ---------------------------------------------------------------------------


def test_sealed_timeout_kills_process_group(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    child_pid_file = tmp_path / "grandchild.pid"
    check = [
        sys.executable,
        "-c",
        (
            "import pathlib, subprocess, sys; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"pathlib.Path({str(child_pid_file)!r}).write_text(str(p.pid))"
        ),
    ]
    _synthetic_run(runs_dir, repo, "r-timeout", state="done", key="k-timeout")
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-timeout",
            "sealed_checks": {"cmd": check, "cwd": "/tmp", "timeout_s": 1},
        },
    )
    try:
        rc, out, raw, err = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)],
            env=base_env(),
            timeout=25,
        )
        assert rc == 0, (out, raw, err)
        assert child_pid_file.is_file(), "test check did not start"
        grandchild = int(child_pid_file.read_text())
        card = _read(runs_dir / "inbox" / "r-timeout.json")
        assert card["kind"] == "sealed_fail"
        assert card["reason"] == "sealed_check_timeout"
        deadline = time.time() + 2.0
        from agentkit.store import pid_alive

        while time.time() < deadline and pid_alive(grandchild):
            time.sleep(0.05)
        assert not pid_alive(grandchild), "timeout left a grandchild process alive"
    finally:
        if child_pid_file.is_file():
            from agentkit.store import kill_tree

            try:
                kill_tree(int(child_pid_file.read_text()))
            except Exception:
                pass


def test_supervisor_sigkill_mid_sealed_check_no_orphan_or_duplicate(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    pid_file = tmp_path / "check.pid"
    count_file = tmp_path / "check.count"
    check = [
        sys.executable,
        "-c",
        (
            "import os, pathlib, time; "
            f"c = pathlib.Path({str(count_file)!r}); "
            "n = int(c.read_text()) if c.exists() else 0; "
            "c.write_text(str(n + 1)); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); "
            "time.sleep(10) if n == 0 else None"
        ),
    ]
    _synthetic_run(runs_dir, repo, "r-orphan", state="done", key="k-orphan")
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-orphan",
            "sealed_checks": {"cmd": check, "cwd": "/tmp", "timeout_s": 30},
        },
    )
    env = base_env()
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(NEXT)!r})\n"
        f"sys.path.insert(0, {str(VENDOR)!r})\n"
        "from agentkit import supervisor\n"
        "from agentkit.store import RunStore\n"
        f"supervisor.supervise_once(RunStore({str(runs_dir)!r}))\n"
    )
    sup = subprocess.Popen(
        [sys.executable, "-c", code],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    old_pid = None
    try:
        _wait_for(lambda: pid_file.is_file() and pid_file.read_text().strip(), timeout=10)
        old_pid = int(pid_file.read_text())
        from agentkit.store import kill_tree, pid_alive

        assert pid_alive(old_pid), "sealed check did not start"
        sup.kill()
        sup.wait(timeout=5)

        # Rerun immediately: the old check must be gone and only one new check
        # may run (and it exits immediately because n >= 1).
        rc, out, raw, err = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)],
            env=env,
            timeout=30,
        )
        assert rc == 0, (out, raw, err)
        card = _read(runs_dir / "inbox" / "r-orphan.json")
        assert card["kind"] == "sealed_pass", card
        assert count_file.read_text() == "2", "sealed check reran more than once"
        deadline = time.time() + 2.0
        while time.time() < deadline and pid_alive(old_pid):
            time.sleep(0.05)
        assert not pid_alive(old_pid), "SIGKILLed supervisor left an orphan check"
    finally:
        if sup.poll() is None:
            sup.kill()
        try:
            from agentkit.store import kill_tree

            if old_pid:
                kill_tree(old_pid)
            if pid_file.is_file():
                kill_tree(int(pid_file.read_text()))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 5d. quota classifier: structured/HTTP status, not bare text 429
# ---------------------------------------------------------------------------


def test_quota_classifier_uses_structured_http_signals():
    from agentkit.supervisor import _is_quota_error

    # A bare 429 in a request id must not be treated as quota exhaustion.
    assert _is_quota_error({"detail": "request_id=req_429_abc timed out"}) is False
    assert _is_quota_error({"detail": "trace 429 for job"}) is False
    # Real quota signals remain detected.
    assert _is_quota_error({"detail": "model HTTP 429: too many requests"}) is True
    assert _is_quota_error({"detail": "credit balance is too low"}) is True
    assert _is_quota_error({"error": {"status_code": 429}}) is True
    assert _is_quota_error({"error": {"type": "insufficient_quota"}}) is True
    assert _is_quota_error({"error": {"code": "rate_limit_exceeded"}}) is True
    # Existing textual rate-limit forms remain classified.
    assert _is_quota_error({"detail": "RateLimitError: request throttled"}) is True
    assert _is_quota_error({"detail": "insufficient QUOTA for this billing period"}) is True


# ---------------------------------------------------------------------------
# 5e. janitor does not keep worktrees forever for never-acked runs or
#     stranded sealed items (while still sparing a real pending check)
# ---------------------------------------------------------------------------


def test_janitor_removes_never_acked_and_stranded_worktrees(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_run(runs_dir, repo, "r-never-acked", state="done", worktree=True)
    _synthetic_run(
        runs_dir,
        repo,
        "r-stranded",
        state="done",
        worktree=True,
        supervisor_acked=True,
    )
    _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-stranded",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "worktree", "timeout_s": 20},
        },
    )
    _synthetic_run(runs_dir, repo, "r-still-pending", state="done", worktree=True)
    _queue_file(
        runs_dir,
        "002.json",
        {
            "run_id": "r-still-pending",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "worktree", "timeout_s": 20},
        },
    )
    from agentkit.store import RunStore

    RunStore(runs_dir).janitor()
    assert not (runs_dir / "worktrees" / "r-never-acked").exists()
    assert not (runs_dir / "worktrees" / "r-stranded").exists()
    assert (runs_dir / "worktrees" / "r-still-pending").exists(), (
        "janitor removed a worktree needed by a real pending sealed check"
    )


# ---------------------------------------------------------------------------
# 5f. duplicate queue keys: two done runs never both claim the same next
# ---------------------------------------------------------------------------


def test_duplicate_queue_keys_are_claimed_once(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_run(runs_dir, repo, "r-parent-a", state="done", key="parent-a")
    _synthetic_run(runs_dir, repo, "r-parent-b", state="done", key="parent-b")
    _queue_file(
        runs_dir,
        "001.json",
        {"key": "dup-next", "repo": str(repo), "task": "dup one", "wall_minutes": 1},
    )
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "dup-next", "repo": str(repo), "task": "dup two", "wall_minutes": 1},
    )
    stub, env = _blocking_stub(tmp_path)
    launched: list[str] = []
    try:
        rc, out, raw, err = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=20
        )
        assert rc == 0, (out, raw, err)
        assert len(out["launches"]) == 1, out
        rid = _keys_for_run(runs_dir, "dup-next")
        assert rid
        launched.append(rid)
        states = [_state(runs_dir / "r-parent-a"), _state(runs_dir / "r-parent-b")]
        assert sum(1 for s in states if s.get("next_started")) == 1, states
    finally:
        _cancel_runs(runs_dir, launched, env)
