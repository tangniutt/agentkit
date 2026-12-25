"""Deterministic one-shot duty supervisor for terminal runs.

A terminal transition writes one structured ``kind == "terminal"`` event to
the run's ``events.jsonl`` and then makes a best-effort invocation of::

    agentkit supervise --once --runs-dir D [--inbox DIR]

``supervise`` is never a daemon.  It takes an exclusive flock, drains unacked
terminal events, performs exactly one deterministic duty action per event,
records per-run duty state in ``supervisor-state.json``, and exits.

Rules:
  * failed with reason in {env_error, model_error}: restart the same brief
    once as a new run with key ``<key>-retry1``;
  * done: launch the lexicographically first ``<runs_dir>/queue/*.json``
    brief, consuming it once; when the run's queue item carries manager
    ``sealed_checks``, run that check first and emit a ``sealed_pass`` /
    ``sealed_fail`` verdict card (chaining the next brief only on pass);
  * anything else: write an escalation card to ``<inbox>/<run_id>.json``.

Terminal events and cards are built from codes and paths only.  Worker free
text (``status.detail``, task text, trajectory content) is never copied.
Captured sealed-check output goes only to ``<run_dir>/sealed-check.log``
(tail <=2000 chars).
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import store as st
from .store import RunStore, atomic_write_json, file_lock, read_json, run_lock

INFRA_REASONS = frozenset({"env_error", "model_error"})
TERMINAL_KIND = "terminal"
SUPERVISOR_STATE_FILE = "supervisor-state.json"
SUPERVISOR_LOCK_FILE = ".supervise.lock"
QUEUE_DIRNAME = "queue"
INBOX_DIRNAME = "inbox"

ACTION_RESTART = "restart"
ACTION_LAUNCH_NEXT = "launch_next"
ACTION_ESCALATE = "escalate"
ACTION_SEALED_CHECK = "sealed_check"

SEALED_PASS_KIND = "sealed_pass"
SEALED_FAIL_KIND = "sealed_fail"
SEALED_CHECK_FAILED_REASON = "sealed_check_failed"
SEALED_CHECK_TIMEOUT_REASON = "sealed_check_timeout"
SEALED_LOG_NAME = "sealed-check.log"
SEALED_LOG_TAIL_CHARS = 2000

# Called immediately after ``run start``, a fresh runs dir may contain only a
# still-running worker.  Give the first terminal transition a bounded window to
# land so the event can be acked before the one-shot supervisor returns.  Runs
# dirs that already contain a terminal event are never waited on.
FIRST_TERMINAL_WAIT_S = 10.0


def _now() -> float:
    return time.time()


def default_state() -> dict:
    """Contractual per-run duty state with deterministic defaults."""
    return {
        "acked_id": None,
        "actions": [],
        "retry_count": 0,
        "restart_used": False,
        "next_started": False,
    }


def state_path(run_dir: Path) -> Path:
    return Path(run_dir) / SUPERVISOR_STATE_FILE


def read_state(run_dir: Path) -> dict:
    data = read_json(state_path(run_dir))
    state = default_state()
    if isinstance(data, dict):
        acked = data.get("acked_id")
        state["acked_id"] = acked if isinstance(acked, str) and acked else None
        actions = data.get("actions")
        if isinstance(actions, list):
            state["actions"] = [
                str(a) for a in actions if isinstance(a, (str, int, float))
            ]
        try:
            state["retry_count"] = max(0, int(data.get("retry_count") or 0))
        except (TypeError, ValueError):
            state["retry_count"] = 0
        state["restart_used"] = bool(data.get("restart_used"))
        state["next_started"] = bool(data.get("next_started"))
    return state


def write_state(run_dir: Path, state: dict) -> None:
    # Keep exactly the five contracted duty-state fields.
    out = {
        "acked_id": state.get("acked_id"),
        "actions": list(state.get("actions") or []),
        "retry_count": int(state.get("retry_count") or 0),
        "restart_used": bool(state.get("restart_used")),
        "next_started": bool(state.get("next_started")),
    }
    atomic_write_json(state_path(run_dir), out)


def _next_command(run_id: str) -> str:
    return f"agentkit run result {run_id}"


def _read_events(events_path: Path) -> list[dict]:
    events: list[dict] = []
    try:
        with open(events_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    events.append(item)
    except OSError:
        return []
    return events


def _append_event_line(events_path: Path, event: dict) -> None:
    events_path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(event, separators=(",", ":"), ensure_ascii=False) + "\n"
    with open(events_path, "a", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass


def _build_terminal_event(
    store: RunStore, run_id: str, status: dict, seq: int
) -> dict:
    run_dir = store.run_dir(run_id)
    status_path = str((run_dir / "status.json").resolve())
    patch_value = status.get("patch")
    if isinstance(patch_value, str) and patch_value.strip():
        patch_path = str(Path(patch_value).expanduser().resolve())
    else:
        patch_path = str((run_dir / "patch.diff").resolve())

    state = status.get("state")
    reason = status.get("reason")
    diffstat = status.get("diffstat")
    if not isinstance(diffstat, str):
        diffstat = "" if diffstat is None else str(diffstat)

    # Strictly no free-text fields: no detail/task/trajectory/submission.
    return {
        "v": 1,
        "id": f"{run_id}:{seq}",
        "seq": seq,
        "ts": round(_now(), 3),
        "run_id": run_id,
        "kind": TERMINAL_KIND,
        "state": state,
        "reason": reason,
        "next": _next_command(run_id),
        "paths": {"status": status_path, "patch": patch_path},
        "diffstat": diffstat,
    }


def append_terminal_event(
    store: RunStore,
    run_id: str,
    status: dict | None = None,
    *,
    locked: bool = False,
) -> dict | None:
    """Append one terminal event if the run is terminal and not yet journaled.

    Returns the event when written, or ``None`` when already present/non-terminal.
    ``locked=True`` is used by callers already holding the per-run flock.
    """
    run_dir = store.run_dir(run_id)

    def _do() -> dict | None:
        cur = status
        if cur is None:
            cur = read_json(run_dir / "status.json")
        if not isinstance(cur, dict) or cur.get("state") not in ("done", "failed"):
            return None
        events_path = run_dir / "events.jsonl"
        events = _read_events(events_path)
        if any(e.get("kind") == TERMINAL_KIND for e in events):
            return None
        seq = len(events) + 1
        event = _build_terminal_event(store, run_id, cur, seq)
        _append_event_line(events_path, event)
        return event

    if locked:
        return _do()
    with run_lock(run_dir):
        return _do()


def invoke_supervisor(store: RunStore) -> None:
    """Best-effort hook: never fail the worker/guardian/recovery that called it.

    Failure is swallowed; the durable terminal event remains for a later
    explicit ``agentkit supervise --once`` invocation.
    """
    try:
        cmd = [
            sys.executable,
            "-m",
            "agentkit",
            "supervise",
            "--once",
            "--runs-dir",
            str(store.runs_dir),
        ]
        subprocess.run(
            cmd,
            cwd=str(st.next_dir_of_package()),
            env=st.worker_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except Exception:
        return


# ---------------------------------------------------------------------------
# supervisor implementation
# ---------------------------------------------------------------------------


def _iter_run_dirs(store: RunStore) -> list[Path]:
    if not store.runs_dir.is_dir():
        return []
    ignored = {"worktrees", QUEUE_DIRNAME, INBOX_DIRNAME}
    out: list[Path] = []
    for entry in sorted(store.runs_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.is_symlink():
            continue
        if entry.name in ignored or entry.name.startswith("."):
            continue
        if not (entry / "status.json").is_file():
            continue
        out.append(entry)
    return out


def _terminal_events(events_path: Path) -> list[dict]:
    return [
        e
        for e in _read_events(events_path)
        if e.get("kind") == TERMINAL_KIND
        and isinstance(e.get("id"), str)
        and e.get("id")
    ]


def _reconcile_event_id(run_id: str, status: dict) -> str:
    """Deterministic terminal event id derived from status.json (status is truth).

    The S1 journal uses ``<run_id>:<seq>``.  A synthesized event must survive a
    re-wipe of ``events.jsonl`` without re-arming an already acked run, so its
    id is a pure function of the terminal status fields (codes/numbers only).
    """
    parts = [
        run_id,
        "reconcile",
        str(status.get("state") or ""),
        str(status.get("reason") or ""),
    ]
    for key in ("finished_at", "elapsed_s", "step"):
        value = status.get(key)
        if isinstance(value, (int, float)):
            parts.append(f"{key}={value}")
    return ":".join(parts)


def _synthesize_terminal_event(
    store: RunStore, run_id: str, status: dict, prior_acked_id: str | None = None
) -> dict:
    """Build a terminal event from status.json without touching the journal.

    When the run was already acked before its journal went missing, reuse that
    ``acked_id`` so reconciliation stays a no-op (never double-restart/card).
    """
    run_dir = store.run_dir(run_id)
    event_id = prior_acked_id or _reconcile_event_id(run_id, status)
    seq = len(_read_events(run_dir / "events.jsonl")) + 1
    event = _build_terminal_event(store, run_id, status, seq)
    # Keep the synthesized event within the exact S1 terminal event shape.
    event["id"] = event_id
    event["seq"] = seq
    return event


def _has_terminal_event(events: list[dict], run_id: str, status: dict) -> bool:
    """True when the journal already carries a usable terminal event.

    A corrupt or truncated journal reads as an empty/incomplete list and misses
    here, which is exactly the missed-terminal-event case reconciliation heals.
    """
    for e in events:
        if e.get("kind") != TERMINAL_KIND or not isinstance(e.get("id"), str) or not e.get("id"):
            continue
        eid = str(e.get("id"))
        if eid == _reconcile_event_id(run_id, status):
            return True
        # S1 events are <run_id>:<seq>.  Accept a matching run/state event when
        # the journal is intact; a foreign or malformed line is ignored.
        if e.get("run_id") not in (None, run_id):
            continue
        if e.get("state") not in (None, status.get("state")):
            continue
        return True
    return False


def _looks_like_retry(brief: dict) -> bool:
    key = brief.get("key")
    return isinstance(key, str) and key.endswith("-retry1")


def _paths_for(run_dir: Path, event: dict, status: dict) -> dict:
    paths = event.get("paths")
    if isinstance(paths, dict):
        status_p = paths.get("status")
        patch_p = paths.get("patch")
        if isinstance(status_p, str) and status_p:
            if isinstance(patch_p, str) and patch_p:
                return {"status": status_p, "patch": patch_p}
            return {
                "status": status_p,
                "patch": str((run_dir / "patch.diff").resolve()),
            }
    status_patch = status.get("patch")
    if not isinstance(status_patch, str) or not status_patch.strip():
        status_patch = str((run_dir / "patch.diff").resolve())
    else:
        status_patch = str(Path(status_patch).expanduser().resolve())
    return {
        "status": str((run_dir / "status.json").resolve()),
        "patch": status_patch,
    }


def _write_card(
    inbox_dir: Path,
    run_id: str,
    event: dict,
    reason: str | None,
    actions: list[str],
    retry_count: int,
    diffstat: str,
    paths: dict,
    recommended_next: str,
    *,
    kind: str | None = None,
) -> Path:
    inbox_dir.mkdir(parents=True, exist_ok=True)
    card_path = inbox_dir / f"{run_id}.json"
    # Template-built from codes and paths only; no worker free text.
    card = {
        "run_id": run_id,
        "event_id": event.get("id"),
        "kind": kind or event.get("kind", TERMINAL_KIND),
        "reason": reason,
        "duty_actions": list(actions),
        "retry_count": int(retry_count),
        "diffstat": diffstat,
        "paths": dict(paths),
        "recommended_next": recommended_next,
    }
    atomic_write_json(card_path, card)
    return card_path


def _queue_files(store: RunStore) -> list[Path]:
    qdir = store.runs_dir / QUEUE_DIRNAME
    if not qdir.is_dir():
        return []
    files = [
        p
        for p in qdir.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix == ".json"
    ]
    files.sort(key=lambda p: p.name)
    return files


def _queue_head(store: RunStore) -> Path | None:
    files = _queue_files(store)
    return files[0] if files else None


def _queue_item(store: RunStore, run_id: str) -> Path | None:
    """Find the queue item a run came from.

    Slice-1 queue items are plain briefs keyed by a run key.  Slice-3 sealed
    items additionally (or only) carry a ``run_id`` association.  Match that
    first, then fall back to the run's queue key, so an existing S1 chain item
    cannot be mistaken for a different run's check.
    """
    qfiles = _queue_files(store)
    if not qfiles:
        return None
    brief = read_json(store.run_dir(run_id) / "brief.json")
    run_key = brief.get("key") if isinstance(brief, dict) else None
    for qfile in qfiles:
        data = read_json(qfile)
        if not isinstance(data, dict):
            continue
        if data.get("run_id") == run_id:
            return qfile
    if isinstance(run_key, str) and run_key:
        for qfile in qfiles:
            data = read_json(qfile)
            if isinstance(data, dict) and data.get("key") == run_key:
                return qfile
    return None


def _load_queue_brief(
    path: Path, *, require_brief: bool = True, expected_run_id: str | None = None
) -> dict:
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"invalid queue brief: {path.name}")
    repo = data.get("repo")
    task = data.get("task")
    key = data.get("key")
    if require_brief:
        if not isinstance(repo, str) or not repo.strip():
            raise ValueError(f"queue brief missing repo: {path.name}")
        if not isinstance(task, str) or not task.strip():
            raise ValueError(f"queue brief missing task: {path.name}")
    elif repo is not None and not isinstance(repo, str):
        raise ValueError(f"queue brief has invalid repo: {path.name}")
    elif task is not None and not isinstance(task, str):
        raise ValueError(f"queue brief has invalid task: {path.name}")
    if key is not None and not isinstance(key, str):
        raise ValueError(f"queue brief has invalid key: {path.name}")
    base = data.get("base")
    if base is not None and not isinstance(base, str):
        raise ValueError(f"queue brief has invalid base: {path.name}")
    wall = data.get("wall_minutes")
    if wall is not None:
        try:
            wall = float(wall)
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"queue brief has invalid wall_minutes: {path.name}"
            ) from e
        if wall <= 0:
            raise ValueError(
                f"queue brief wall_minutes must be > 0: {path.name}"
            )
    q_run_id = data.get("run_id")
    if q_run_id is not None and not isinstance(q_run_id, str):
        raise ValueError(f"queue brief has invalid run_id: {path.name}")
    if (
        expected_run_id is not None
        and q_run_id is not None
        and q_run_id != expected_run_id
    ):
        raise ValueError(f"queue brief belongs to another run: {path.name}")
    sealed = data.get("sealed_checks")
    if sealed is not None and not isinstance(sealed, dict):
        raise ValueError(f"queue brief has invalid sealed_checks: {path.name}")
    return {
        "key": key,
        "repo": repo,
        "task": task,
        "base": base,
        "wall_minutes": wall,
        "run_id": q_run_id,
        "sealed_checks": sealed,
        "file": path,
    }


def _tail_text(data: bytes | str | None, limit: int = SEALED_LOG_TAIL_CHARS) -> str:
    """Return at most the last ``limit`` characters of captured output."""
    if data is None:
        return ""
    if isinstance(data, bytes):
        text = data.decode("utf-8", errors="replace")
    else:
        text = str(data)
    if len(text) <= limit:
        return text
    return text[-limit:]


def _resolve_sealed_cwd(store: RunStore, run_dir: Path, raw_cwd: object) -> Path:
    if raw_cwd == "worktree":
        brief = read_json(run_dir / "brief.json")
        wt = brief.get("worktree") if isinstance(brief, dict) else None
        if isinstance(wt, str) and wt:
            return Path(wt).expanduser().resolve()
        # A synthetic run may not have a brief/worktree, but still follows the
        # contract: worktree relative to this run's worktrees dir.
        return (store.worktrees_dir / run_dir.name).resolve()
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        return Path(raw_cwd).expanduser().resolve()
    raise ValueError("sealed_checks cwd must be 'worktree' or an absolute path")


def _run_sealed_check(
    store: RunStore, run_dir: Path, spec: dict
) -> tuple[bool, str, int | None]:
    """Run one manager-sealed check and return (passed, code, returncode).

    Codes only ever enter cards.  Captured stdout/stderr is written only to
    ``<run_dir>/sealed-check.log``, truncated to its tail of <=2000 chars.
    """
    cmd = spec.get("cmd")
    if (
        not isinstance(cmd, list)
        or not cmd
        or not all(isinstance(x, str) and x for x in cmd)
    ):
        try:
            (run_dir / SEALED_LOG_NAME).write_text("", encoding="utf-8")
        except OSError:
            pass
        return False, SEALED_CHECK_FAILED_REASON, None
    try:
        cwd = _resolve_sealed_cwd(store, run_dir, spec.get("cwd"))
    except (OSError, ValueError):
        return False, SEALED_CHECK_FAILED_REASON, None
    timeout_raw = spec.get("timeout_s")
    if isinstance(timeout_raw, bool):
        return False, SEALED_CHECK_FAILED_REASON, None
    if isinstance(timeout_raw, int):
        timeout = float(timeout_raw)
    elif isinstance(timeout_raw, float) and timeout_raw.is_integer():
        timeout = timeout_raw
    else:
        return False, SEALED_CHECK_FAILED_REASON, None
    if timeout <= 0:
        return False, SEALED_CHECK_FAILED_REASON, None

    log_path = run_dir / SEALED_LOG_NAME
    timed_out = False
    returncode: int | None = None
    output: bytes = b""
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
        returncode = int(proc.returncode)
        output = proc.stdout or b""
    except subprocess.TimeoutExpired as e:
        timed_out = True
        output = (e.stdout or b"") if isinstance(e.stdout, bytes) else str(e.stdout or "").encode("utf-8", errors="replace")
        if e.stderr:
            err = e.stderr if isinstance(e.stderr, bytes) else str(e.stderr).encode("utf-8", errors="replace")
            output += err
    except (OSError, ValueError):
        return False, SEALED_CHECK_FAILED_REASON, None

    try:
        log_path.write_text(_tail_text(output), encoding="utf-8")
    except OSError:
        pass
    if timed_out:
        return False, SEALED_CHECK_TIMEOUT_REASON, None
    return returncode == 0, (SEALED_CHECK_FAILED_REASON if returncode else ""), returncode


def _start_restart(store: RunStore, brief: dict, state: dict) -> str:
    """Launch the single allowed retry run and initialize inherited duty state."""
    from . import runner  # local import avoids a module cycle

    key = brief.get("key")
    retry_key = f"{key}-retry1" if isinstance(key, str) and key else None
    wall_minutes = brief.get("wall_minutes")
    if not isinstance(wall_minutes, (int, float)) or wall_minutes <= 0:
        wall_minutes = runner.DEFAULT_WALL_MINUTES
    model = brief.get("model")
    if not isinstance(model, str) or not model:
        model = None
    target_files = brief.get("target_files")
    if not isinstance(target_files, list):
        target_files = None
    environment = brief.get("environment")
    if not isinstance(environment, dict):
        environment = None
    base = brief.get("base")
    if not isinstance(base, str) or not base:
        base = None
    stub_transcript = brief.get("stub_transcript")
    if not isinstance(stub_transcript, str) or not stub_transcript:
        stub_transcript = None

    out, rc = runner.start_run(
        store,
        repo=str(brief.get("repo") or ""),
        task=str(brief.get("task") or ""),
        key=retry_key,
        base=base,
        wall_minutes=float(wall_minutes),
        model=model,
        target_files=target_files,
        environment=environment,
        stub_transcript=stub_transcript,
    )
    new_run_id = out.get("run_id") if isinstance(out, dict) else None
    if rc != 0 or not new_run_id:
        raise RuntimeError("restart launch failed")

    retry_count = int(state.get("retry_count") or 0) + 1
    retry_state = {
        "acked_id": None,
        "actions": [],
        "retry_count": retry_count,
        "restart_used": True,
        "next_started": False,
    }
    # The supervisor flock is held while this is written, so a fast retry
    # worker's hook cannot observe the retry run before inheritance is set.
    write_state(store.run_dir(str(new_run_id)), retry_state)
    return str(new_run_id)


def _consume_queue_file(qfile: Path) -> None:
    try:
        qfile.unlink()
    except FileNotFoundError:
        pass


def _launch_queue_head(store: RunStore) -> tuple[str, Path] | None:
    """Launch the head queue brief; return ``(new_run_id, consumed_path)``.

    The caller records ``next_started`` and then unlinks the queue file, so a
    consumed item can never be relaunched by a duplicate supervisor pass.
    """
    from . import runner  # local import avoids a module cycle

    qfile = _queue_head(store)
    if qfile is None:
        return None
    brief = _load_queue_brief(qfile)
    wall_minutes = brief["wall_minutes"]
    if wall_minutes is None:
        wall_minutes = runner.DEFAULT_WALL_MINUTES
    out, rc = runner.start_run(
        store,
        repo=brief["repo"],
        task=brief["task"],
        key=brief["key"],
        base=brief["base"],
        wall_minutes=float(wall_minutes),
    )
    new_run_id = out.get("run_id") if isinstance(out, dict) else None
    if rc != 0 or not new_run_id:
        raise RuntimeError("queue launch failed")
    return str(new_run_id), qfile


def _is_running(run_dir: Path) -> bool:
    status = read_json(run_dir / "status.json")
    return isinstance(status, dict) and status.get("state") == "running"


def _await_first_terminal(store: RunStore, timeout_s: float = FIRST_TERMINAL_WAIT_S) -> None:
    """Wait (bounded) for a fresh runs dir's first terminal event to land.

    A caller may invoke ``supervise --once`` right after ``run start``, while
    the worker is still running.  When the runs dir has no terminal events at
    all yet, wait for the first terminal transition so the event can be acked
    and recorded.  Once any terminal event exists (including later follow-up
    runs started by the supervisor), stays non-blocking.
    """
    run_dirs = _iter_run_dirs(store)
    if not run_dirs:
        return
    if any(_terminal_events(rd / "events.jsonl") for rd in run_dirs):
        return
    if not any(_is_running(rd) for rd in run_dirs):
        # A terminal status write and its journal append are adjacent under
        # the run lock; give that tiny transition window a moment to settle.
        deadline = time.monotonic() + min(0.25, max(0.0, timeout_s))
        while time.monotonic() < deadline:
            if any(_terminal_events(rd / "events.jsonl") for rd in run_dirs):
                return
            time.sleep(0.02)
        return
    deadline = time.monotonic() + max(0.0, timeout_s)
    while time.monotonic() < deadline:
        if any(_terminal_events(rd / "events.jsonl") for rd in run_dirs):
            return
        if not any(_is_running(rd) for rd in run_dirs):
            # The status just turned terminal; wait briefly for the journal
            # append (or the guardian's heal) to land before scanning.
            grace = time.monotonic() + 0.25
            while time.monotonic() < grace:
                if any(_terminal_events(rd / "events.jsonl") for rd in run_dirs):
                    return
                time.sleep(0.02)
            return
        time.sleep(0.05)


def _drain_run(store: RunStore, run_dir: Path, inbox_dir: Path) -> dict | None:
    run_id = run_dir.name

    # status.json is truth; the journal event is the wake/audit record.
    status = read_json(run_dir / "status.json")
    run_state = status.get("state") if isinstance(status, dict) else None
    terminals = _terminal_events(run_dir / "events.jsonl")
    if run_state in ("done", "failed") and not _has_terminal_event(
        terminals, run_id, status
    ):
        # Reconcile a missed terminal event: events.jsonl missing, corrupt, or
        # truncated.  Synthesize one from status.json and drain it by the same
        # S1 rules.  The caller holds the supervisor flock; append under the
        # per-run lock so a concurrent worker journal append stays serialized.
        with run_lock(run_dir):
            terminals = _terminal_events(run_dir / "events.jsonl")
            if not _has_terminal_event(terminals, run_id, status):
                prior_acked = read_state(run_dir).get("acked_id")
                event = _synthesize_terminal_event(
                    store, run_id, status, prior_acked_id=prior_acked
                )
                _append_event_line(run_dir / "events.jsonl", event)
                terminals = [event]
    if not terminals:
        return None
    event = terminals[-1]
    event_id = str(event.get("id"))

    state = read_state(run_dir)
    if state.get("acked_id") or state.get("next_started"):
        return None

    if not isinstance(status, dict):
        return None
    if run_state not in ("done", "failed"):
        return None
    reason = status.get("reason") if "reason" in status else event.get("reason")
    if run_state == "done":
        reason = None

    brief = read_json(run_dir / "brief.json") or {}
    if not isinstance(brief, dict):
        brief = {}

    retry_count = int(state.get("retry_count") or 0)
    restart_used = bool(state.get("restart_used"))
    is_retry = restart_used or _looks_like_retry(brief)

    diffstat = status.get("diffstat")
    if not isinstance(diffstat, str):
        diffstat = event.get("diffstat") if isinstance(event.get("diffstat"), str) else ""
    paths = _paths_for(run_dir, event, status)
    recommended_next = _next_command(run_id)

    actions: list[str] = []
    card_path: str | None = None
    next_run_id: str | None = None

    if run_state == "done":
        qfile = _queue_item(store, run_id)
        sealed_spec: dict | None = None
        if qfile is not None:
            # A queue item may be a pure sealed association (run_id +
            # sealed_checks, no repo/task) as well as a normal S1 chain brief.
            # Parse leniently here and validate the full brief only if it is
            # actually launched.
            raw_data = read_json(qfile)
            if isinstance(raw_data, dict) and isinstance(
                raw_data.get("sealed_checks"), dict
            ):
                # A sealed queue item is matched by its run_id.  Its brief
                # fields, if any, are never launched as the next brief (the
                # item itself is consumed when the check is processed).
                if raw_data.get("run_id") == run_id:
                    sealed_spec = raw_data["sealed_checks"]
                elif raw_data.get("run_id") is None:
                    # Tolerate the S1 shape when a queue head was written for
                    # the same key.  The sealed check remains associated with
                    # this queue item/run.
                    brief_key = brief.get("key") if isinstance(brief, dict) else None
                    if raw_data.get("key") == brief_key:
                        sealed_spec = raw_data["sealed_checks"]
                else:
                    qfile = None
            elif _load_queue_brief(qfile).get("key") != (
                brief.get("key") if isinstance(brief, dict) else None
            ):
                # A plain queue item is only this run's if the S1 key
                # matches; otherwise it is an unrelated pre-queued next brief
                # (the S1 chain head) and stays pending for the chain step.
                qfile = None
            elif isinstance(raw_data, dict) and raw_data.get("run_id") not in (
                None,
                run_id,
            ):
                qfile = None

        if sealed_spec is not None:
            actions.append(ACTION_SEALED_CHECK)
            passed, check_reason, check_rc = _run_sealed_check(
                store, run_dir, sealed_spec
            )
            card_reason = check_reason or SEALED_CHECK_FAILED_REASON
            next_launched = False
            if passed:
                # Consume the sealed-check association item first: when a
                # single queue entry carries both sealed_checks and the next
                # brief, that entry IS the head and must not be launched as
                # the next brief.  A pre-queued next brief is whatever remains
                # at the head and follows normal S1 chain behavior.
                _consume_queue_file(qfile)
                if not restart_used and _queue_head(store) is not None:
                    launch_file = _queue_head(store)
                    try:
                        _load_queue_brief(launch_file)
                        launch_ok = True
                    except ValueError:
                        launch_ok = False
                    if launch_ok:
                        launched = _launch_queue_head(store)
                        if launched is not None:
                            next_run_id, launched_path = launched
                            actions.append(ACTION_LAUNCH_NEXT)
                            next_launched = True
                            _consume_queue_file(launched_path)
                card_path = str(
                    _write_card(
                        inbox_dir,
                        run_id,
                        event,
                        None,
                        actions,
                        retry_count,
                        diffstat,
                        paths,
                        recommended_next,
                        kind=SEALED_PASS_KIND,
                    )
                )
            else:
                _consume_queue_file(qfile)
                card_path = str(
                    _write_card(
                        inbox_dir,
                        run_id,
                        event,
                        card_reason,
                        actions,
                        retry_count,
                        diffstat,
                        paths,
                        recommended_next,
                        kind=SEALED_FAIL_KIND,
                    )
                )
            new_state = {
                "acked_id": event_id,
                "actions": actions,
                "retry_count": retry_count,
                "restart_used": restart_used,
                "next_started": bool(next_launched),
            }
            write_state(run_dir, new_state)
            result = {
                "run_id": run_id,
                "event_id": event_id,
                "action": ACTION_LAUNCH_NEXT if next_launched else ACTION_SEALED_CHECK,
                "actions": actions,
                "next_run_id": next_run_id,
                "card": card_path,
                "verdict": "pass" if passed else "fail",
                "reason": None if passed else card_reason,
                "exit_code": check_rc,
            }
            return result

        if not restart_used and _queue_head(store) is not None:
            launched = _launch_queue_head(store)
            if launched is not None:
                next_run_id, qfile = launched
                actions.append(ACTION_LAUNCH_NEXT)
        new_state = {
            "acked_id": event_id,
            "actions": actions,
            "retry_count": retry_count,
            "restart_used": restart_used,
            "next_started": bool(next_run_id),
        }
        write_state(run_dir, new_state)
        if qfile is not None:
            try:
                qfile.unlink()
            except FileNotFoundError:
                pass
        return {
            "run_id": run_id,
            "event_id": event_id,
            "action": ACTION_LAUNCH_NEXT if next_run_id else "ack",
            "actions": actions,
            "next_run_id": next_run_id,
        }

    if reason in INFRA_REASONS and not is_retry:
        try:
            next_run_id = _start_restart(store, brief, state)
        except Exception as e:  # noqa: BLE001
            # If the restart cannot be launched, surface a deterministic card
            # instead of spinning forever on the same event.
            actions.append(ACTION_ESCALATE)
            card_path = str(
                _write_card(
                    inbox_dir,
                    run_id,
                    event,
                    reason,
                    actions,
                    retry_count,
                    diffstat,
                    paths,
                    recommended_next,
                )
            )
            write_state(
                run_dir,
                {
                    "acked_id": event_id,
                    "actions": actions,
                    "retry_count": retry_count,
                    "restart_used": restart_used,
                    "next_started": False,
                },
            )
            return {
                "run_id": run_id,
                "event_id": event_id,
                "action": ACTION_ESCALATE,
                "actions": actions,
                "card": card_path,
                "error": type(e).__name__,
            }

        actions.append(ACTION_RESTART)
        write_state(
            run_dir,
            {
                "acked_id": event_id,
                "actions": actions,
                "retry_count": retry_count + 1,
                "restart_used": True,
                "next_started": False,
            },
        )
        return {
            "run_id": run_id,
            "event_id": event_id,
            "action": ACTION_RESTART,
            "actions": actions,
            "next_run_id": next_run_id,
        }

    # Non-infra failure, or an infra failure after the one allowed retry.
    actions.append(ACTION_ESCALATE)
    card_retry_count = retry_count
    if is_retry and card_retry_count == 0:
        card_retry_count = 1
    card_path = str(
        _write_card(
            inbox_dir,
            run_id,
            event,
            reason,
            actions,
            card_retry_count,
            diffstat,
            paths,
            recommended_next,
        )
    )
    write_state(
        run_dir,
        {
            "acked_id": event_id,
            "actions": actions,
            "retry_count": card_retry_count,
            "restart_used": bool(is_retry),
            "next_started": False,
        },
    )
    return {
        "run_id": run_id,
        "event_id": event_id,
        "action": ACTION_ESCALATE,
        "actions": actions,
        "card": card_path,
    }


def _drain_run_flagged(store: RunStore, run_dir: Path, inbox_dir: Path) -> dict | None:
    """_drain_run + a ``reconciled`` flag when a synthesized event was drained."""
    status = read_json(run_dir / "status.json")
    run_state = status.get("state") if isinstance(status, dict) else None
    terminals = _terminal_events(run_dir / "events.jsonl")
    needs_reconcile = (
        run_state in ("done", "failed")
        and not _has_terminal_event(terminals, run_dir.name, status)
    )
    res = _drain_run(store, run_dir, inbox_dir)
    if res is not None:
        res["reconciled"] = bool(needs_reconcile)
    return res


def supervise_once(
    store: RunStore, inbox: str | Path | None = None
) -> tuple[dict, int]:
    """Drain unacked terminal events under an exclusive flock.

    Returns ``(summary, exit_code)``.  Exit codes follow the manager contract:
    0 ok, 1 one or more duty actions failed, 3 environment problem (raised as
    ``EnvError`` for the CLI to format); 2 is handled by argparse usage errors.
    """
    store.ensure()
    if inbox:
        inbox_dir = Path(inbox).expanduser().resolve()
    else:
        inbox_dir = (store.runs_dir / INBOX_DIRNAME).resolve()

    drained = 0
    actions: list[str] = []
    cards: list[str] = []
    restarts: list[str] = []
    launches: list[str] = []
    reconciled: list[str] = []
    errors: list[str] = []
    results: list[dict] = []

    with file_lock(store.runs_dir / SUPERVISOR_LOCK_FILE):
        # A supervise call made right after ``run start`` can race the worker's
        # first terminal transition; wait briefly for it on a fresh runs dir.
        _await_first_terminal(store)
        # Snapshot: newly launched retry/queue runs are handled by their own
        # terminal hook or a subsequent supervise, not recursively in here.
        run_dirs = _iter_run_dirs(store)
        for run_dir in run_dirs:
            try:
                res = _drain_run_flagged(store, run_dir, inbox_dir)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{run_dir.name}: {type(e).__name__}")
                continue
            if not res:
                continue
            drained += 1
            if res.get("reconciled"):
                reconciled.append(run_dir.name)
            results.append(res)
            for action in res.get("actions") or []:
                if action not in actions:
                    actions.append(action)
            if res.get("next_run_id") and res.get("action") == ACTION_RESTART:
                restarts.append(str(res["next_run_id"]))
            if res.get("next_run_id") and res.get("action") == ACTION_LAUNCH_NEXT:
                launches.append(str(res["next_run_id"]))
            if res.get("card"):
                cards.append(str(res["card"]))

    summary = {
        "ok": not errors,
        "drained": drained,
        "processed": drained,
        "actions": actions,
        "results": results,
        "cards": cards,
        "restarts": restarts,
        "launches": launches,
        "reconciled": reconciled,
        "errors": errors,
        "next": (
            "agentkit supervise --once --runs-dir "
            + shlex.quote(str(store.runs_dir))
        ),
    }
    return summary, (1 if errors else 0)
