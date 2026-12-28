"""Regression tests for GitHub issue #74 — crash-consistent queue/restart/start_run.

Covers:
1. a full queue brief whose key (or run_id) matches a done run is that run's
   sealed-check item, not a launchable next item;
2. a same-key (self) queue item is consumed exactly once at its run's drain and
   never swallows a following real item;
3. crash recovery only deletes a queue item whose content hash still matches the
   intent; a same-named replacement is left as a new item;
4. keyless queue items and keyless restarts get deterministic keys so a kill -9
   at any write point cannot launch two workers;
5. start_run stages a complete run and atomically renames it, and a registered
   but never-started run is resumed exactly once without a ghost card.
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

from conftest import NEXT, VENDOR, base_env, run_cli, wait_terminal, write_stub

PASS_CMD = [sys.executable, "-c", "import sys; sys.exit(0)"]
FAIL_CMD = [sys.executable, "-c", "import sys; sys.exit(3)"]


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _queue_file(runs_dir: Path, name: str, payload: dict) -> Path:
    q = runs_dir / "queue"
    q.mkdir(parents=True, exist_ok=True)
    p = q / name
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def _make_run(
    runs_dir: Path,
    repo: Path,
    run_id: str,
    *,
    state: str = "done",
    reason: str | None = None,
    key: str | None = None,
    restart_used: bool = False,
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    brief = {
        "run_id": run_id,
        "repo": str(repo),
        "task": f"task for {run_id}",
        "key": key,
        "base": "HEAD",
        "wall_minutes": 1,
    }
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
        "paths": {"status": str((run_dir / "status.json").resolve())},
        "diffstat": "1 file changed",
    }
    (run_dir / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    if restart_used:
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


def _run_dirs(runs_dir: Path) -> list[Path]:
    if not runs_dir.is_dir():
        return []
    ignored = {"worktrees", "queue", "inbox", "groups"}
    return sorted(
        p
        for p in runs_dir.iterdir()
        if p.is_dir()
        and not p.name.startswith(".")
        and p.name not in ignored
        and (p / "status.json").is_file()
    )


def _runs_launched(runs_dir: Path, parent_id: str) -> list[Path]:
    return [p for p in _run_dirs(runs_dir) if p.name != parent_id]


def _visible_run_like_dirs(runs_dir: Path) -> list[Path]:
    """Top-level non-hidden dirs other than the runs-dir utility dirs."""
    ignored = {"worktrees", "queue", "inbox", "groups"}
    if not runs_dir.is_dir():
        return []
    return sorted(
        p
        for p in runs_dir.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name not in ignored
    )


def _keys_map(runs_dir: Path) -> dict:
    p = runs_dir / "keys.json"
    return _read(p) if p.is_file() else {}


def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not reached before timeout")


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


def _blocking_env(tmp_path: Path, name: str = "blocking.json") -> dict:
    stub = write_stub(tmp_path, ["sleep 60"], name=name)
    return base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})


def _supervise_with_sigkill(
    runs_dir: Path,
    target: str,
    nth: int,
    *,
    after: bool = False,
    env: dict | None = None,
    must_exist: list[Path] | None = None,
) -> int:
    """Run supervise_once in a child and SIGKILL at call *nth* of *target*."""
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


def _supervise_with_runner_spawn_sigkill(
    runs_dir: Path, *, env: dict | None = None
) -> int:
    """SIGKILL a supervisor child just before it spawns a worker."""
    code = (
        "import os, signal, sys\n"
        f"sys.path.insert(0, {str(NEXT)!r})\n"
        f"sys.path.insert(0, {str(VENDOR)!r})\n"
        "from agentkit import runner, supervisor\n"
        "from agentkit.store import RunStore\n"
        "orig = runner._spawn_worker\n"
        "def spawn(*args, **kwargs):\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        "runner._spawn_worker = spawn\n"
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


# ---------------------------------------------------------------------------
# 1. full brief key/run_id match -> sealed check, not next launch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sealed_ok", [False, True])
def test_full_brief_matching_manual_key_runs_sealed_check(tmp_path, repo, sealed_ok):
    runs_dir = tmp_path / "runs"
    parent = _make_run(runs_dir, repo, "r-manual-key", state="done", key="K")
    _queue_file(
        runs_dir,
        "001.json",
        {
            "key": "K",
            "repo": str(repo),
            "task": "matching full brief",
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
        {"key": "after-match", "repo": str(repo), "task": "next", "wall_minutes": 1},
    )
    env = _blocking_env(tmp_path, "matching.json")
    launched: list[str] = []
    try:
        rc, out, raw, err = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc == 0, (out, raw, err)
        card = runs_dir / "inbox" / "r-manual-key.json"
        assert card.is_file(), "matching same-key full brief never ran its sealed check"
        kind = _read(card)["kind"]
        assert kind == ("sealed_pass" if sealed_ok else "sealed_fail"), (kind, out)
        assert not (runs_dir / "queue" / "001.json").exists(), "check item was not consumed"
        if sealed_ok:
            assert out["launches"], out
            assert not (runs_dir / "queue" / "002.json").exists()
            launched.extend(out["launches"])
        else:
            assert (runs_dir / "queue" / "002.json").exists(), "failed seal chained next"
            assert out["launches"] == [], out
        state = _read(parent / "supervisor-state.json")
        assert state["acked_id"]
    finally:
        _cancel_runs(runs_dir, launched, env)


def test_full_brief_matching_failed_run_retry_inherits_sealed_check(tmp_path, repo):
    """Self-attack: the same-key full brief matches a FAILED run's retry too."""
    runs_dir = tmp_path / "runs"
    _make_run(
        runs_dir,
        repo,
        "r-failed-key",
        state="failed",
        reason="model_error",
        key="FK",
    )
    _queue_file(
        runs_dir,
        "001.json",
        {
            "key": "FK",
            "repo": str(repo),
            "task": "retry sealed",
            "wall_minutes": 1,
            "sealed_checks": {
                "cmd": FAIL_CMD,
                "cwd": "/tmp",
                "timeout_s": 20,
            },
        },
    )
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "never-chained", "repo": str(repo), "task": "after", "wall_minutes": 1},
    )
    # A fast success stub: the retry completes and must then run the inherited
    # failing sealed check before chaining anything.
    stub = write_stub(
        tmp_path,
        ["printf 'x\\n' >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="retry-fast.json",
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
    )
    assert rc == 0, (out, raw, err)
    assert len(out["restarts"]) == 1, out
    retry_id = out["restarts"][0]
    wait_terminal(runs_dir, retry_id, env, timeout=25)
    # Let the retry's own terminal hook settle, then run one deterministic pass.
    _wait_for(lambda: (runs_dir / "inbox" / f"{retry_id}.json").is_file(), timeout=20)
    card = _read(runs_dir / "inbox" / f"{retry_id}.json")
    assert card["kind"] == "sealed_fail", card
    assert not (runs_dir / "queue" / "001.json").exists(), "sealed item stranded"
    assert (runs_dir / "queue" / "002.json").exists(), "failed seal chained next"
    assert _keys_map(runs_dir).get("never-chained") is None


# ---------------------------------------------------------------------------
# 2. self-key item consumed exactly once and never swallows following item
# ---------------------------------------------------------------------------


def test_self_key_queue_item_consumed_at_matching_drain(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    parent = _make_run(runs_dir, repo, "r-self", state="done", key="SELF")
    _queue_file(
        runs_dir,
        "001.json",
        {"key": "SELF", "repo": str(repo), "task": "self item", "wall_minutes": 1},
    )
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "job2", "repo": str(repo), "task": "job two", "wall_minutes": 1},
    )
    _queue_file(
        runs_dir,
        "003.json",
        {"key": "job3", "repo": str(repo), "task": "job three", "wall_minutes": 1},
    )
    env = _blocking_env(tmp_path, "self-drain.json")
    launched: list[str] = []
    try:
        rc, out, raw, err = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc == 0, (out, raw, err)
        assert not (runs_dir / "queue" / "001.json").exists(), "self item was left behind"
        assert not (runs_dir / "queue" / "002.json").exists(), "job2 was not launched"
        assert (runs_dir / "queue" / "003.json").exists(), "job3 was swallowed early"
        assert _keys_map(runs_dir).get("job2"), "job2 did not launch"
        assert _keys_map(runs_dir).get("job3") is None
        assert out["launches"] and out["launches"][0] == _keys_map(runs_dir)["job2"], out
        launched.extend(out["launches"])
        state = _read(parent / "supervisor-state.json")
        assert state["next_started"] is True
    finally:
        _cancel_runs(runs_dir, launched, env)


def test_acked_old_self_key_item_does_not_swallow_following_item(tmp_path, repo):
    """Exact regression: a later done run must not record the old finished run
    as its launched next and swallow job3."""
    runs_dir = tmp_path / "runs"
    old = _make_run(runs_dir, repo, "r-old-manual", state="done", key="OLD")
    _write_json(
        old / "supervisor-state.json",
        {
            "acked_id": "r-old-manual:1",
            "actions": [],
            "retry_count": 0,
            "restart_used": False,
            "next_started": False,
        },
    )
    _make_run(runs_dir, repo, "r-later", state="done", key="LATER")
    _queue_file(
        runs_dir,
        "001.json",
        {"key": "OLD", "repo": str(repo), "task": "stale self", "wall_minutes": 1},
    )
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "job2", "repo": str(repo), "task": "job two", "wall_minutes": 1},
    )
    _queue_file(
        runs_dir,
        "003.json",
        {"key": "job3", "repo": str(repo), "task": "job three", "wall_minutes": 1},
    )
    env = _blocking_env(tmp_path, "acked-self.json")
    launched: list[str] = []
    try:
        rc, out, raw, err = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc == 0, (out, raw, err)
        assert not (runs_dir / "queue" / "001.json").exists(), "stale self item not consumed"
        assert not (runs_dir / "queue" / "002.json").exists(), "job2 did not launch"
        assert (runs_dir / "queue" / "003.json").exists(), "job3 was swallowed"
        launched_id = _keys_map(runs_dir).get("job2")
        assert launched_id, "job2 was not launched"
        launched.append(launched_id)
        # The later done run must launch job2, not re-use the old finished run.
        assert launched_id != "r-old-manual"
        assert out["launches"] == [launched_id], out
    finally:
        _cancel_runs(runs_dir, launched, env)


# ---------------------------------------------------------------------------
# 3. intent content-hash verification before deleting queue items
# ---------------------------------------------------------------------------


def test_recovery_leaves_replaced_same_named_queue_file(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _make_run(runs_dir, repo, "r-parent", state="done", key="PARENT")
    qfile = _queue_file(
        runs_dir,
        "001.json",
        {"key": "first-next", "repo": str(repo), "task": "original", "wall_minutes": 1},
    )
    env = _blocking_env(tmp_path, "replace-q.json")
    launched: list[str] = []
    try:
        rc = _supervise_with_sigkill(
            runs_dir,
            "write_state",
            1,
            after=True,
            env=env,
            must_exist=[qfile],
        )
        assert rc == -signal.SIGKILL, rc
        # Manager replaces the same-named file with a brand-new task before
        # recovery runs.
        replacement = {
            "key": "brand-new",
            "repo": str(repo),
            "task": "new task in same file",
            "wall_minutes": 1,
        }
        new_text = json.dumps(replacement, sort_keys=True)
        qfile.write_text(new_text, encoding="utf-8")

        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc2 == 0, (out2, raw2, err2)
        assert qfile.is_file(), "recovery deleted a replaced queue file"
        assert qfile.read_text(encoding="utf-8") == new_text
        # It must now be treated as a new item: a later done run launches it.
        _make_run(runs_dir, repo, "r-parent-2", state="done", key="PARENT2")
        rc3, out3, raw3, err3 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc3 == 0, (out3, raw3, err3)
        new_id = _keys_map(runs_dir).get("brand-new")
        assert new_id, "replacement queue item was not treated as new/launchable"
        launched.append(new_id)
    finally:
        _cancel_runs(runs_dir, launched, env)


def test_recovery_leaves_same_content_different_name(tmp_path, repo):
    """Self-attack: renamed content at a new path is never deleted by an old
    intent that remembers the old path."""
    runs_dir = tmp_path / "runs"
    _make_run(runs_dir, repo, "r-parent", state="done", key="PARENT")
    old = _queue_file(
        runs_dir,
        "001.json",
        {"key": "next-a", "repo": str(repo), "task": "same content", "wall_minutes": 1},
    )
    env = _blocking_env(tmp_path, "rename-q.json")
    launched: list[str] = []
    try:
        rc = _supervise_with_sigkill(
            runs_dir, "write_state", 1, after=True, env=env, must_exist=[old]
        )
        assert rc == -signal.SIGKILL, rc
        renamed = runs_dir / "queue" / "009.json"
        old.rename(renamed)
        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc2 == 0, (out2, raw2, err2)
        assert renamed.is_file(), "recovery deleted a renamed queue file"
        assert not old.exists()
    finally:
        _cancel_runs(runs_dir, launched, env)


def test_recovery_leaves_replaced_sealed_association_file(tmp_path, repo):
    """The sealed_queue field of an intent is hash-bound too."""
    runs_dir = tmp_path / "runs"
    _make_run(runs_dir, repo, "r-sealed-parent", state="done", key="SP")
    qfile = _queue_file(
        runs_dir,
        "001.json",
        {
            "run_id": "r-sealed-parent",
            "sealed_checks": {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20},
        },
    )
    env = base_env()
    rc = _supervise_with_sigkill(
        runs_dir, "write_state", 1, after=True, env=env, must_exist=[qfile]
    )
    assert rc == -signal.SIGKILL, rc
    replacement = {"run_id": "r-sealed-parent", "task": "replacement task"}
    new_text = json.dumps(replacement, sort_keys=True)
    qfile.write_text(new_text, encoding="utf-8")
    rc2, out2, raw2, err2 = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
    )
    assert rc2 == 0, (out2, raw2, err2)
    assert qfile.is_file(), "sealed intent recovery deleted a replaced file"
    assert qfile.read_text(encoding="utf-8") == new_text


# ---------------------------------------------------------------------------
# 4. keyless queue / restart deterministic keys under kill -9
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("sealed", [None, "pass"])
def test_keyless_queue_kill_point_launches_exactly_one(tmp_path, repo, after, sealed):
    runs_dir = tmp_path / "runs"
    _make_run(runs_dir, repo, "r-parent", state="done", key="PARENT")
    payload = {"repo": str(repo), "task": "keyless head", "wall_minutes": 1}
    if sealed:
        payload["sealed_checks"] = {"cmd": PASS_CMD, "cwd": "/tmp", "timeout_s": 20}
    _queue_file(runs_dir, "001.json", payload)
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "tail", "repo": str(repo), "task": "tail", "wall_minutes": 1},
    )
    env = _blocking_env(tmp_path, f"keyless-{after}.json")
    launched: list[str] = []
    try:
        rc = _supervise_with_sigkill(
            runs_dir,
            "write_state",
            1,
            after=after,
            env=env,
            must_exist=[runs_dir / "queue" / "001.json"],
        )
        assert rc == -signal.SIGKILL, rc
        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc2 == 0, (out2, raw2, err2)
        spawned = _runs_launched(runs_dir, "r-parent")
        assert len(spawned) == 1, [d.name for d in spawned]
        launched.append(spawned[0].name)
        brief = _read(spawned[0] / "brief.json")
        assert isinstance(brief.get("key"), str) and brief["key"], (
            "keyless queue item did not get a deterministic key"
        )
        assert not (runs_dir / "queue" / "001.json").exists()
        assert (runs_dir / "queue" / "002.json").exists(), "following item launched early"
    finally:
        _cancel_runs(runs_dir, launched, env)


@pytest.mark.parametrize("nth", [1, 2])
@pytest.mark.parametrize("after", [False, True])
def test_keyless_restart_kill_point_launches_exactly_one(tmp_path, repo, after, nth):
    runs_dir = tmp_path / "runs"
    _make_run(
        runs_dir,
        repo,
        "r-parent-fail",
        state="failed",
        reason="model_error",
        key=None,
    )
    env = _blocking_env(tmp_path, f"keyless-retry-{after}.json")
    launched: list[str] = []
    try:
        rc = _supervise_with_sigkill(
            runs_dir, "write_state", nth, after=after, env=env
        )
        assert rc == -signal.SIGKILL, rc
        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc2 == 0, (out2, raw2, err2)
        spawned = _runs_launched(runs_dir, "r-parent-fail")
        assert len(spawned) == 1, [d.name for d in spawned]
        launched.append(spawned[0].name)
        brief = _read(spawned[0] / "brief.json")
        assert isinstance(brief.get("key"), str) and brief["key"], (
            "keyless retry did not get a deterministic key"
        )
    finally:
        _cancel_runs(runs_dir, launched, env)


@pytest.mark.parametrize("mode", ["keyed", "keyless"])
def test_supervisor_killed_inside_queue_start_run_launches_once(tmp_path, repo, mode):
    """Supervisor SIGKILLed after atomic registration but before worker spawn:
    the deterministic queue key makes recovery launch exactly one worker."""
    runs_dir = tmp_path / "runs"
    _make_run(runs_dir, repo, "r-parent", state="done", key="PARENT")
    payload = {"repo": str(repo), "task": "queue start kill", "wall_minutes": 1}
    if mode == "keyed":
        payload["key"] = "q-start-key"
    _queue_file(runs_dir, "001.json", payload)
    _queue_file(
        runs_dir,
        "002.json",
        {"key": "tail-after-start-kill", "repo": str(repo), "task": "tail", "wall_minutes": 1},
    )
    env = _blocking_env(tmp_path, f"start-kill-{mode}.json")
    launched: list[str] = []
    try:
        rc = _supervise_with_runner_spawn_sigkill(runs_dir, env=env)
        assert rc == -signal.SIGKILL, rc
        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc2 == 0, (out2, raw2, err2)
        spawned = _runs_launched(runs_dir, "r-parent")
        assert len(spawned) == 1, [d.name for d in spawned]
        launched.append(spawned[0].name)
        brief = _read(spawned[0] / "brief.json")
        assert isinstance(brief.get("key"), str) and brief["key"]
        if mode == "keyless":
            assert brief["key"].startswith("akq-")
        assert not (runs_dir / "queue" / "001.json").exists()
        assert (runs_dir / "queue" / "002.json").exists()
    finally:
        _cancel_runs(runs_dir, launched, env)


def test_supervisor_killed_inside_keyless_restart_start_run_launches_once(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _make_run(
        runs_dir,
        repo,
        "r-parent-fail",
        state="failed",
        reason="model_error",
        key=None,
    )
    env = _blocking_env(tmp_path, "keyless-retry-start-kill.json")
    launched: list[str] = []
    try:
        rc = _supervise_with_runner_spawn_sigkill(runs_dir, env=env)
        assert rc == -signal.SIGKILL, rc
        rc2, out2, raw2, err2 = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc2 == 0, (out2, raw2, err2)
        spawned = _runs_launched(runs_dir, "r-parent-fail")
        assert len(spawned) == 1, [d.name for d in spawned]
        launched.append(spawned[0].name)
        brief = _read(spawned[0] / "brief.json")
        assert isinstance(brief.get("key"), str) and brief["key"]
    finally:
        _cancel_runs(runs_dir, launched, env)


def test_concurrent_supervise_once_launches_one_worker(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _make_run(runs_dir, repo, "r-parent", state="done", key="PARENT")
    _queue_file(
        runs_dir,
        "001.json",
        {"repo": str(repo), "task": "concurrent keyless", "wall_minutes": 1},
    )
    env = _blocking_env(tmp_path, "concurrent-supervise.json")
    launched: list[str] = []
    try:
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(NEXT)!r})\n"
            f"sys.path.insert(0, {str(VENDOR)!r})\n"
            "from agentkit import supervisor\n"
            "from agentkit.store import RunStore\n"
            f"supervisor.supervise_once(RunStore({str(runs_dir)!r}))\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=25)
            assert proc.returncode == 0, (out, err)
        spawned = _runs_launched(runs_dir, "r-parent")
        assert len(spawned) == 1, [d.name for d in spawned]
        launched.append(spawned[0].name)
    finally:
        _cancel_runs(runs_dir, launched, env)


def test_keyless_identical_items_get_distinct_deterministic_keys(tmp_path, repo):
    """Documented collision semantics: a keyless item's deterministic key is
    derived from its queue filename plus content, so two identical payloads in
    different files are two distinct items and each launches once."""
    runs_dir = tmp_path / "runs"
    _make_run(runs_dir, repo, "r-parent-a", state="done", key="A")
    _make_run(runs_dir, repo, "r-parent-b", state="done", key="B")
    payload = {"repo": str(repo), "task": "identical", "wall_minutes": 1}
    _queue_file(runs_dir, "001.json", payload)
    _queue_file(runs_dir, "002.json", payload)
    env = _blocking_env(tmp_path, "dup-keyless.json")
    launched: list[str] = []
    try:
        rc, out, raw, err = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=25
        )
        assert rc == 0, (out, raw, err)
        spawned = _runs_launched(runs_dir, "r-parent-a")
        spawned = [d for d in spawned if d.name not in ("r-parent-b",)]
        assert len(spawned) == 2, [d.name for d in spawned]
        keys = {_read(d / "brief.json")["key"] for d in spawned}
        assert len(keys) == 2, keys
        assert all(isinstance(k, str) and k for k in keys)
        assert not (runs_dir / "queue" / "001.json").exists()
        assert not (runs_dir / "queue" / "002.json").exists()
        launched.extend(d.name for d in spawned)
    finally:
        _cancel_runs(runs_dir, launched, env)


# ---------------------------------------------------------------------------
# 5. atomic start_run / registered-but-never-started recovery
# ---------------------------------------------------------------------------


def _start_kill_driver(
    args: list[str],
    *,
    patch_expr: str,
    env: dict,
) -> int:
    """Run CLI in a child with an injected patch that SIGKILLs the manager."""
    code = (
        "import os, signal, sys\n"
        f"sys.path.insert(0, {str(NEXT)!r})\n"
        f"sys.path.insert(0, {str(VENDOR)!r})\n"
        "from agentkit import runner, store as st\n"
        f"{patch_expr}\n"
        "from agentkit import cli\n"
        "raise SystemExit(cli.main(sys.argv[1:]))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode


def _find_single_run(runs_dir: Path) -> Path:
    dirs = _run_dirs(runs_dir)
    assert len(dirs) == 1, [d.name for d in dirs]
    return dirs[0]


@pytest.mark.parametrize(
    "point", ["after_worktree", "before_key", "after_key", "before_worker", "after_worker"]
)
def test_start_run_kill_points_no_duplicate_and_no_ghost_card(tmp_path, repo, point):
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        ["printf 'ok\\n' >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name=f"atomic-{point}.json",
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    key = f"atomic-{point}"
    args = [
        "run",
        "start",
        "--repo",
        str(repo),
        "--task",
        "atomic start",
        "--key",
        key,
        "--runs-dir",
        str(runs_dir),
    ]
    if point == "after_worktree":
        patch = (
            "orig_cw = runner.create_worktree\n"
            "def _cw(*a, **kw):\n"
            "    orig_cw(*a, **kw)\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "runner.create_worktree = _cw"
        )
    elif point == "before_key":
        patch = (
            "orig_set = st.RunStore.set_key\n"
            "def _set(self, k, rid):\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "st.RunStore.set_key = _set"
        )
    elif point == "after_key":
        patch = (
            "orig_set = st.RunStore.set_key\n"
            "def _set(self, k, rid):\n"
            "    orig_set(self, k, rid)\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "st.RunStore.set_key = _set"
        )
    elif point == "before_worker":
        patch = (
            "orig_sw = runner._spawn_worker\n"
            "def _sw(*a, **kw):\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "runner._spawn_worker = _sw"
        )
    else:
        patch = (
            "orig_sw = runner._spawn_worker\n"
            "def _sw(*a, **kw):\n"
            "    p = orig_sw(*a, **kw)\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return p\n"
            "runner._spawn_worker = _sw"
        )
    rc = _start_kill_driver(args, patch_expr=patch, env=env)
    assert rc == -signal.SIGKILL, (point, rc)

    # Rerun the same-key start: it must resume the one registered run rather
    # than creating a second run or returning a never-executed one.
    rc2, out2, raw2, err2 = run_cli(args, env=env, timeout=25)
    assert rc2 == 0, (point, out2, raw2, err2)
    assert len(_run_dirs(runs_dir)) == 1, [d.name for d in _run_dirs(runs_dir)]
    assert len(_visible_run_like_dirs(runs_dir)) == 1, [
        d.name for d in _visible_run_like_dirs(runs_dir)
    ]
    rid = out2["run_id"]
    final = wait_terminal(runs_dir, rid, env, timeout=25)
    assert final["state"] == "done", (point, final)
    # No ghost crash/wall_limit card for the single successful run.
    card = runs_dir / "inbox" / f"{rid}.json"
    if card.is_file():
        assert _read(card).get("kind") not in ("sealed_fail",), (point, _read(card))
        assert _read(card).get("reason") not in ("crash", "wall_limit"), (point, _read(card))


def test_supervisor_recovers_registered_then_same_key_start_no_duplicate(tmp_path, repo):
    """Kill between atomic rename and keys.json, let a supervisor recover the
    registered run, then same-key start must still return that one run."""
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        ["printf 'ok\\n' >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="recover-then-start.json",
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    key = "recover-same-key"
    args = [
        "run",
        "start",
        "--repo",
        str(repo),
        "--task",
        "recover then start",
        "--key",
        key,
        "--runs-dir",
        str(runs_dir),
    ]
    patch = (
        "orig_set = st.RunStore.set_key\n"
        "def _set(self, k, rid):\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        "st.RunStore.set_key = _set"
    )
    rc = _start_kill_driver(args, patch_expr=patch, env=env)
    assert rc == -signal.SIGKILL, rc
    rd = _find_single_run(runs_dir)
    rc_sup, out_sup, raw_sup, err_sup = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=30
    )
    assert rc_sup == 0, (out_sup, raw_sup, err_sup)
    wait_terminal(runs_dir, rd.name, env, timeout=25)
    # The supervisor repaired keys.json; same-key rerun must be idempotent.
    rc2, out2, raw2, err2 = run_cli(args, env=env, timeout=25)
    assert rc2 == 0, (out2, raw2, err2)
    assert out2["run_id"] == rd.name
    assert len(_run_dirs(runs_dir)) == 1
    assert len(_visible_run_like_dirs(runs_dir)) == 1


def test_keyless_start_run_registered_recovery_no_ghost(tmp_path, repo):
    """Kill a keyless start between registration and spawn, then recovery must
    start the task exactly once and produce no ghost crash/wall_limit card."""
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        ["printf 'ok\\n' >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="keyless-atomic.json",
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    args = [
        "run",
        "start",
        "--repo",
        str(repo),
        "--task",
        "keyless atomic",
        "--runs-dir",
        str(runs_dir),
    ]
    patch = (
        "orig_sw = runner._spawn_worker\n"
        "def _sw(*a, **kw):\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        "runner._spawn_worker = _sw"
    )
    rc = _start_kill_driver(args, patch_expr=patch, env=env)
    assert rc == -signal.SIGKILL, rc
    rd = _find_single_run(runs_dir)
    assert _read(rd / "status.json")["state"] == "running"
    # Recovery via supervisor must start it, not leave a ghost that later
    # becomes a crash/wall_limit card.
    rc2, out2, raw2, err2 = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=30
    )
    assert rc2 == 0, (out2, raw2, err2)
    final = wait_terminal(runs_dir, rd.name, env, timeout=25)
    assert final["state"] == "done", final
    assert len(_run_dirs(runs_dir)) == 1
    card = runs_dir / "inbox" / f"{rd.name}.json"
    if card.is_file():
        assert _read(card).get("reason") not in ("crash", "wall_limit"), _read(card)
