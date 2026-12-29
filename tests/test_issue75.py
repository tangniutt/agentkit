"""Regression tests for GitHub issue #75 (after #74).

Covers:
1. failure outputs never drop ``reason`` or ``next`` due to line truncation;
2. slow worktree / delayed pid write is not misjudged as "worker was never
   launched" (grace counts from actual spawn / launch marker);
3. process-group cleanup verifies process identity before killing, so a
   recycled pgid belonging to an unrelated group survives;
4. malformed/deep/non-UTF-8/wrong-type JSON never produces a traceback or
   empty stdout, and one poisoned run cannot break run listing.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import (
    NEXT,
    VENDOR,
    base_env,
    make_repo,
    run_cli,
    start_with_stub,
    wait_terminal,
    write_stub,
)

KNOWN_FAILURE_REASONS = {
    "step_limit",
    "wall_limit",
    "model_error",
    "crash",
    "empty_submission",
    "needs_input",
    "cancelled",
    "env_error",
}

DEEP_JSON = ("[" * 20000 + "]" * 20000).encode("utf-8")
BAD_VALUE_JSON = b'{"task":"\xff\xfe"}'
TRUNCATED_JSON = b'{"task": "unterminated"'
WRONG_TYPE_JSONS = [b"[]", b'"not-an-object"', b"42"]


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            value = predicate()
        except Exception:  # noqa: BLE001 - polling helper
            value = None
        last = value
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not reached before timeout; last={last!r}")


def _assert_single_json_line(proc_stdout: str, proc_stderr: str) -> dict:
    assert "Traceback" not in proc_stderr, proc_stderr[-2000:]
    raw = proc_stdout.strip()
    assert raw, f"empty stdout; stderr={proc_stderr[-2000:]}"
    assert len(raw.splitlines()) == 1, f"expected one JSON line, got {raw!r}"
    out = json.loads(raw)
    assert isinstance(out, dict), out
    return out


def _assert_json_error(rc: int, parsed, raw: str, stderr: str) -> dict:
    assert rc != 0, (rc, raw, stderr[-1000:])
    out = _assert_single_json_line(raw, stderr)
    assert out.get("reason") in KNOWN_FAILURE_REASONS, out
    assert isinstance(out.get("next"), str) and out["next"], out
    return out


def _run_dirs(runs_dir: Path) -> list[Path]:
    if not runs_dir.is_dir():
        return []
    ignored = {"worktrees", "queue", "inbox", "groups"}
    return sorted(
        p
        for p in runs_dir.iterdir()
        if p.is_dir()
        and not p.is_symlink()
        and not p.name.startswith(".")
        and p.name not in ignored
    )


# ---------------------------------------------------------------------------
# 1. Failure truncation never drops reason/next
# ---------------------------------------------------------------------------


def _synthetic_failed_run(
    runs_dir: Path,
    run_id: str,
    *,
    reason: str = "crash",
    detail: str | None = None,
    repo: Path | None = None,
    task: str = "t",
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    brief = {
        "run_id": run_id,
        "repo": str((repo or run_dir).resolve()),
        "task": task,
        "base": "HEAD",
        "base_sha": "0" * 40,
        "wall_minutes": 1,
        "wall_limit_s": 60,
    }
    _write_json(run_dir / "brief.json", brief)
    status = {
        "run_id": run_id,
        "state": "failed",
        "reason": reason,
        "step": 0,
        "elapsed_s": 1,
        "wall_limit_s": 60,
    }
    if detail is not None:
        status["detail"] = detail
    _write_json(run_dir / "status.json", status)
    return run_dir


def _long_path(root: Path, total: int) -> Path:
    """Build a legal path with many <=100-char components and ~total length."""
    path = root
    while len(str(path)) < total:
        remain = total - len(str(path))
        path = path / ("d" * max(1, min(100, remain)))
    return path / "runs"


@pytest.mark.parametrize("pad", [300, 850])
def test_failure_status_and_result_keep_reason_and_complete_next(tmp_path, pad):
    runs_dir = _long_path(tmp_path, pad)
    run_id = "r-long-failure"
    long_reason = "empty_submission"
    _synthetic_failed_run(
        runs_dir,
        run_id,
        reason=long_reason,
        detail="x" * 500,
        repo=tmp_path / ("repo" + "p" * 180),
    )

    for cmd in ("status", "result"):
        rc, out, raw, err = run_cli(
            ["run", cmd, run_id, "--runs-dir", str(runs_dir)], env=base_env()
        )
        assert rc == 1, (cmd, raw, err)
        assert out is not None, (cmd, raw, err)
        assert out.get("reason") == long_reason, (cmd, out)
        assert isinstance(out.get("next"), str) and out["next"], (cmd, out)
        line = raw.strip()
        assert len(line.splitlines()) == 1, (cmd, raw)
        # Complete executable next: every path is present untruncated.
        tokens = shlex.split(out["next"])
        assert "--runs-dir" in tokens, (cmd, tokens)
        assert Path(tokens[tokens.index("--runs-dir") + 1]).resolve() == runs_dir.resolve()
        if cmd == "result":
            assert "--task-brief" in tokens, tokens
            brief_arg = Path(tokens[tokens.index("--task-brief") + 1])
            assert brief_arg.name == "brief.json" and brief_arg.is_file()


def test_bounded_status_view_keeps_nonempty_reason_and_whole_next():
    from agentkit import cli

    huge_next = "agentkit run result r-x --runs-dir /" + ("z" * 2000)
    view = {
        "run_id": "r-x",
        "state": "failed",
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": 60,
        "reason": "empty_submission",
        "next": huge_next,
    }
    bounded, line = cli._bounded_status_view(view, free_fields=("detail", "reason"))
    assert bounded.get("reason") == "empty_submission"
    assert bounded["next"] == huge_next
    assert line == __import__("agentkit.runner", fromlist=["one_line"]).one_line(bounded)
    assert "Traceback" not in line


def test_run_list_at_long_runs_dir_is_single_line_json(tmp_path):
    runs_dir = _long_path(tmp_path, 850)
    _synthetic_failed_run(runs_dir, "r-list-long", reason="crash")
    rc, out, raw, err = run_cli(
        ["run", "list", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (raw, err)
    _assert_single_json_line(raw, err)
    assert any(item.get("run_id") == "r-list-long" for item in out.get("runs", []))


# ---------------------------------------------------------------------------
# 2. Slow worktree / spawn grace
# ---------------------------------------------------------------------------


def _run_cli_patched(
    args: list[str], *, patch_expr: str, env: dict, timeout: float = 30
) -> subprocess.CompletedProcess:
    code = (
        "import os, signal, sys, time\n"
        f"sys.path.insert(0, {str(NEXT)!r})\n"
        f"sys.path.insert(0, {str(VENDOR)!r})\n"
        "from agentkit import runner\n"
        f"{patch_expr}\n"
        "from agentkit import cli\n"
        "raise SystemExit(cli.main(sys.argv[1:]))\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_slow_worktree_kill_before_spawn_recovers_exactly_once(tmp_path, repo):
    """Worktree prep >5s must not let the guardian declare never-launched
    before the #74 registered-run recovery can spawn the single worker."""
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        ["printf 'ok\\n' >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="slow-worktree.json",
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    key = "issue75-slow-worktree"
    args = [
        "run",
        "start",
        "--repo",
        str(repo),
        "--task",
        "slow worktree",
        "--key",
        key,
        "--runs-dir",
        str(runs_dir),
    ]
    patch = (
        "orig_cw = runner.create_worktree\n"
        "def _cw(*a, **kw):\n"
        "    time.sleep(5.3)\n"
        "    return orig_cw(*a, **kw)\n"
        "runner.create_worktree = _cw\n"
        "orig_sw = runner._spawn_worker\n"
        "def _sw(*a, **kw):\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        "runner._spawn_worker = _sw\n"
    )
    proc = _run_cli_patched(args, patch_expr=patch, env=env, timeout=30)
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stdout, proc.stderr)
    assert len(_run_dirs(runs_dir)) == 1

    # Let the already-spawned guardian take its pass after the manager dies.
    time.sleep(1.0)
    rc_sup, out_sup, raw_sup, err_sup = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=30
    )
    assert rc_sup == 0, (out_sup, raw_sup, err_sup)
    rid = _run_dirs(runs_dir)[0].name
    final = wait_terminal(runs_dir, rid, env, timeout=25)
    assert final["state"] == "done", final
    worktree_hello = runs_dir / "worktrees" / rid / "hello.txt"
    assert worktree_hello.read_text(encoding="utf-8").count("ok") == 1
    assert len(_run_dirs(runs_dir)) == 1


@pytest.mark.parametrize("launch_state", ["registered", "starting", "started"])
def test_guardian_does_not_false_fail_while_spawn_grace_is_active(
    tmp_path, launch_state
):
    """Guardian must not use an old pre-worktree started_at to declare a
    registered/just-spawned worker dead before its spawn marker grace expires."""
    runs_dir = tmp_path / "runs"
    rid = f"r-guard-{launch_state}"
    run_dir = runs_dir / rid
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        run_dir / "brief.json",
        {"run_id": rid, "repo": str(tmp_path), "task": "t", "wall_minutes": 1},
    )
    status = {
        "run_id": rid,
        "state": "running",
        "reason": None,
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": 60,
        "pid": None,
        "started_at": time.time() - 120,
        "launch_state": launch_state,
        "launch_owner_pid": 999999,
        "launch_owner_start_time": None,
    }
    if launch_state == "started":
        status["worker_started"] = True
        status["worker_started_at"] = time.time()
    _write_json(run_dir / "status.json", status)
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(NEXT)!r})\n"
        f"sys.path.insert(0, {str(VENDOR)!r})\n"
        "from agentkit import runner\n"
        f"runner.guardian_main({str(runs_dir)!r}, {rid!r})\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        env=base_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(0.7)
        current = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        assert current["state"] == "running", current
        assert "never launched" not in str(current.get("detail", "")), current
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_guardian_restart_after_pid_write_uses_actual_spawn_clock(tmp_path):
    """Variant: pid is already written, then guardian restarts.  An old
    pre-worktree started_at must not trip wall_limit when worker_started_at is
    recent and the live pid identity matches."""
    from agentkit import store as st

    runs_dir = tmp_path / "runs"
    rid = "r-guard-pid"
    run_dir = runs_dir / rid
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        run_dir / "brief.json",
        {"run_id": rid, "repo": str(tmp_path), "task": "t", "wall_minutes": 1},
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        pid_start = _proc_start(proc.pid)
        status = {
            "run_id": rid,
            "state": "running",
            "reason": None,
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
            "pid": proc.pid,
            "pid_start_time": pid_start,
            "started_at": time.time() - 120,
            "worker_started_at": time.time(),
            "launch_state": "started",
            "worker_started": True,
        }
        _write_json(run_dir / "status.json", status)
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(NEXT)!r})\n"
            f"sys.path.insert(0, {str(VENDOR)!r})\n"
            "from agentkit import runner\n"
            f"runner.guardian_main({str(runs_dir)!r}, {rid!r})\n"
        )
        g = subprocess.Popen(
            [sys.executable, "-c", code],
            env=base_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(0.7)
            current = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
            assert current["state"] == "running", current
            assert proc.poll() is None, "guardian killed live worker using stale start"
        finally:
            g.terminate()
            try:
                g.wait(timeout=5)
            except subprocess.TimeoutExpired:
                g.kill()
                g.wait(timeout=5)
    finally:
        _cleanup_pid(proc.pid)


def test_slow_worktree_with_delayed_pid_write_still_runs_task(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path,
        ["printf 'delayed\\n' >> hello.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="slow-pid-write.json",
    )
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    args = [
        "run",
        "start",
        "--repo",
        str(repo),
        "--task",
        "delayed pid",
        "--runs-dir",
        str(runs_dir),
    ]
    patch = (
        "orig_cw = runner.create_worktree\n"
        "def _cw(*a, **kw):\n"
        "    time.sleep(5.2)\n"
        "    return orig_cw(*a, **kw)\n"
        "runner.create_worktree = _cw\n"
        "orig_sw = runner._spawn_worker\n"
        "def _sw(*a, **kw):\n"
        "    p = orig_sw(*a, **kw)\n"
        "    time.sleep(0.15)\n"
        "    return p\n"
        "runner._spawn_worker = _sw\n"
    )
    proc = _run_cli_patched(args, patch_expr=patch, env=env, timeout=30)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    out = json.loads(proc.stdout.strip())
    final = wait_terminal(runs_dir, out["run_id"], env, timeout=25)
    assert final["state"] == "done", final
    worktree_hello = runs_dir / "worktrees" / out["run_id"] / "hello.txt"
    assert worktree_hello.read_text(encoding="utf-8").count("delayed") == 1


# ---------------------------------------------------------------------------
# 3. Process-group identity before kill
# ---------------------------------------------------------------------------


def _proc_start(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def _session_leader_with_child(tmp_path: Path, name: str):
    child_file = tmp_path / f"{name}.pid"
    code = (
        "import os, pathlib, time\n"
        f"p = pathlib.Path({str(child_file)!r})\n"
        "r, w = os.pipe()\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    os.close(r)\n"
        "    os.write(w, b'x')\n"
        "    os.close(w)\n"
        "    p.write_text(str(os.getpid()))\n"
        "    time.sleep(60)\n"
        "    os._exit(0)\n"
        "os.close(w)\n"
        "os.read(r, 1)\n"
        "os.close(r)\n"
        "os._exit(0)\n"
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", code],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    leader_start = _proc_start(leader.pid)
    leader.wait(timeout=5)
    child_pid = _wait_for(
        lambda: int(child_file.read_text()) if child_file.is_file() else None, timeout=5
    )
    assert _proc_start(child_pid) is not None
    return leader.pid, leader_start, child_pid


def _cleanup_pid(pid: int | None) -> None:
    if isinstance(pid, int) and pid > 1:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def test_unrelated_reused_pgid_is_not_killed(tmp_path):
    from agentkit import runner
    from agentkit import store as st

    leader_pid, leader_start, child_pid = _session_leader_with_child(
        tmp_path, "reused"
    )
    try:
        assert not st.pid_alive(leader_pid)
        assert st.pid_alive(child_pid)
        # Recorded worker identity is from a different process incarnation.
        stale_start = (leader_start or 0) + 50_000
        assert runner._kill_worker(leader_pid, stale_start) is False
        time.sleep(0.2)
        assert st.pid_alive(child_pid), "recycled pgid's unrelated member was killed"
    finally:
        _cleanup_pid(child_pid)


def test_pgid_cleanup_without_identity_fails_closed(tmp_path, monkeypatch):
    from agentkit import runner
    from agentkit import store as st

    leader_pid, leader_start, child_pid = _session_leader_with_child(
        tmp_path, "no-identity"
    )
    try:
        assert not st.pid_alive(leader_pid)
        # No recorded start time and no run-id marker: cannot verify identity.
        assert runner._kill_worker(leader_pid, None) is False
        time.sleep(0.2)
        assert st.pid_alive(child_pid), "unverified process group was killed"
        # /proc identity unavailable must also fail closed for a dead leader.
        monkeypatch.setattr(st, "process_start_time", lambda _pid: None)
        assert runner._kill_worker(leader_pid, 12345) is False
        time.sleep(0.2)
        assert st.pid_alive(child_pid), "group killed with unverifiable /proc identity"
    finally:
        _cleanup_pid(child_pid)


def test_normal_cancel_still_kills_live_own_worker_and_group(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, ["sleep 60"], name="cancel-live.json")
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "sleep", "--runs-dir", str(runs_dir)],
        env=env,
    )
    assert rc == 0, (raw, err)
    rid = out["run_id"]
    status_path = runs_dir / rid / "status.json"
    status = _wait_for(
        lambda: (
            s
            if (s := json.loads(status_path.read_text(encoding="utf-8"))).get("pid")
            else None
        ),
        timeout=15,
    )
    pid = status["pid"]
    rc2, out2, raw2, err2 = run_cli(
        ["run", "cancel", rid, "--runs-dir", str(runs_dir)], env=env
    )
    assert rc2 == 0, (raw2, err2)
    assert out2["state"] == "failed" and out2["reason"] == "cancelled"
    _wait_for(lambda: not __import__("agentkit.store", fromlist=["pid_alive"]).pid_alive(pid), timeout=5)


def test_same_key_rerun_of_crashed_run_does_not_kill_reused_group(tmp_path, repo):
    from agentkit import store as st

    runs_dir = tmp_path / "runs"
    leader_pid, leader_start, child_pid = _session_leader_with_child(
        tmp_path, "same-key-reused"
    )
    rid = "r-crashed-old"
    key = "issue75-same-key-crash"
    try:
        run_dir = runs_dir / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        base_sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        _write_json(
            run_dir / "brief.json",
            {
                "run_id": rid,
                "repo": str(repo.resolve()),
                "task": "crashed",
                "base": "HEAD",
                "base_sha": base_sha,
                "wall_minutes": 1,
                "key": key,
            },
        )
        _write_json(
            run_dir / "status.json",
            {
                "run_id": rid,
                "state": "failed",
                "reason": "crash",
                "step": 0,
                "elapsed_s": 1,
                "wall_limit_s": 60,
                "pid": leader_pid,
                # Different identity from the unrelated group's member.
                "pid_start_time": (leader_start or 0) + 50_000,
            },
        )
        _write_json(runs_dir / "keys.json", {key: rid})
        rc, out, raw, err = run_cli(
            [
                "run",
                "start",
                "--repo",
                str(repo),
                "--task",
                "same key",
                "--key",
                key,
                "--runs-dir",
                str(runs_dir),
            ],
            env=base_env(),
        )
        assert rc == 0, (out, raw, err)
        assert out["run_id"] == rid
        time.sleep(0.2)
        assert st.pid_alive(child_pid), "same-key rerun killed an unrelated recycled pgid"
    finally:
        _cleanup_pid(child_pid)


# ---------------------------------------------------------------------------
# 4. Malformed JSON handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [DEEP_JSON, BAD_VALUE_JSON, TRUNCATED_JSON, *WRONG_TYPE_JSONS],
    ids=["deep", "nonutf8", "truncated", "list", "str", "number"],
)
def test_task_brief_bad_input_is_single_json_error(tmp_path, repo, payload):
    runs_dir = tmp_path / "runs"
    brief = tmp_path / "brief.json"
    _write_bytes(brief, payload)
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task-brief",
            str(brief),
            "--runs-dir",
            str(runs_dir),
        ],
        env=base_env(),
    )
    _assert_json_error(rc, out, raw, err)


@pytest.mark.parametrize(
    "payload",
    [DEEP_JSON, BAD_VALUE_JSON, TRUNCATED_JSON],
    ids=["deep", "nonutf8", "truncated"],
)
def test_inbox_shadow_malformed_json_is_single_json_error(tmp_path, payload):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    patrol = tmp_path / "patrol.json"
    _write_bytes(patrol, payload)
    rc, out, raw, err = run_cli(
        ["inbox", "shadow", "--patrol-file", str(patrol), "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    _assert_json_error(rc, out, raw, err)


def test_inbox_shadow_still_accepts_jsonl_patrol(tmp_path):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    patrol = tmp_path / "patrol.jsonl"
    patrol.write_text('{"run_id":"r-one"}\n{"run_id":"r-two"}\n', encoding="utf-8")
    rc, out, raw, err = run_cli(
        ["inbox", "shadow", "--patrol-file", str(patrol), "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert rc == 1, (out, raw, err)
    assert out is not None and out.get("missing") == ["r-one", "r-two"], out
    _assert_single_json_line(raw, err)


@pytest.mark.parametrize(
    "payload",
    [DEEP_JSON, BAD_VALUE_JSON, TRUNCATED_JSON, *WRONG_TYPE_JSONS],
    ids=["deep", "nonutf8", "truncated", "list", "str", "number"],
)
def test_poisoned_status_does_not_break_run_list_or_status(tmp_path, payload):
    runs_dir = tmp_path / "runs"
    good_id = "r-good"
    bad_id = "r-poisoned"
    run_dir = runs_dir / good_id
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(run_dir / "status.json", {"run_id": good_id, "state": "done", "reason": None})
    _write_bytes(runs_dir / bad_id / "status.json", payload)

    rc_list, out_list, raw_list, err_list = run_cli(
        ["run", "list", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc_list == 0, (raw_list, err_list)
    listed = _assert_single_json_line(raw_list, err_list)
    assert any(item.get("run_id") == good_id for item in listed.get("runs", [])), listed

    for cmd in ("status", "result"):
        rc, out, raw, err = run_cli(
            ["run", cmd, bad_id, "--runs-dir", str(runs_dir)], env=base_env()
        )
        _assert_json_error(rc, out, raw, err)


@pytest.mark.parametrize(
    "payload",
    [DEEP_JSON, BAD_VALUE_JSON, TRUNCATED_JSON, *WRONG_TYPE_JSONS],
    ids=["deep", "nonutf8", "truncated", "list", "str", "number"],
)
def test_poisoned_brief_supervisor_state_and_queue_do_not_traceback(
    tmp_path, repo, payload
):
    runs_dir = tmp_path / "runs"
    rid = "r-poison-meta"
    run_dir = runs_dir / rid
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        run_dir / "brief.json",
        {"run_id": rid, "repo": str(repo), "task": "t", "wall_minutes": 1},
    )
    _write_json(
        run_dir / "status.json",
        {"run_id": rid, "state": "failed", "reason": "crash", "wall_limit_s": 60},
    )
    _write_bytes(run_dir / "supervisor-state.json", payload)
    _write_bytes(run_dir / "brief.json", payload)
    q = runs_dir / "queue"
    q.mkdir(parents=True, exist_ok=True)
    (q / "001.json").write_bytes(payload)

    rc, out, raw, err = run_cli(
        ["run", "list", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (raw, err)
    _assert_single_json_line(raw, err)

    # A failed result with a poisoned brief must fall back to a safe next
    # command rather than tracebacking.
    rc_res, out_res, raw_res, err_res = run_cli(
        ["run", "result", rid, "--runs-dir", str(runs_dir)], env=base_env()
    )
    _assert_json_error(rc_res, out_res, raw_res, err_res)

    rc2, out2, raw2, err2 = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)],
        env=base_env(),
        timeout=30,
    )
    # Supervisor skips poisoned metadata; it must still emit one JSON line.
    assert rc2 == 0, (out2, raw2, err2)
    _assert_single_json_line(raw2, err2)


@pytest.mark.parametrize(
    "payload",
    WRONG_TYPE_JSONS,
    ids=["list", "str", "number"],
)
def test_inbox_shadow_wrong_type_json_still_single_json_stdout(tmp_path, payload):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    patrol = tmp_path / "patrol.json"
    _write_bytes(patrol, payload)
    rc, out, raw, err = run_cli(
        ["inbox", "shadow", "--patrol-file", str(patrol), "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    _assert_single_json_line(raw, err)


@pytest.mark.parametrize(
    "payload",
    [DEEP_JSON, BAD_VALUE_JSON, TRUNCATED_JSON, *WRONG_TYPE_JSONS],
    ids=["deep", "nonutf8", "truncated", "list", "str", "number"],
)
def test_dashboard_and_inbox_list_survive_poisoned_run_files(tmp_path, repo, payload):
    runs_dir = tmp_path / "runs"
    good = "r-dash-good"
    _write_json(
        runs_dir / good / "status.json",
        {"run_id": good, "state": "done", "reason": None, "elapsed_s": 1},
    )
    _write_bytes(runs_dir / "r-dash-bad" / "status.json", payload)
    _write_bytes(runs_dir / "inbox" / "r-poison-card.json", payload)

    out_file = tmp_path / "dash.html"
    rc, out, raw, err = run_cli(
        [
            "dashboard",
            "--runs-dir",
            str(runs_dir),
            "--out",
            str(out_file),
        ],
        env=base_env(),
    )
    assert rc == 0, (raw, err)
    _assert_single_json_line(raw, err)
    assert out_file.is_file()

    rc2, out2, raw2, err2 = run_cli(
        ["inbox", "list", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc2 == 0, (raw2, err2)
    _assert_single_json_line(raw2, err2)


def test_run_list_survives_one_weird_valid_object_status(tmp_path):
    runs_dir = tmp_path / "runs"
    good = "r-good-fields"
    _write_json(
        runs_dir / good / "status.json",
        {"run_id": good, "state": "done", "reason": None, "elapsed_s": 1},
    )
    _write_json(
        runs_dir / "r-weird-fields" / "status.json",
        {
            "run_id": "r-weird-fields",
            "state": "running",
            "elapsed_s": [],
            "wall_limit_s": "not-a-number",
            "started_at": [],
            "pid": {"not": "a-pid"},
        },
    )
    rc, out, raw, err = run_cli(
        ["run", "list", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (raw, err)
    _assert_single_json_line(raw, err)
    assert any(item.get("run_id") == good for item in out.get("runs", [])), out


@pytest.mark.parametrize(
    "payload",
    [DEEP_JSON, BAD_VALUE_JSON, TRUNCATED_JSON, *WRONG_TYPE_JSONS],
    ids=["deep", "nonutf8", "truncated", "list", "str", "number"],
)
def test_poisoned_keys_mapping_is_single_json_error(tmp_path, repo, payload):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    _write_bytes(runs_dir / "keys.json", payload)
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "x",
            "--key",
            "issue75-poisoned-keys",
            "--runs-dir",
            str(runs_dir),
        ],
        env=base_env(),
    )
    _assert_json_error(rc, out, raw, err)
