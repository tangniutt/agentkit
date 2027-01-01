"""Deterministic one-shot duty supervisor for terminal runs.

A terminal transition writes one structured ``kind == "terminal"`` event to
the run's ``events.jsonl`` and then makes a best-effort invocation of::

    agentkit supervise --once --runs-dir D [--inbox DIR]

``supervise`` is never a daemon.  It takes an exclusive flock, drains unacked
terminal events, performs exactly one deterministic duty action per event,
records per-run duty state in ``supervisor-state.json``, and exits.

Rules:
  * failed with reason in {env_error, model_error}: restart the same brief
    once as a new run with key ``<key>-retry1``; a ``model_error`` whose
    recorded error text indicates rate-limit/quota exhaustion escalates by
    card instead of retrying into a cap;
  * done: launch the lexicographically first ``<runs_dir>/queue/*.json``
    brief, consuming it once; when the run's queue item carries manager
    ``sealed_checks``, run that check first and emit a ``sealed_pass`` /
    ``sealed_fail`` verdict card (chaining the next brief only on pass);
  * grouped (best-of-N) done runs: the first whose sealed checks pass becomes
    the immutable winner (``<runs_dir>/groups/<group>.json`` + a
    ``group_winner`` card); later grouped runs (pass or fail) get a
    ``group_loser`` card (reason ``superseded``) and never chain-next; when
    every grouped run is terminal and none passed, emit one ``group_failed``
    card and no winner file;
  * anything else: write an escalation card to ``<inbox>/<run_id>.json``.

Terminal events and cards are built from codes and paths only.  Worker free
text (``status.detail``, task text, trajectory content) is never copied.
Captured sealed-check output goes only to ``<run_dir>/sealed-check.log``
(tail <=2000 chars).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import select
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import store as st
from .store import RunStore, atomic_write_json, file_lock, read_json, run_lock, try_run_lock

INFRA_REASONS = frozenset({"env_error", "model_error"})
TERMINAL_KIND = "terminal"
TERMINAL_FACT_FILE = "terminal.json"


def _terminal_fact(run_dir: Path | str) -> dict | None:
    """Read the first-wins terminal fact; symlinks/corrupt data are ignored."""
    path = Path(run_dir) / TERMINAL_FACT_FILE
    try:
        if path.is_symlink() or not path.is_file():
            return None
    except OSError:
        return None
    data = read_json(path)
    if not isinstance(data, dict):
        return None
    if data.get("state") not in ("done", "failed"):
        return None
    return data


def _authoritative_status(run_dir: Path | str) -> dict | None:
    """Advisory status.json overlaid by the immutable terminal fact, if any."""
    root = Path(run_dir)
    status_path = root / "status.json"
    status = None
    try:
        if not status_path.is_symlink():
            status = read_json(status_path)
    except OSError:
        status = None
    fact = _terminal_fact(root)
    if fact is None:
        return status
    out: dict = dict(status) if isinstance(status, dict) else {}
    snap = fact.get("status")
    if isinstance(snap, dict):
        out.update(snap)
    out["run_id"] = fact.get("run_id") or out.get("run_id") or root.name
    out["state"] = fact.get("state")
    out["reason"] = fact.get("reason")
    return out
SUPERVISOR_STATE_FILE = "supervisor-state.json"
SUPERVISOR_LOCK_FILE = ".supervise.lock"
QUEUE_DIRNAME = "queue"
INBOX_DIRNAME = "inbox"
GROUPS_DIRNAME = "groups"

ACTION_RESTART = "restart"
ACTION_LAUNCH_NEXT = "launch_next"
ACTION_ESCALATE = "escalate"
ACTION_SEALED_CHECK = "sealed_check"

# Issue #85: a credential handoff refused under the issue #73 default must not
# launch a doomed keyless continuation.  Card/summary reasons name both the
# refusal and the explicit opt-in an operator can use to allow it.
KEY_HANDOFF_REFUSED_REASON = (
    "key_handoff_refused_no_isolation: credential handoff refused without UID "
    "isolation; set AGENTKIT_ALLOW_UNISOLATED_KEY=1 or pass "
    "--allow-unisolated-key to continue"
)

# Issue #112 M4: the parent must not pre-fill the supervisor secret pipe.
# The child seals itself, checks TracerPid, and writes this marker over an
# inherited ready pipe; only then may the parent write the credential.
SUPERVISOR_READY_MARKER = b"SUPERVISOR_SEALED_READY\n"
SUPERVISOR_READY_TIMEOUT_S = 2.0

# A model_error caused by rate-limit/quota exhaustion must not be retried
# into a daily cap.  Classification prefers structured HTTP status / error
# type fields; free text is only checked for known quota signatures, never
# for a bare "429" that could simply be a request id (issue #64).
_QUOTA_ERROR_RE = re.compile(
    r"rate[\s_-]*limit|too[\s_-]*many[\s_-]*requests|resource[\s_-]*exhausted"
    r"|throttl|\bquota\b|credit balance (?:is )?too low|insufficient credits?"
    r"|out of credits|billing[\s_-]*(?:hard[\s_-]*)?limit"
    r"|exceeded your current quota",
    re.IGNORECASE,
)
_QUOTA_HTTP_STATUS_RE = re.compile(
    r"(?:http(?:[\s_-]*(?:status|code))?|status(?:[\s_-]*code)?"
    r"|error(?:[\s_-]*code)?|response(?:[\s_-]*code)?)"
    r"\s*[:=]?\s*(?:HTTP\s*)?(429|402)\b",
    re.IGNORECASE,
)

SEALED_PASS_KIND = "sealed_pass"
SEALED_FAIL_KIND = "sealed_fail"
SEALED_CHECK_FAILED_REASON = "sealed_check_failed"
SEALED_CHECK_TIMEOUT_REASON = "sealed_check_timeout"
SEALED_LOG_NAME = "sealed-check.log"
SEALED_PID_NAME = "sealed-check.pid"
SEALED_RESULT_NAME = "sealed-check.result.json"
SEALED_LOG_TAIL_CHARS = 2000

GROUP_WINNER_KIND = "group_winner"
GROUP_LOSER_KIND = "group_loser"
GROUP_FAILED_KIND = "group_failed"
GROUP_SUPERSEDED_REASON = "superseded"
GROUP_FAILED_REASON = "sealed_check_failed"
ACTION_GROUP_WINNER = "group_winner"
ACTION_GROUP_LOSER = "group_loser"
ACTION_GROUP_FAILED = "group_failed"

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
        "key_handoff_refused": False,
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
        state["key_handoff_refused"] = bool(data.get("key_handoff_refused"))
        intent = data.get("next_intent")
        if isinstance(intent, dict):
            state["next_intent"] = intent
    return state


def write_state(run_dir: Path, state: dict) -> None:
    # Keep the five contracted duty-state fields.  An in-flight queue intent is
    # persisted as an optional sixth field only while a done run is between
    # launching the next item and acknowledging its own terminal event; it is
    # what lets a SIGKILLed supervisor resume without launching a second item.
    out = {
        "acked_id": state.get("acked_id"),
        "actions": list(state.get("actions") or []),
        "retry_count": int(state.get("retry_count") or 0),
        "restart_used": bool(state.get("restart_used")),
        "next_started": bool(state.get("next_started")),
    }
    intent = state.get("next_intent")
    if isinstance(intent, dict):
        out["next_intent"] = st.redact_structured(intent)
    # Persist a refused key-handoff marker only when true.  If the caller did
    # not mention it, preserve an existing marker so an unrelated state write
    # cannot silently re-open a refused continuation.
    if "key_handoff_refused" in state:
        refused_marker = bool(state.get("key_handoff_refused"))
    else:
        existing = read_json(state_path(run_dir))
        refused_marker = isinstance(existing, dict) and bool(
            existing.get("key_handoff_refused")
        )
    if refused_marker:
        out["key_handoff_refused"] = True
    atomic_write_json(state_path(run_dir), out)
    # If the exact process API key landed in a data artifact (for example a
    # queue path), flag it in status rather than silently rewriting the data.
    try:
        status_file = Path(run_dir) / "status.json"
        status_obj = read_json(status_file)
        if isinstance(status_obj, dict):
            flagged = st.attach_artifact_secret_flags(Path(run_dir), status_obj)
            if flagged != status_obj:
                atomic_write_json(status_file, flagged)
    except OSError:
        pass


def _next_command(run_id: str, runs_dir: Path | str | None = None) -> str:
    return f"agentkit run result {shlex.quote(run_id)}" + st.runs_dir_flag(runs_dir)


def _read_events(events_path: Path) -> list[dict]:
    events: list[dict] = []
    try:
        with open(events_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                if isinstance(item, dict):
                    events.append(item)
    except (OSError, UnicodeError, ValueError, RecursionError):
        return []
    return events


def _append_event_line(events_path: Path, event: dict) -> None:
    events_path.parent.mkdir(parents=True, exist_ok=True)
    safe_event = st.redact_structured(event)
    data = json.dumps(safe_event, separators=(",", ":"), ensure_ascii=False) + "\n"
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
        "next": _next_command(run_id, store.runs_dir),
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
            cur = _authoritative_status(run_dir)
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


# How long the terminal hook waits synchronously for the detached supervisor.
# A sealed check may legitimately run for minutes (its own ``timeout_s`` governs
# it): the hook never kills the supervisor.  Past this grace the supervisor is
# left running in its own session (async settlement); the worker/guardian can
# return immediately and no sealed-check child becomes an orphan.
HOOK_SYNC_WAIT_S = 2.0

# Live detached supervisor processes.  Each one gets a daemon reaper thread so
# a long-lived caller never accumulates zombies after a short synchronous grace.
_DETACHED_SUPERVISORS: list[subprocess.Popen] = []
_DETACHED_SUPERVISORS_LOCK = threading.Lock()


def _reap_detached_supervisors() -> None:
    """Drop already-finished detached processes from the live list.

    A reaper thread normally calls ``wait()`` and removes the process; this is
    a cheap belt-and-braces sweep for callers that invoke us repeatedly.
    """
    with _DETACHED_SUPERVISORS_LOCK:
        alive: list[subprocess.Popen] = []
        for proc in _DETACHED_SUPERVISORS:
            try:
                if proc.poll() is None:
                    alive.append(proc)
            except Exception:
                continue
        _DETACHED_SUPERVISORS[:] = alive


def _reap_detached_supervisor(proc: subprocess.Popen) -> None:
    try:
        proc.wait()
    except Exception:
        pass
    finally:
        with _DETACHED_SUPERVISORS_LOCK:
            try:
                _DETACHED_SUPERVISORS.remove(proc)
            except ValueError:
                pass


@contextmanager
def _best_effort_run_lock(run_dir: Path):
    """Non-blocking per-run flock for supervisor bookkeeping.

    The supervisor must never deadlock on a run lock a worker's terminal hook
    may still hold (issue #59).  Every write it makes here is atomic already,
    so when the lock is busy we proceed without it instead of blocking.
    """
    with try_run_lock(run_dir) as held:
        yield held


def _supervisor_subprocess_env(
    env: dict[str, str] | None = None,
    *,
    home_parent: Path | str | None = None,
) -> dict[str, str]:
    """Build the supervisor subprocess env: clean, never carrying credentials.

    The worker/guardian environments already hold non-secret config, so the
    only thing handed to the supervisor out-of-band is the API key, over a
    private pipe fd (see ``invoke_supervisor``).  Every secret-looking variable
    is stripped so ``/proc/<supervisor>/environ`` cannot leak it.
    """
    base = dict(os.environ)
    if env:
        for key, value in env.items():
            upper = str(key).upper()
            if st.is_secret_env_name(key):
                continue
            if upper.startswith("AGENTKIT_"):
                base[key] = value
    extra_allow: set[str] = set()
    if os.environ.get("PYTEST_CURRENT_TEST"):
        extra_allow.update(
            k
            for k in base
            if k.startswith("FAKE_DOCKER_") and not st.is_secret_env_name(k)
        )
    return st.worker_env(
        base,
        extra_allow=extra_allow,
        home_parent=home_parent,
        home_prefix=".supervisor-home-",
    )


def _self_tracer_pid() -> int | None:
    """Return /proc/self/status TracerPid, or None when unreadable."""
    try:
        with open("/proc/self/status", "r", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("TracerPid:"):
                    try:
                        return int(line.split(":", 1)[1].strip())
                    except (ValueError, IndexError):
                        return None
    except OSError:
        return None
    return None


def seal_supervisor_for_key_handoff() -> bool:
    """Clear dumpability and verify (dumpable=0, TracerPid=0) fail-closed."""
    if not st.disable_dumpable():
        return False
    if st.get_dumpable() != 0:
        return False
    return _self_tracer_pid() == 0


def _close_quiet(fd: int | None) -> None:
    if fd is None:
        return
    try:
        os.close(int(fd))
    except (OSError, TypeError, ValueError):
        pass


def _supervisor_key_bytes(secret: str | bytes | bytearray | None) -> bytearray | None:
    if not secret:
        return None
    if isinstance(secret, bytearray):
        return bytearray(secret)
    if isinstance(secret, bytes):
        return bytearray(secret)
    return bytearray(str(secret).encode("utf-8"))


def _wait_for_supervisor_ready(fd: int, timeout: float) -> bool:
    """Return True only after the child writes the sealed-ready marker."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    data = bytearray()
    while True:
        if SUPERVISOR_READY_MARKER in data:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            readable, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            return False
        if not readable:
            return False
        try:
            chunk = os.read(fd, 256)
        except OSError:
            return False
        if not chunk:
            return SUPERVISOR_READY_MARKER in data
        data.extend(chunk)
        if len(data) > 4096:
            return False


def _write_supervisor_key(fd: int, key_bytes: bytearray) -> None:
    view = memoryview(key_bytes)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write to supervisor secret pipe")
        view = view[written:]


def invoke_supervisor(
    store: RunStore,
    env: dict[str, str] | None = None,
    *,
    api_key: str | None = None,
    api_key_fd: int | None = None,
    wait_s: float | None = None,
    key_handoff_refused: bool = False,
    proxy_credentials: dict[str, str] | None = None,
) -> None:
    """Best-effort terminal hook: never fail (or block forever on) its caller.

    The API key is never placed in the supervisor subprocess environment and
    the secret pipe is never pre-filled.  A fresh empty key pipe and a
    sealed-ready pipe are inherited by the child; the child seals itself
    (dumpable=0 + TracerPid=0) and signals ready before the parent writes any
    key bytes.  Timeout or child failure sends no key and fails closed.
    """
    _reap_detached_supervisors()
    key_bytes: bytearray | None = None
    proxy_bytes: bytes | None = None
    key_r: int | None = None
    key_w: int | None = None
    ready_r: int | None = None
    ready_w: int | None = None
    proxy_r: int | None = None
    proxy_w: int | None = None
    try:
        # Issue #73: refuse the credential handoff by default when no true
        # cross-UID isolation exists and the operator has not explicitly
        # opted in.  The supervisor still runs to drain events and execute
        # sealed checks; it simply cannot launch credentialed follow-up runs.
        allowed = st.key_handoff_allowed()
        refused = (not allowed) and bool(
            key_handoff_refused or api_key is not None or api_key_fd is not None
        )
        if not allowed:
            _close_quiet(api_key_fd)
            api_key_fd = None
            api_key = None
        else:
            if api_key_fd is not None:
                if api_key is None:
                    api_key = st.read_secret_fd(api_key_fd)
                else:
                    _close_quiet(api_key_fd)
                api_key_fd = None
            key_bytes = _supervisor_key_bytes(api_key)
            raw_proxy = (
                proxy_credentials
                if isinstance(proxy_credentials, dict)
                else st.proxy_credentials()
            )
            clean_proxy = {
                str(name): str(value)
                for name, value in raw_proxy.items()
                if name in st.PROXY_ENV_NAMES
                and isinstance(value, str)
                and value
            }
            if clean_proxy:
                proxy_bytes = json.dumps(
                    clean_proxy, separators=(",", ":")
                ).encode("utf-8")
        cmd = st.isolated_python_command(
            "agentkit.cli:main",
            [
                "supervise",
                "--once",
                "--runs-dir",
                str(store.runs_dir),
            ],
        )
        if key_bytes:
            # Empty pipes: neither end carries the secret before Popen.
            key_r, key_w = os.pipe()
            ready_r, ready_w = os.pipe()
            cmd += [
                "--api-key-fd",
                str(key_r),
                "--sealed-ready-fd",
                str(ready_w),
            ]
            if proxy_bytes:
                proxy_r, proxy_w = os.pipe()
                cmd += ["--proxy-fd", str(proxy_r)]
        if refused:
            # Issue #85: the supervisor must know the handoff was refused (not
            # merely absent) so it does not launch a doomed keyless retry.
            cmd += ["--key-handoff-refused"]
        proc: subprocess.Popen | None = None
        child_fds = tuple(fd for fd in (key_r, ready_w, proxy_r) if fd is not None)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd="/",
                env=_supervisor_subprocess_env(env, home_parent=store.runs_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
                pass_fds=child_fds,
            )
        finally:
            _close_quiet(key_r)
            _close_quiet(ready_w)
            _close_quiet(proxy_r)
            key_r = ready_w = proxy_r = None
        if proc is None:
            return
        if key_w is not None and ready_r is not None:
            try:
                if _wait_for_supervisor_ready(ready_r, SUPERVISOR_READY_TIMEOUT_S):
                    if key_bytes:
                        _write_supervisor_key(key_w, key_bytes)
                    if proxy_bytes and proxy_w is not None:
                        view = memoryview(proxy_bytes)
                        while view:
                            written = os.write(proxy_w, view)
                            if written <= 0:
                                raise OSError("short proxy credential write")
                            view = view[written:]
            except OSError:
                # Broken pipe/failure means no key was accepted; fail closed.
                pass
            finally:
                _close_quiet(key_w)
                _close_quiet(ready_r)
                _close_quiet(proxy_w)
                key_w = ready_r = proxy_w = None
        grace = HOOK_SYNC_WAIT_S if wait_s is None else max(0.0, float(wait_s))
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            # Async settlement: the supervisor keeps its own session and will
            # finish the pass (sealed checks include) on its own.  Reap it
            # asynchronously so a long-lived caller never collects zombies.
            with _DETACHED_SUPERVISORS_LOCK:
                _DETACHED_SUPERVISORS.append(proc)
            thread = threading.Thread(
                target=_reap_detached_supervisor,
                args=(proc,),
                name="agentkit-supervisor-reaper",
                daemon=True,
            )
            thread.start()
        except Exception:
            pass
    except Exception:
        return
    finally:
        for fd in (key_r, key_w, ready_r, ready_w, proxy_r, proxy_w):
            _close_quiet(fd)
        if key_bytes is not None:
            st.zero_secret_buffer(key_bytes)


# ---------------------------------------------------------------------------
# supervisor implementation
# ---------------------------------------------------------------------------


def _iter_run_dirs(store: RunStore) -> list[Path]:
    if not store.runs_dir.is_dir():
        return []
    ignored = {"worktrees", QUEUE_DIRNAME, INBOX_DIRNAME, GROUPS_DIRNAME}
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
    card = st.redact_structured(card)
    atomic_write_json(card_path, card)
    return card_path


def _write_refusal_card(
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
    """Write the key-handoff refusal card once; later passes reuse it.

    Repeated keyless supervise passes must keep escalating without churning
    the same refusal card (and without rewriting its verdict when a sealed
    check result is already cached).
    """
    card_path = inbox_dir / f"{run_id}.json"
    existing = read_json(card_path)
    if (
        isinstance(existing, dict)
        and existing.get("run_id") == run_id
        and existing.get("reason") == reason
    ):
        return card_path
    return _write_card(
        inbox_dir,
        run_id,
        event,
        reason,
        actions,
        retry_count,
        diffstat,
        paths,
        recommended_next,
        kind=kind,
    )


def _remove_refusal_card(inbox_dir: Path, run_id: str) -> None:
    """Remove a stale refusal card after the continuation is accepted."""
    card_path = inbox_dir / f"{run_id}.json"
    existing = read_json(card_path)
    if isinstance(existing, dict) and existing.get("reason") == KEY_HANDOFF_REFUSED_REASON:
        try:
            card_path.unlink()
        except OSError:
            pass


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


def _queue_content_sha256(path: Path) -> str | None:
    """Return the SHA-256 of a queue file's exact bytes, or None if unreadable."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    return hashlib.sha256(raw).hexdigest()


def _deterministic_queue_key(path: Path, digest: str | None = None) -> str:
    """Deterministic idempotency key for a keyless queue item.

    The key binds the queue filename and the exact file content.  That makes
    recovery after SIGKILL stable (the same on-disk item always derives the
    same key) while keeping two identical payloads in different queue files as
    two distinct items, each launched at most once.  A same-named replacement
    with different content derives a new key and is treated as a new item.
    """
    if digest is None:
        digest = _queue_content_sha256(path)
    if digest is None:
        digest = hashlib.sha256(Path(path).name.encode("utf-8")).hexdigest()
    seed = Path(path).name.encode("utf-8") + b"\0" + digest.encode("ascii")
    return "akq-" + hashlib.sha256(seed).hexdigest()[:32]


def _queue_entry(path: Path | str, digest: str | None = None) -> dict | None:
    """Build a hash-bound deletion record for an intent."""
    p = Path(path)
    if digest is None:
        digest = _queue_content_sha256(p)
    if not isinstance(digest, str) or not digest:
        return None
    try:
        resolved = str(p.resolve())
    except OSError:
        resolved = str(p)
    return {"path": resolved, "sha256": digest}


def _queue_entry_matches(entry: dict) -> bool:
    raw = entry.get("path")
    expected = entry.get("sha256")
    if not isinstance(raw, str) or not raw or not isinstance(expected, str) or not expected:
        return False
    actual = _queue_content_sha256(Path(raw))
    return actual is not None and actual == expected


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
        if isinstance(wall, bool):
            raise ValueError(
                f"queue brief has invalid wall_minutes: {path.name}"
            )
        try:
            wall = float(wall)
        except (TypeError, ValueError, OverflowError) as e:
            raise ValueError(
                f"queue brief has invalid wall_minutes: {path.name}"
            ) from e
        if not math.isfinite(wall) or wall <= 0:
            raise ValueError(
                f"queue brief wall_minutes must be a finite number > 0: {path.name}"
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
    group = data.get("group")
    if group is not None:
        if not isinstance(group, str) or not group.strip():
            raise ValueError(f"queue brief has invalid group: {path.name}")
        group = group.strip()
        if _safe_group_id(group) is None:
            raise ValueError(f"queue brief has invalid group: {path.name}")
    return {
        "key": key,
        "repo": repo,
        "task": task,
        "base": base,
        "wall_minutes": wall,
        "run_id": q_run_id,
        "sealed_checks": sealed,
        "group": group,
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


def _sealed_pid_path(run_dir: Path) -> Path:
    return run_dir / SEALED_PID_NAME


def _reap_stale_sealed_check(run_dir: Path) -> None:
    """Kill a still-live sealed check left by a SIGKILLed supervisor.

    The bridge also watches a parent-death pipe and kills its own process
    group, but a rerun can race ahead of the bridge's 50 ms poll.  The pid
    marker closes that window: if the old check is still alive with the same
    kernel start time, its process group is killed before a second one starts.
    """
    marker = _sealed_pid_path(run_dir)
    data = read_json(marker)
    if isinstance(data, dict):
        pid = data.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            try:
                st.kill_tree(pid, expected_start_time=data.get("start_time"))
            except Exception:
                pass
    try:
        marker.unlink()
    except OSError:
        pass


def _sealed_spec_sha256(spec: dict) -> str:
    """Stable digest of a sealed-check spec (never includes credentials)."""
    try:
        raw = json.dumps(spec, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        raw = repr(spec)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sealed_result_path(run_dir: Path) -> Path:
    return run_dir / SEALED_RESULT_NAME


def _store_sealed_result(
    run_dir: Path,
    spec_sha256: str,
    *,
    passed: bool,
    reason: str,
    returncode: int | None,
    timed_out: bool = False,
) -> None:
    try:
        atomic_write_json(
            _sealed_result_path(run_dir),
            {
                "spec_sha256": spec_sha256,
                "passed": bool(passed),
                "reason": reason if isinstance(reason, str) else "",
                "returncode": returncode if isinstance(returncode, int) and not isinstance(returncode, bool) else None,
                "timed_out": bool(timed_out),
            },
        )
    except OSError:
        pass


def _cached_sealed_result(run_dir: Path, spec_sha256: str) -> tuple[bool, str, int | None] | None:
    stored = read_json(_sealed_result_path(run_dir))
    if not isinstance(stored, dict):
        return None
    if stored.get("spec_sha256") != spec_sha256:
        return None
    passed = stored.get("passed")
    if not isinstance(passed, bool):
        return None
    reason = stored.get("reason") if isinstance(stored.get("reason"), str) else ""
    rc = stored.get("returncode")
    if not isinstance(rc, int) or isinstance(rc, bool):
        rc = None
    return passed, reason, rc


def _run_sealed_check(
    store: RunStore, run_dir: Path, spec: dict
) -> tuple[bool, str, int | None]:
    """Run one manager-sealed check and return (passed, code, returncode).

    Codes only ever enter cards.  Captured stdout/stderr is written only to
    ``<run_dir>/sealed-check.log``, truncated to its tail of <=2000 chars.

    The check runs under a tiny clean bridge in its own session.  On timeout
    the whole process group is SIGKILLed (even if the bridge leader itself
    already exited).  The bridge also watches a pipe whose write end belongs to
    the supervisor: if the supervisor is SIGKILLed, the pipe closes and the
    bridge kills its process group, so no orphan check survives and a rerun
    does not launch a duplicate live check.
    """
    _reap_stale_sealed_check(run_dir)
    spec_sha256 = _sealed_spec_sha256(spec)
    # If a previous supervisor was SIGKILLed after the check completed, the
    # bridge's durable result prevents rerunning the command.  Mid-check kills
    # leave no completed result, so recovery still reruns once from scratch.
    cached = _cached_sealed_result(run_dir, spec_sha256)
    if cached is not None:
        return cached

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
    # Execute the sealed command through a tiny clean bridge (minimal env,
    # fresh exec => dumpable=1, no key).  The bridge stays the sealed check's
    # direct parent, is never key-holding, and keeps the key-holding
    # supervisor (dumpable=0) out of /proc/<ppid>/environ reads.  The bridge
    # is a session leader; timeout kills the whole process group, and the
    # parent-death pipe makes the bridge kill its group if we die first.
    bridge_code = (
        "import json, os, select, signal, subprocess, sys\n"
        "watch_fd = int(sys.argv[1])\n"
        "cmd = sys.argv[2:]\n"
        "result_path = os.environ.pop('AK_SEALED_RESULT', '')\n"
        "spec_tag = os.environ.pop('AK_SEALED_TAG', '')\n"
        "def kill_group():\n"
        "    try:\n"
        "        os.kill(os.getppid(), signal.SIGKILL)\n"
        "    except OSError:\n"
        "        pass\n"
        "    try:\n"
        "        os.killpg(os.getpgrp(), signal.SIGKILL)\n"
        "    except OSError:\n"
        "        pass\n"
        "def write_result(rc):\n"
        "    try:\n"
        "        tmp = result_path + '.tmp'\n"
        "        with open(tmp, 'w', encoding='utf-8') as f:\n"
        "            json.dump({'spec_sha256': spec_tag, 'passed': rc == 0,\n"
        "                       'reason': '' if rc == 0 else 'sealed_check_failed',\n"
        "                       'returncode': rc, 'timed_out': False}, f)\n"
        "            f.flush()\n"
        "            os.fsync(f.fileno())\n"
        "        os.replace(tmp, result_path)\n"
        "    except OSError:\n"
        "        pass\n"
        "p = subprocess.Popen(cmd)\n"
        "while True:\n"
        "    rc = p.poll()\n"
        "    if rc is not None:\n"
        "        write_result(rc)\n"
        "        raise SystemExit(rc)\n"
        "    try:\n"
        "        ready, _, _ = select.select([watch_fd], [], [], 0.05)\n"
        "    except (OSError, ValueError):\n"
        "        break\n"
        "    if ready:\n"
        "        try:\n"
        "            data = os.read(watch_fd, 1)\n"
        "        except OSError:\n"
        "            data = b''\n"
        "        if not data:\n"
        "            kill_group()\n"
        "            raise SystemExit(137)\n"
        "raise SystemExit(p.wait())\n"
    )
    watch_r = -1
    watch_w = -1
    proc: subprocess.Popen | None = None
    try:
        try:
            watch_r, watch_w = os.pipe()
        except OSError:
            return False, SEALED_CHECK_FAILED_REASON, None
        # -I -S: the bridge is stdlib-only and must not import sitecustomize,
        # usercustomize or .pth files from worker-writable paths (issue #73).
        # When bubblewrap is available, the *bridge* runs inside the sandbox
        # and spawns the sealed command as its child: the check's parent is
        # then the clean bridge (readable minimal env, no key), while the
        # command itself cannot write source/package dirs.  The bridge, bwrap
        # and command share the host PID namespace and process group so
        # timeout cleanup can kill the bwrap process itself and every child.
        bridge_cmd = [
            sys.executable,
            "-I",
            "-S",
            "-c",
            bridge_code,
            str(watch_r),
            *cmd,
        ]
        try:
            brief = read_json(run_dir / "brief.json") or {}
            ro_paths = [
                str(brief.get("repo") or ""),
                str(st.next_dir_of_package()),
                str(st.next_dir_of_package() / "vendor"),
                *st._site_package_dirs(),
            ]
            git_rw = st.git_metadata_write_paths(brief.get("worktree"))
            bridge_cmd = st.sandbox_command(
                bridge_cmd,
                read_write_paths=[str(cwd), str(run_dir), str(store.runs_dir)],
                read_only_paths=ro_paths,
                read_write_overrides=git_rw,
            )
        except Exception:  # noqa: BLE001 - fall back to the unwrapped bridge
            bridge_cmd = [
                sys.executable,
                "-I",
                "-S",
                "-c",
                bridge_code,
                str(watch_r),
                *cmd,
            ]
        try:
            bridge_env = st.minimal_env()
            # The bridge learns the result path out-of-band so it never enters
            # the bridge/check argv (which must not look like a supervisor).
            bridge_env["AK_SEALED_RESULT"] = str(_sealed_result_path(run_dir))
            bridge_env["AK_SEALED_TAG"] = spec_sha256
            proc = subprocess.Popen(
                bridge_cmd,
                cwd=str(cwd),
                env=bridge_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(watch_r,),
            )
        except (OSError, ValueError):
            return False, SEALED_CHECK_FAILED_REASON, None
        # Parent keeps only the write end; when this process dies (including
        # SIGKILL) the kernel closes it and the bridge sees EOF.
        try:
            os.close(watch_r)
        except OSError:
            pass
        watch_r = -1
        bridge_start_time = st.process_start_time(proc.pid)
        try:
            atomic_write_json(
                _sealed_pid_path(run_dir),
                {
                    "pid": proc.pid,
                    "start_time": bridge_start_time,
                },
            )
        except OSError:
            pass
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as e:
            timed_out = True
            # Persist the terminal timeout verdict *before* killing/reaping:
            # a SIGKILL here must not make recovery execute the check again.
            _store_sealed_result(
                run_dir,
                spec_sha256,
                passed=False,
                reason=SEALED_CHECK_TIMEOUT_REASON,
                returncode=None,
                timed_out=True,
            )
            # Kill the bwrap process itself and its descendant tree: bwrap
            # is the direct child we spawned, and its host PID stays visible
            # because agentkit never enters a PID namespace (issue #117).
            # Capture descendants before the leader exits.  Only signal the
            # bridge's process group after identity verification; never raw
            # killpg (#114 I2).  The Popen handle also lets us
            # terminate/reap our direct child without leaving an orphan when
            # identity is unavailable.
            try:
                st.kill_tree(
                    proc.pid,
                    expected_start_time=bridge_start_time,
                    run_id=run_dir.name,
                )
            except Exception:  # noqa: BLE001 - cleanup is best effort
                pass
            try:
                st.kill_process_group(
                    proc.pid,
                    expected_start_time=bridge_start_time,
                    run_id=run_dir.name,
                )
            except Exception:
                pass
            try:
                descendants = st._descendants(proc.pid)
            except Exception:
                descendants = []
            for descendant in descendants:
                try:
                    os.kill(descendant, signal.SIGKILL)
                except OSError:
                    pass
            try:
                if proc.poll() is None:
                    proc.kill()
            except OSError:
                pass
            try:
                rest, _ = proc.communicate(timeout=5)
                if rest:
                    output = (output or b"") + rest
            except subprocess.TimeoutExpired:
                pass
            if not output and e.stdout:
                output = e.stdout if isinstance(e.stdout, bytes) else str(e.stdout).encode("utf-8", errors="replace")
            if e.stderr:
                err = e.stderr if isinstance(e.stderr, bytes) else str(e.stderr).encode("utf-8", errors="replace")
                output = (output or b"") + err
        returncode = int(proc.returncode) if proc.returncode is not None else None
    except (OSError, ValueError):
        return False, SEALED_CHECK_FAILED_REASON, None
    finally:
        if watch_r >= 0:
            try:
                os.close(watch_r)
            except OSError:
                pass
        if watch_w >= 0:
            try:
                os.close(watch_w)
            except OSError:
                pass
        try:
            _sealed_pid_path(run_dir).unlink()
        except OSError:
            pass

    try:
        log_path.write_text(st.redact_text(_tail_text(output)), encoding="utf-8")
    except OSError:
        pass
    if timed_out:
        _store_sealed_result(
            run_dir,
            spec_sha256,
            passed=False,
            reason=SEALED_CHECK_TIMEOUT_REASON,
            returncode=None,
            timed_out=True,
        )
        return False, SEALED_CHECK_TIMEOUT_REASON, None
    passed = returncode == 0
    reason = "" if passed else SEALED_CHECK_FAILED_REASON
    _store_sealed_result(
        run_dir,
        spec_sha256,
        passed=passed,
        reason=reason,
        returncode=returncode,
    )
    return passed, reason, returncode


def _start_restart(
    store: RunStore,
    brief: dict,
    state: dict,
    *,
    run_id: str | None = None,
    sealed_spec: dict | None = None,
    sealed_qfile: Path | None = None,
    insecure_key_in_worker: bool = False,
) -> str:
    """Launch the single allowed retry run and initialize inherited duty state.

    The retry inherits any manager-sealed acceptance association from the
    original run (issue #64): its brief carries the spec and, for a queued
    association item, the source queue path.  Chaining from the retry is then
    gated on that check and the original item is consumed instead of stranded.
    """
    from . import runner  # local import avoids a module cycle

    key = brief.get("key")
    if isinstance(key, str) and key:
        retry_key = f"{key}-retry1"
    else:
        # Keyless failed run: derive a deterministic retry key from the
        # original run identity (or, as a last resort, a content hash of the
        # brief).  A SIGKILL during restart therefore resumes the same retry
        # instead of launching a second keyless worker (issue #74).
        source_run = run_id or brief.get("run_id")
        if isinstance(source_run, str) and source_run:
            retry_key = f"akretry-{source_run}-retry1"
        else:
            seed = hashlib.sha256(
                json.dumps(brief, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:24]
            retry_key = f"akretry-{seed}-retry1"
    wall_minutes = brief.get("wall_minutes")
    wall_ok = not isinstance(wall_minutes, bool) and isinstance(wall_minutes, (int, float))
    if wall_ok:
        try:
            wall_ok = math.isfinite(float(wall_minutes)) and wall_minutes > 0
        except (TypeError, ValueError, OverflowError):
            wall_ok = False
    if not wall_ok:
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
    group = brief.get("group")
    if not isinstance(group, str) or not group.strip():
        group = None
    spec = sealed_spec if isinstance(sealed_spec, dict) else None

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
        group=group,
        sealed_checks=spec,
        sealed_source_queue=str(sealed_qfile) if sealed_qfile is not None else None,
        insecure_key_in_worker=bool(insecure_key_in_worker),
        key_via_supervisor=bool(
            st.get_process_api_key() and st.key_handoff_allowed()
        ),
    )
    new_run_id = out.get("run_id") if isinstance(out, dict) else None
    if rc != 0 or not new_run_id:
        raise RuntimeError("restart launch failed")

    retry_dir = store.run_dir(str(new_run_id))
    if spec is not None or sealed_qfile is not None:
        # Patch the retry brief even when ``start_run`` returned an already
        # existing run (the previous supervisor may have been SIGKILLed after
        # creating it but before recording the association).
        try:
            retry_brief = read_json(retry_dir / "brief.json")
            if isinstance(retry_brief, dict):
                changed = False
                if spec is not None and not isinstance(retry_brief.get("sealed_checks"), dict):
                    retry_brief["sealed_checks"] = spec
                    changed = True
                if sealed_qfile is not None:
                    src = str(sealed_qfile)
                    if retry_brief.get("sealed_source_queue") != src:
                        retry_brief["sealed_source_queue"] = src
                        changed = True
                if changed:
                    atomic_write_json(retry_dir / "brief.json", retry_brief)
        except OSError:
            pass

    # If a previous SIGKILLed pass already launched *and* settled this retry
    # (its own hook may run once the flock is released), never re-arm it by
    # overwriting a durable ack.  Only initialize fresh duty state.
    try:
        settled = read_state(retry_dir)
    except OSError:
        settled = {}
    if not settled.get("acked_id") and not settled.get("next_started"):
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
        write_state(retry_dir, retry_state)
    return str(new_run_id)


def _consume_queue_file(qfile: Path, expected_sha256: str | None = None) -> bool:
    """Delete a queue item, optionally only while its content still matches.

    Intent-driven deletions must pass the content hash captured when the intent
    was written.  If the manager replaced the same-named file with a new task,
    the hash differs and the file is left behind as a new item (issue #74).
    Returns True when the file is absent afterwards, False when it was left.
    """
    qfile = Path(qfile)
    if not qfile.exists():
        return True
    if qfile.is_symlink() or not qfile.is_file():
        return False
    if expected_sha256 is not None:
        if _queue_content_sha256(qfile) != expected_sha256:
            return False
    try:
        qfile.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _is_launchable_brief(data: object) -> bool:
    """True for a queue item that carries a real launchable brief.

    A full brief carrying ``sealed_checks`` is still launchable: the spec is
    stored on the launched run and gates that run's own completion.
    """
    if not isinstance(data, dict):
        return False
    repo = data.get("repo")
    task = data.get("task")
    return (
        isinstance(repo, str)
        and bool(repo.strip())
        and isinstance(task, str)
        and bool(task.strip())
    )


def _is_sealed_association(data: object) -> bool:
    """True for a queue item that is not a launchable brief.

    A sealed association item (``sealed_checks`` and/or ``run_id`` with no
    repo/task) belongs to its own run's drain and is never launched as the
    next brief.  A full brief (repo+task) with ``sealed_checks`` is *not* an
    association: it is launched and its spec is inherited by the new run.
    """
    if not isinstance(data, dict):
        return False
    if _is_launchable_brief(data):
        return False
    if isinstance(data.get("sealed_checks"), dict):
        return True
    return data.get("run_id") is not None


def _run_claim_for_queue(
    store: RunStore, run_id: str, qfile: Path
) -> dict | None:
    """Return the run's queue_claim if *qfile* was the item that launched it.

    A launched full brief is consumed at launch; if it is still on disk after a
    crash it is the run's own launch item, not an acceptance association.  A
    rewrite of the same-named file to different content is a new item, so the
    optional content hash in the claim must still match.
    """
    brief = read_json(store.run_dir(run_id) / "brief.json")
    if not isinstance(brief, dict):
        return None
    claim = brief.get("queue_claim")
    if not isinstance(claim, dict) or claim.get("queue_file") != qfile.name:
        return None
    expected = claim.get("queue_sha256")
    if isinstance(expected, str) and expected:
        actual = _queue_content_sha256(qfile)
        if actual is not None and actual != expected:
            return None
    return claim


def _run_association_queue_items(
    store: RunStore, run_id: str, brief: dict | None
) -> list[Path]:
    """Queue items that are sealed-check/self associations for *run_id*.

    Matches an explicit ``run_id`` first, then a full or bare item by the
    run's key.  Items that were the run's own launch source (queue_claim match)
    are excluded, as are items with a different explicit run_id.  Full briefs
    are included here: a full brief keyed to an already-started run is that
    run's check/self item, not a launchable next item (issue #74).
    """
    qfiles = _queue_files(store)
    if not qfiles:
        return []
    key = brief.get("key") if isinstance(brief, dict) else None
    key = key if isinstance(key, str) and key else None
    rid_matches: list[Path] = []
    key_matches: list[Path] = []
    for qfile in qfiles:
        data = read_json(qfile)
        if not isinstance(data, dict):
            continue
        if _run_claim_for_queue(store, run_id, qfile) is not None:
            # The queue item that launched this run.  Its sealed spec (if any)
            # already travelled into brief.json; never consume it from this
            # run's drain (the parent's launch intent owns that deletion).
            continue
        q_rid = data.get("run_id")
        if isinstance(q_rid, str) and q_rid:
            if q_rid == run_id:
                rid_matches.append(qfile)
            continue
        if key is not None and data.get("key") == key:
            key_matches.append(qfile)
    return rid_matches + key_matches


def _queue_association(
    store: RunStore, run_id: str, brief: dict | None = None
) -> Path | None:
    """Find the first sealed-association queue item belonging to *run_id*."""
    if brief is None:
        brief = read_json(store.run_dir(run_id) / "brief.json")
    if not isinstance(brief, dict):
        brief = {}
    for qfile in _run_association_queue_items(store, run_id, brief):
        data = read_json(qfile)
        if isinstance(data, dict) and isinstance(data.get("sealed_checks"), dict):
            return qfile
    return None


def _sealed_for_run(
    store: RunStore, run_id: str, brief: dict
) -> tuple[dict | None, Path | None]:
    """Resolve (sealed spec, source queue item) for one run.

    The spec may travel on the run's own brief (full queue briefs and restarted
    runs inherit it) or live in a queue item matched by run_id/key -- including
    a *full* brief keyed to a manually started run.  A same-key full brief is a
    check item for that run, never a launchable next item (issue #74).
    """
    spec = brief.get("sealed_checks") if isinstance(brief, dict) else None
    source_qfile: Path | None = None
    raw_source = brief.get("sealed_source_queue") if isinstance(brief, dict) else None
    if isinstance(raw_source, str) and raw_source:
        candidate = Path(raw_source)
        if candidate.is_file() and not candidate.is_symlink():
            source_qfile = candidate
    if isinstance(spec, dict):
        return spec, source_qfile
    qfile = _queue_association(store, run_id, brief)
    if qfile is None:
        return None, None
    raw = read_json(qfile)
    if isinstance(raw, dict) and isinstance(raw.get("sealed_checks"), dict):
        return raw["sealed_checks"], qfile
    return None, None
def _existing_key_run(store: RunStore, key: object) -> str | None:
    """Return the existing run id indexed by *key*, without repo/base checks.

    The key index is authoritative.  As a fallback, scan run briefs for a run
    carrying the same key: synthetic/legacy run dirs (and a registered run whose
    key mapping write was interrupted) may not be in keys.json yet.  Binding a
    queue item to such a run is what keeps a self-key full brief from being
    launched as a second task.
    """
    if not isinstance(key, str) or not key:
        return None
    data = read_json(store.keys_file)
    if isinstance(data, dict):
        rid = data.get(key)
        if isinstance(rid, str) and rid and store.run_dir(rid).is_dir():
            return rid
    if not store.runs_dir.is_dir():
        return None
    ignored = {"worktrees", QUEUE_DIRNAME, INBOX_DIRNAME, GROUPS_DIRNAME}
    for entry in sorted(store.runs_dir.iterdir(), key=lambda p: p.name):
        if (
            not entry.is_dir()
            or entry.is_symlink()
            or entry.name in ignored
            or entry.name.startswith(".")
        ):
            continue
        brief = read_json(entry / "brief.json")
        if isinstance(brief, dict) and brief.get("key") == key:
            return entry.name
    return None


def _queue_claim_run(
    store: RunStore,
    qfile: Path,
    digest: str | None,
    current_run_id: str | None = None,
) -> str | None:
    """Find an active global claim for this exact queue item.

    A claim is identified by queue filename *and* content hash, and is not
    scoped to the currently draining parent: any supervisor pass that sees an
    unacked claim must treat the item as bound/in-flight rather than launching
    a second copy under a fresh ``akq-...-2`` key.  Only once the claiming
    parent's duty is acked may the same name+bytes count as a new submission.

    The current parent's own claim is preferred when more than one match
    exists so crash-retry recovery stays idempotent.
    """
    if not isinstance(digest, str) or not digest:
        return None
    if not store.runs_dir.is_dir():
        return None
    ignored = {"worktrees", QUEUE_DIRNAME, INBOX_DIRNAME, GROUPS_DIRNAME}
    other: str | None = None
    for entry in sorted(store.runs_dir.iterdir(), key=lambda p: p.name):
        if (
            not entry.is_dir()
            or entry.is_symlink()
            or entry.name in ignored
            or entry.name.startswith(".")
        ):
            continue
        brief = read_json(entry / "brief.json")
        if not isinstance(brief, dict):
            continue
        claim = brief.get("queue_claim")
        if not isinstance(claim, dict):
            continue
        if claim.get("queue_file") != qfile.name:
            continue
        expected = claim.get("queue_sha256")
        # A same-named file rewritten to new bytes is a new submission, never
        # a crash-retry match for the old claim (N3).
        if not isinstance(expected, str) or not expected or expected != digest:
            continue
        parent = claim.get("parent_run_id")
        parent_id = parent if isinstance(parent, str) and parent else None
        if parent_id and _run_terminal_acked(store, parent_id):
            # The claiming parent already completed its duty; the item may now
            # be treated as a genuinely new submission with a fresh key.
            continue
        if current_run_id and parent_id == current_run_id:
            return entry.name
        if other is None:
            other = entry.name
    return other


def _next_available_queue_key(store: RunStore, base_key: str) -> str:
    """Return *base_key* or the first free suffixed variant.

    A keyless queue item's deterministic key is reused only for crash recovery
    of the same submission.  Once that key belongs to an older consumed run, a
    genuinely new submission gets a fresh key instead of being silently
    deduplicated by idempotency.
    """
    if _existing_key_run(store, base_key) is None:
        return base_key
    n = 2
    while True:
        candidate = f"{base_key}-{n}"
        if _existing_key_run(store, candidate) is None:
            return candidate
        n += 1


def _stamp_launched_run(
    store: RunStore,
    run_id: str,
    claim: dict,
    sealed_checks: dict | None,
) -> None:
    """Persist queue ownership/spec on a reused idempotent run directory."""
    run_dir = store.run_dir(run_id)
    brief = read_json(run_dir / "brief.json")
    if not isinstance(brief, dict):
        return
    changed = False
    if isinstance(sealed_checks, dict) and not isinstance(brief.get("sealed_checks"), dict):
        brief["sealed_checks"] = sealed_checks
        changed = True
    existing = brief.get("queue_claim")
    if not isinstance(existing, dict):
        brief["queue_claim"] = claim
        changed = True
    if changed:
        try:
            atomic_write_json(run_dir / "brief.json", brief)
        except OSError:
            pass


def _run_terminal_acked(store: RunStore, run_id: str) -> bool:
    status = _authoritative_status(store.run_dir(run_id))
    if not isinstance(status, dict) or status.get("state") not in ("done", "failed"):
        return False
    return bool(read_state(store.run_dir(run_id)).get("acked_id"))


def _launch_next_brief(
    store: RunStore,
    *,
    exclude: Path | list[Path] | set[Path] | tuple[Path, ...] | None = None,
    current_run_id: str | None = None,
    errors: list[str] | None = None,
    consume: bool = True,
    meta: dict | None = None,
    launch_blocked_reason: str | None = None,
    insecure_key_in_worker: bool = False,
) -> tuple[str | None, Path | None]:
    """Launch the first launchable queue brief and (optionally) consume it once.

    Returns ``(new_run_id, queue_path)`` or ``(None, None)``.

    Queue items bound to an existing run (by explicit ``run_id`` or key) are
    never launched as a next brief: they are that run's check/self item.  When
    the bound run is already terminal and acked, the stale item is recorded in
    ``meta["stale_queues"]`` so the caller can consume it hash-safely in its
    own intent instead of swallowing the following real item.  A full brief
    keyed to the draining run itself is likewise a self item, not a
    self-launch idempotent hit.

    Keyless items get a deterministic key derived from queue filename +
    content before launch, so a SIGKILL between launch and intent write cannot
    launch a second worker.  Malformed items are reported and skipped.
    """
    from . import runner  # local import avoids a module cycle

    excluded: set[Path] = set()
    if exclude is not None:
        if isinstance(exclude, (list, set, tuple)):
            excluded = {Path(x) for x in exclude}
        else:
            excluded = {Path(exclude)}
    launch_meta = meta if isinstance(meta, dict) else {}
    launch_meta.setdefault("stale_queues", [])
    launch_meta.setdefault("self_queues", [])

    def _recover_committed_claim(
        qfile: Path, digest: str | None, fallback_key: str | None
    ) -> tuple[str, Path] | None:
        """Bind a claim persisted by start_run before a transient failure.

        A claim made durable in the new run's brief is already the one launch
        for this queue item; returning it here prevents another parent from
        treating the still-present queue file as an unclaimed new submission.
        """
        claimed_after = _queue_claim_run(store, qfile, digest, current_run_id)
        if claimed_after is None:
            return None
        claimed_brief = read_json(store.run_dir(claimed_after) / "brief.json")
        claimed_claim = (
            claimed_brief.get("queue_claim")
            if isinstance(claimed_brief, dict)
            else None
        )
        if not (
            isinstance(claimed_claim, dict)
            and claimed_claim.get("parent_run_id") == current_run_id
        ):
            return None
        bound_status = _authoritative_status(store.run_dir(claimed_after))
        if (
            runner._is_registered_not_started(bound_status)
            and not runner._run_launch_owner_alive(bound_status)
        ):
            try:
                runner._ensure_worker_started(
                    store,
                    claimed_after,
                    api_key=st.get_process_api_key()
                    if st.key_handoff_allowed()
                    else None,
                    key_via_supervisor=bool(
                        st.get_process_api_key() and st.key_handoff_allowed()
                    ),
                )
            except Exception:  # noqa: BLE001 - intent still wins
                pass
        launch_meta["queue_hash"] = digest
        launch_meta["next_key"] = (
            claimed_brief.get("key") if isinstance(claimed_brief, dict) else fallback_key
        )
        if consume:
            _consume_queue_file(qfile, digest)
        return claimed_after, qfile

    for qfile in _queue_files(store):
        if qfile in excluded:
            continue
        data = read_json(qfile)
        if _is_sealed_association(data):
            continue
        if not _is_launchable_brief(data):
            # Let _load_queue_brief report the precise malformed-head reason.
            try:
                _load_queue_brief(qfile)
            except ValueError as e:
                if errors is not None:
                    errors.append(f"queue {qfile.name}: {e}")
            continue
        try:
            brief = _load_queue_brief(qfile)
        except ValueError as e:
            if errors is not None:
                errors.append(f"queue {qfile.name}: {e}")
            continue
        digest = _queue_content_sha256(qfile)
        key = brief.get("key")
        key = key if isinstance(key, str) and key else None

        # Resolve any existing run this queue item is bound to.  A full brief
        # keyed to a run that already exists is that run's check/self item.
        explicit_rid = data.get("run_id")
        bound_id: str | None = None
        if isinstance(explicit_rid, str) and explicit_rid and store.run_dir(explicit_rid).is_dir():
            bound_id = explicit_rid
        if bound_id is None and key is not None:
            bound_id = _existing_key_run(store, key)

        effective_key = key
        if bound_id is None and key is None:
            derived_key = _deterministic_queue_key(qfile, digest)
            claimed = _queue_claim_run(store, qfile, digest, current_run_id)
            if claimed is not None:
                # Crash-retry of this exact item from this parent: let the
                # existing claim branch below resume/consume idempotently.
                bound_id = claimed
                effective_key = derived_key
            else:
                # Same filename+bytes after the prior run already exists is a
                # NEW submission, not a retry: use a fresh key so start_run
                # cannot silently return the old run.
                effective_key = _next_available_queue_key(store, derived_key)

        if bound_id is not None:
            run_brief = read_json(store.run_dir(bound_id) / "brief.json")
            run_brief = run_brief if isinstance(run_brief, dict) else {}
            claim = run_brief.get("queue_claim")
            claim = claim if isinstance(claim, dict) else None
            claim_here = (
                claim is not None
                and claim.get("queue_file") == qfile.name
                and claim.get("parent_run_id") == current_run_id
            )
            if claim_here:
                expected = claim.get("queue_sha256")
                same_item = (
                    not isinstance(expected, str)
                    or not expected
                    or digest is None
                    or expected == digest
                )
                if same_item:
                    # An interrupted previous pass launched this exact item
                    # from this parent.  Return the existing run idempotently.
                    # If that pass was killed after registration but before
                    # spawning the worker, resume it now as well (covers direct
                    # _drain_run callers, not just supervise_once's sweep).
                    bound_status = _authoritative_status(store.run_dir(bound_id))
                    if (
                        runner._is_registered_not_started(bound_status)
                        and not runner._run_launch_owner_alive(bound_status)
                    ):
                        try:
                            runner._ensure_worker_started(
                                store,
                                bound_id,
                                api_key=st.get_process_api_key()
                                if st.key_handoff_allowed()
                                else None,
                                key_via_supervisor=bool(
                                    st.get_process_api_key()
                                    and st.key_handoff_allowed()
                                ),
                            )
                        except Exception:  # noqa: BLE001 - intent still wins
                            pass
                    launch_meta["queue_hash"] = digest
                    launch_meta["next_key"] = run_brief.get("key") or key
                    if consume:
                        _consume_queue_file(qfile, digest)
                    return bound_id, qfile
            if bound_id == current_run_id:
                # A self-keyed item belongs to the draining run.  Never return
                # it as the next launch; let the caller consume it exactly once.
                launch_meta["self_queues"].append(
                    {"path": str(qfile.resolve()), "sha256": digest}
                )
                continue
            if _run_terminal_acked(store, bound_id):
                # The bound run is already finished and its duty acked, so no
                # future drain will consume this item.  Consume it in this
                # run's intent (hash-checked) and keep scanning for a real next
                # item instead of swallowing the following brief.
                launch_meta["stale_queues"].append(
                    {"path": str(qfile.resolve()), "sha256": digest}
                )
                continue
            if (
                claim is not None
                and claim.get("queue_file") == qfile.name
                and claim.get("parent_run_id") not in (None, current_run_id)
                and errors is not None
            ):
                errors.append(f"queue {qfile.name}: duplicate key {key} already claimed")
            # Bound to a running/unacked run (or a duplicate-key item): skip it
            # and keep looking rather than launching it or stalling the queue.
            continue

        if launch_blocked_reason is not None:
            # Credential handoff was refused; do not launch a keyless worker
            # that would only burn a retry/model call.  Leave the item in
            # place so an opted-in supervisor can continue it later.
            launch_meta["launch_refused"] = launch_blocked_reason
            launch_meta["refused_queue"] = {
                "path": str(qfile.resolve()),
                "sha256": digest,
            }
            return None, None

        wall_minutes = brief["wall_minutes"]
        if wall_minutes is None:
            wall_minutes = runner.DEFAULT_WALL_MINUTES
        claim = {
            "parent_run_id": current_run_id,
            "queue_file": qfile.name,
            "key": effective_key,
        }
        if digest:
            claim["queue_sha256"] = digest
        try:
            out, rc = runner.start_run(
                store,
                repo=brief["repo"],
                task=brief["task"],
                key=effective_key,
                base=brief["base"],
                wall_minutes=float(wall_minutes),
                group=brief.get("group"),
                sealed_checks=brief.get("sealed_checks"),
                queue_claim=claim,
                insecure_key_in_worker=bool(insecure_key_in_worker),
                key_via_supervisor=bool(
                    st.get_process_api_key() and st.key_handoff_allowed()
                ),
            )
        except Exception as e:  # noqa: BLE001 - never wedge on a bad head
            if errors is not None:
                errors.append(f"queue {qfile.name}: {type(e).__name__}")
            # A transient ENOSPC (or similar) can hit *after* start_run made
            # the claim durable in the new run's brief.
            recovered = _recover_committed_claim(qfile, digest, key)
            if recovered is not None:
                return recovered
            continue
        new_run_id = out.get("run_id") if isinstance(out, dict) else None
        if rc != 0 or not new_run_id:
            if errors is not None:
                errors.append(f"queue {qfile.name}: launch failed")
            recovered = _recover_committed_claim(qfile, digest, effective_key)
            if recovered is not None:
                return recovered
            continue
        if current_run_id is not None and str(new_run_id) == current_run_id:
            # An idempotent key hit returned the draining run itself: that is
            # not the next brief (issue #59 info) — keep looking.
            if errors is not None:
                errors.append(f"queue {qfile.name}: self-launch")
            launch_meta["self_queues"].append(
                {"path": str(qfile.resolve()), "sha256": digest}
            )
            continue
        _stamp_launched_run(
            store,
            str(new_run_id),
            claim,
            brief.get("sealed_checks"),
        )
        launch_meta["queue_hash"] = digest
        launch_meta["next_key"] = effective_key
        if consume:
            _consume_queue_file(qfile, digest)
        return str(new_run_id), qfile
    return None, None
def _launch_queue_head(
    store: RunStore, *, insecure_key_in_worker: bool = False
) -> tuple[str, Path] | None:
    """Launch the next launchable queue brief; return ``(new_run_id, path)``."""
    new_run_id, qfile = _launch_next_brief(
        store, insecure_key_in_worker=insecure_key_in_worker
    )
    if new_run_id is None or qfile is None:
        return None
    return new_run_id, qfile


def _is_running(run_dir: Path) -> bool:
    status = _authoritative_status(run_dir)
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


# ---------------------------------------------------------------------------
# best-of-N group winner pointer (slice 4)
# ---------------------------------------------------------------------------


def _safe_group_id(group_id: object) -> str | None:
    """Return a filesystem-safe group id, or None when invalid.

    Group ids name ``<runs_dir>/groups/<group_id>.json``, so anything that
    could escape the groups dir (separators, ``..``) is rejected.
    """
    if not isinstance(group_id, str):
        return None
    gid = group_id.strip()
    if not gid or gid in (".", ".."):
        return None
    if "/" in gid or "\\" in gid or "\x00" in gid:
        return None
    if gid.startswith("."):
        return None
    return gid


def _run_group(store: RunStore, run_dir: Path, status: dict | None = None) -> str | None:
    """The group a run belongs to: status.json first (runs carry it), then brief."""
    if not isinstance(status, dict):
        status = _authoritative_status(run_dir)
    if isinstance(status, dict) and "group" in status:
        gid = _safe_group_id(status.get("group"))
        if gid:
            return gid
    brief = read_json(run_dir / "brief.json")
    if isinstance(brief, dict):
        return _safe_group_id(brief.get("group"))
    return None


def _queue_group(store: RunStore, run_id: str) -> str | None:
    """Group id declared by the queue item a run came from (if any)."""
    qfile = _queue_item(store, run_id)
    if qfile is None:
        return None
    data = read_json(qfile)
    if not isinstance(data, dict):
        return None
    return _safe_group_id(data.get("group"))


def _group_for_run(store: RunStore, run_dir: Path, status: dict | None = None) -> str | None:
    """Resolve a run's group: status.json/brief first, then its queue item.

    status.json is what the run was launched with (a run launched from a
    grouped queue item carries ``group``).  A synthetic/older run dir without
    the field still resolves through its queue association.
    """
    gid = _run_group(store, run_dir, status)
    if gid:
        return gid
    return _queue_group(store, run_dir.name)


def _backfill_run_group(store: RunStore, run_dir: Path, group_id: str) -> None:
    """Ensure a grouped run's status.json/brief.json carry its group.

    Runs launched from a grouped queue item already get ``group`` in
    status.json; older/synthetic runs may only carry it on the queue item.
    Backfill under the per-run lock so status.json always records membership.
    """
    gid = _safe_group_id(group_id)
    if not gid:
        return
    with _best_effort_run_lock(run_dir):
        status = read_json(run_dir / "status.json")
        if isinstance(status, dict) and status.get("group") != gid:
            status["group"] = gid
            atomic_write_json(run_dir / "status.json", status)
        brief = read_json(run_dir / "brief.json")
        if isinstance(brief, dict) and brief.get("group") != gid:
            brief["group"] = gid
            atomic_write_json(run_dir / "brief.json", brief)


def _group_dir(store: RunStore) -> Path:
    return store.runs_dir / GROUPS_DIRNAME


def _group_winner_path(store: RunStore, group_id: str) -> Path:
    return _group_dir(store) / f"{group_id}.json"


def _read_group_winner(store: RunStore, group_id: str) -> dict | None:
    gid = _safe_group_id(group_id)
    if not gid:
        return None
    data = read_json(_group_winner_path(store, gid))
    return data if isinstance(data, dict) else None


def _write_group_winner(store: RunStore, group_id: str, run_id: str) -> Path:
    """Write the immutable winner pointer for a group (first pass wins)."""
    gid = _safe_group_id(group_id)
    if not gid:
        raise ValueError("invalid group id")
    gdir = _group_dir(store)
    gdir.mkdir(parents=True, exist_ok=True)
    path = _group_winner_path(store, gid)
    payload = {
        "group": gid,
        "winner_run_id": run_id,
        "sealed": "pass",
        "ts": round(_now(), 3),
    }
    atomic_write_json(path, payload)
    return path


def _group_members(store: RunStore, group_id: str) -> list[str]:
    """All run ids in a group (terminal or not), sorted deterministically."""
    gid = _safe_group_id(group_id)
    if not gid:
        return []
    out: list[str] = []
    for run_dir in _iter_run_dirs(store):
        status = _authoritative_status(run_dir)
        if _group_for_run(store, run_dir, status) == gid:
            out.append(run_dir.name)
    return sorted(out)


def _group_all_terminal(store: RunStore, group_id: str) -> bool:
    """True when every run in the group is terminal (done/failed).

    A group with no discoverable runs is *not* considered terminal: there is
    nothing to declare failed.
    """
    members = _group_members(store, group_id)
    if not members:
        return False
    for run_id in members:
        status = _authoritative_status(store.run_dir(run_id))
        if not isinstance(status, dict) or status.get("state") not in ("done", "failed"):
            return False
    return True


def _group_failed_card_exists(
    store: RunStore, inbox_dir: Path, group_id: str
) -> bool:
    """Idempotency guard: one ``group_failed`` card per group, never doubled.

    Cards stay on the strict S1-S3 field set (no ``group`` key), so membership
    is resolved through the card's run: its status/brief group or its queue
    item.
    """
    wanted = _safe_group_id(group_id)
    if not wanted:
        return False
    if not inbox_dir.is_dir():
        return False
    for path in inbox_dir.iterdir():
        if not path.is_file() or path.is_symlink() or path.suffix != ".json":
            continue
        card = read_json(path)
        if not isinstance(card, dict) or card.get("kind") != GROUP_FAILED_KIND:
            continue
        rid = card.get("run_id")
        if not isinstance(rid, str) or not rid:
            continue
        if _group_for_run(store, store.run_dir(rid)) == wanted:
            return True
    return False


def _card_exists_for_run(inbox_dir: Path, run_id: str) -> bool:
    path = inbox_dir / f"{run_id}.json"
    return path.is_file() and not path.is_symlink()


def _group_snapshot(
    store: RunStore, group_id: str
) -> tuple[dict[str, str | None], list[tuple[Path, dict, dict, bool]]]:
    """One scan: member states at snapshot time + terminal pending members.

    ``states`` maps every discoverable group member (terminal or not) to the
    state read in this single pass.  ``pending`` is the same
    ``(run_dir, status, event, reconciled)`` list as before for terminal
    members whose event has not been acked.  The ``all_terminal`` verdict is
    derived from THIS snapshot (never re-read live later), so a peer that
    finishes while an earlier member's sealed check runs cannot turn this
    pass into a premature ``group_failed`` — it stays pending for the next
    pass, where it can still become the winner (issue #59).
    """
    states: dict[str, str | None] = {}
    out: list[tuple[Path, dict, dict, bool]] = []
    for run_dir in _iter_run_dirs(store):
        status = _authoritative_status(run_dir)
        if not isinstance(status, dict):
            continue
        if _group_for_run(store, run_dir, status) != group_id:
            continue
        states[run_dir.name] = status.get("state")
        if status.get("state") not in ("done", "failed"):
            continue
        if read_state(run_dir).get("acked_id"):
            continue
        terminals = _terminal_events(run_dir / "events.jsonl")
        reconciled = False
        if not _has_terminal_event(terminals, run_dir.name, status):
            # Same reconciliation as _drain_run: status.json is truth, so a
            # missing/corrupt journal gets one synthesized terminal event.
            with _best_effort_run_lock(run_dir):
                terminals = _terminal_events(run_dir / "events.jsonl")
                if not _has_terminal_event(terminals, run_dir.name, status):
                    prior_acked = read_state(run_dir).get("acked_id")
                    event = _synthesize_terminal_event(
                        store, run_dir.name, status, prior_acked_id=prior_acked
                    )
                    _append_event_line(run_dir / "events.jsonl", event)
                    terminals = [event]
                    reconciled = True
        if not terminals:
            continue
        out.append((run_dir, status, terminals[0], reconciled))
    return states, out


def _group_pending_run_dirs(
    store: RunStore, group_id: str
) -> list[tuple[Path, dict, dict, bool]]:
    """Terminal, not-yet-acked member run dirs of a group, sorted by run id.

    Returns ``(run_dir, status, event, reconciled)`` for each member whose
    terminal event has not been acked yet.  A grouped run with a missing or
    corrupt journal gets one synthesized terminal event (status is truth),
    exactly like the S1 reconcile path.
    """
    return _group_snapshot(store, group_id)[1]


def _group_sealed_spec_for_run(
    store: RunStore, run_id: str, brief: dict
) -> tuple[dict | None, Path | None]:
    """Find the sealed_checks spec and its queue file association for a run.

    A spec may live on the run's own brief (a full queue brief carrying
    sealed_checks, or a restart that inherited the original association) or in
    a bare queue item matched by ``run_id``/``key``.
    """
    if isinstance(brief, dict) and isinstance(brief.get("sealed_checks"), dict):
        raw_source = brief.get("sealed_source_queue")
        qfile: Path | None = None
        if isinstance(raw_source, str) and raw_source:
            candidate = Path(raw_source)
            if candidate.is_file() and not candidate.is_symlink():
                qfile = candidate
        return brief["sealed_checks"], qfile
    qfile = _queue_association(store, run_id, brief)
    if qfile is None:
        return None, None
    raw = read_json(qfile)
    if not isinstance(raw, dict) or not isinstance(raw.get("sealed_checks"), dict):
        return None, None
    return raw["sealed_checks"], qfile


def _consume_settled_group_sealed_items(store: RunStore, group_id: str) -> None:
    """Delete sealed queue associations after their member's verdict is durable.

    Called at the END of a group settlement (winner file + every member card
    and supervisor-state already written) and again on a no-pending pass so a
    crash between the last state write and cleanup cannot strand an item.
    """
    members = _group_members(store, group_id)
    if not members:
        return
    member_set = set(members)
    keys = {}
    for mid in members:
        brief = read_json(store.run_dir(mid) / "brief.json")
        if isinstance(brief, dict) and isinstance(brief.get("key"), str):
            keys.setdefault(brief["key"], []).append(mid)
    for qfile in _queue_files(store):
        data = read_json(qfile)
        if not isinstance(data, dict) or _is_launchable_brief(data):
            continue
        if not isinstance(data.get("sealed_checks"), dict):
            continue
        matched: list[str] = []
        rid = data.get("run_id")
        if isinstance(rid, str) and rid in member_set:
            matched.append(rid)
        elif rid is None and isinstance(data.get("key"), str):
            matched.extend(keys.get(data["key"], []))
        if not matched:
            continue
        if any(
            read_state(store.run_dir(mid)).get("acked_id") for mid in matched
        ):
            _consume_queue_file(qfile)


def _group_ack(
    run_dir: Path,
    inbox_dir: Path,
    event: dict,
    *,
    kind: str | None,
    reason: str | None,
    action: str,
    actions: list[str],
    retry_count: int,
    restart_used: bool,
    diffstat: str,
    paths: dict,
    verdict: str,
    check_rc: int | None,
    group_id: str,
    reconciled: bool = False,
    event_id: str | None = None,
) -> dict:
    """Write one group member's state (+ card) and return its duty result."""
    eid = event_id if event_id is not None else str(event.get("id"))
    card: str | None = None
    if kind is not None:
        card = str(
            _write_card(
                inbox_dir,
                run_dir.name,
                event,
                reason,
                actions,
                retry_count,
                diffstat,
                paths,
                _next_command(run_dir.name, run_dir.parent),
                kind=kind,
            )
        )
    write_state(
        run_dir,
        {
            "acked_id": eid,
            "actions": actions,
            "retry_count": retry_count,
            "restart_used": restart_used,
            "next_started": False,
        },
    )
    out = {
        "run_id": run_dir.name,
        "event_id": eid,
        "action": action,
        "actions": actions,
        "next_run_id": None,
        "verdict": verdict,
        "reason": reason,
        "exit_code": check_rc,
        "group": group_id,
        "reconciled": bool(reconciled),
    }
    if card is not None:
        out["card"] = card
    return out


def _settle_group(
    store: RunStore,
    inbox_dir: Path,
    group_id: str,
) -> list[dict]:
    """Settle one best-of-N group and return one duty result per run acked.

    Deterministic, flock-protected rules (slice 4):
      1. Run sealed checks for every grouped ``done`` member that has a
         sealed_checks spec.
      2. The first member (sorted run id, with the winner file kept immutable
         across passes) whose sealed check passed becomes the winner:
         ``<runs_dir>/groups/<group>.json`` + a ``group_winner`` card.
      3. Every other grouped member gets a ``group_loser`` card (reason
         ``superseded``) once a winner exists; losers never chain-next.
      4. If every member is terminal and none passed, write one
         ``group_failed`` card and no winner file.
      5. When a peer is still running and no winner exists, a member that
         cannot win is acked quietly so a later pass can still pick a winner.
    """
    member_states, pending = _group_snapshot(store, group_id)
    if not pending:
        # A prior pass may have been SIGKILLed after writing state/cards but
        # before deleting the sealed associations.  Cleanup is idempotent and
        # only touches items whose member already has a durable ack.
        _consume_settled_group_sealed_items(store, group_id)
        return []
    for run_dir, _status, _event, _reconciled in pending:
        _backfill_run_group(store, run_dir, group_id)

    # Phase 1: sealed checks for all grouped done members (verdicts first, so
    # winner selection and the all-fail verdict see every member).
    sealed: dict[str, tuple[dict | None, Path | None]] = {}
    passed: dict[str, bool] = {}
    check_rc: dict[str, int | None] = {}
    check_reason: dict[str, str] = {}
    for run_dir, status, _event, _reconciled in pending:
        run_id = run_dir.name
        brief = read_json(run_dir / "brief.json") or {}
        if not isinstance(brief, dict):
            brief = {}
        spec, qfile = _group_sealed_spec_for_run(store, run_id, brief)
        sealed[run_id] = (spec, qfile)
        passed[run_id] = False
        check_rc[run_id] = None
        check_reason[run_id] = ""
        if status.get("state") == "done" and spec is not None:
            ok, why, rc = _run_sealed_check(store, run_dir, spec)
            passed[run_id] = bool(ok)
            check_rc[run_id] = rc
            check_reason[run_id] = why or ""
    # Deliberately NO queue deletion here: the winner file, all member cards
    # and all supervisor states must be durable first (issue #64).  Deleting
    # the sealed items here made a crash before winner selection look like
    # every check had failed on rerun.

    # Phase 2: pick the winner.  An existing winner file is immutable.
    winner = _read_group_winner(store, group_id)
    winner_id: str | None = None
    if isinstance(winner, dict) and isinstance(winner.get("winner_run_id"), str):
        winner_id = winner["winner_run_id"]
    if winner_id is None:
        for run_dir, _status, _event, _reconciled in pending:
            if passed.get(run_dir.name):
                winner_id = run_dir.name
                _write_group_winner(store, group_id, winner_id)
                break

    # Snapshot-consistent: every group member was terminal in THIS pass's
    # single scan.  A peer that turns terminal during phase-1 sealed checks is
    # deliberately not counted — it stays pending for the next pass, so it can
    # still win instead of colliding with an early group_failed card.
    all_terminal = bool(member_states) and all(
        state in ("done", "failed") for state in member_states.values()
    )
    group_failed_emitted = _group_failed_card_exists(store, inbox_dir, group_id)
    results: list[dict] = []

    # Phase 3: per-member cards + supervisor-state.
    for run_dir, status, event, was_reconciled in pending:
        run_id = run_dir.name
        state = read_state(run_dir)
        retry_count = int(state.get("retry_count") or 0)
        restart_used = bool(state.get("restart_used"))
        diffstat = status.get("diffstat")
        if not isinstance(diffstat, str):
            diffstat = (
                event.get("diffstat")
                if isinstance(event.get("diffstat"), str)
                else ""
            )
        paths = _paths_for(run_dir, event, status)
        spec, _qfile = sealed[run_id]
        actions = [ACTION_SEALED_CHECK] if spec is not None else []
        common = dict(
            inbox_dir=inbox_dir,
            event=event,
            actions=actions,
            retry_count=retry_count,
            restart_used=restart_used,
            diffstat=diffstat,
            paths=paths,
            verdict="pass" if passed.get(run_id) else "fail",
            check_rc=check_rc.get(run_id),
            group_id=group_id,
            reconciled=was_reconciled,
        )

        if winner_id is not None:
            if winner_id == run_id:
                actions.append(ACTION_GROUP_WINNER)
                results.append(
                    _group_ack(
                        run_dir, kind=GROUP_WINNER_KIND, reason=None,
                        action=ACTION_GROUP_WINNER, **common,
                    )
                )
            else:
                actions.append(ACTION_GROUP_LOSER)
                results.append(
                    _group_ack(
                        run_dir, kind=GROUP_LOSER_KIND,
                        reason=GROUP_SUPERSEDED_REASON,
                        action=ACTION_GROUP_LOSER, **common,
                    )
                )
            continue

        if all_terminal:
            actions.append(ACTION_GROUP_FAILED)
            failed_reason = check_reason.get(run_id) or GROUP_FAILED_REASON
            if group_failed_emitted:
                # One group_failed card per group, never doubled.
                results.append(
                    _group_ack(
                        run_dir, kind=None, reason=failed_reason,
                        action=ACTION_GROUP_FAILED, **common,
                    )
                )
                continue
            group_failed_emitted = True
            results.append(
                _group_ack(
                    run_dir, kind=GROUP_FAILED_KIND, reason=failed_reason,
                    action=ACTION_GROUP_FAILED, **common,
                )
            )
            continue

        # Group not settled: a still-running peer may yet pass.  Ack quietly.
        results.append(
            _group_ack(
                run_dir, kind=None, reason=None, action="ack", **common,
            )
        )

    # Retroactive losers: when a winner is chosen in a later pass, any grouped
    # member acked earlier without a card (its peer was still running) is now
    # definitively superseded.  Emit its one group_loser card, idempotently.
    if winner_id is not None:
        for run_id in _group_members(store, group_id):
            if run_id == winner_id or _card_exists_for_run(inbox_dir, run_id):
                continue
            run_dir = store.run_dir(run_id)
            status = _authoritative_status(run_dir)
            if not isinstance(status, dict) or status.get("state") not in (
                "done",
                "failed",
            ):
                continue
            state = read_state(run_dir)
            if not state.get("acked_id"):
                continue
            terminals = _terminal_events(run_dir / "events.jsonl")
            if not terminals:
                continue
            event = terminals[0]
            diffstat = status.get("diffstat")
            if not isinstance(diffstat, str):
                diffstat = (
                    event.get("diffstat")
                    if isinstance(event.get("diffstat"), str)
                    else ""
                )
            actions = list(state.get("actions") or []) + [ACTION_GROUP_LOSER]
            results.append(
                _group_ack(
                    run_dir,
                    inbox_dir,
                    event,
                    kind=GROUP_LOSER_KIND,
                    reason=GROUP_SUPERSEDED_REASON,
                    action=ACTION_GROUP_LOSER,
                    actions=actions,
                    retry_count=int(state.get("retry_count") or 0),
                    restart_used=bool(state.get("restart_used")),
                    diffstat=diffstat,
                    paths=_paths_for(run_dir, event, status),
                    verdict="fail",
                    check_rc=None,
                    group_id=group_id,
                    event_id=state.get("acked_id"),
                )
            )

    # Phase 4: winner + cards + states are all durable; now it is safe to
    # delete the sealed queue items.  A crash before here leaves the items in
    # place so the next pass can reproduce the same verdict/winner.
    _consume_settled_group_sealed_items(store, group_id)
    return results


def _group_ids_in_run(store: RunStore) -> list[str]:
    """Group ids present among this runs dir's run dirs, sorted."""
    gids: set[str] = set()
    for run_dir in _iter_run_dirs(store):
        gid = _group_for_run(store, run_dir)
        if gid:
            gids.add(gid)
    return sorted(gids)


def _quota_type_token(value: str) -> bool:
    """True when an error type/code/class name denotes a quota failure."""
    norm = re.sub(r"[^a-z0-9]", "", value.lower())
    if not norm:
        return False
    tokens = (
        "ratelimit",
        "toomanyrequests",
        "insufficientquota",
        "quotaexceeded",
        "resourceexhausted",
        "throttl",
        "creditbalance",
        "insufficientcredit",
        "outofcredits",
        "billinghardlimit",
    )
    return any(token in norm for token in tokens)


def _quota_from_text(text: str, depth: int = 0) -> bool:
    if not isinstance(text, str) or not text:
        return False
    if _QUOTA_ERROR_RE.search(text) or _QUOTA_HTTP_STATUS_RE.search(text):
        return True
    for match in re.finditer(r"\b[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)\b", text):
        if _quota_type_token(match.group(0)):
            return True
    # A provider detail may embed the structured JSON error object verbatim.
    if depth < 3 and "{" in text and "}" in text:
        start = text.find("{")
        end = text.rfind("}")
        if end > start:
            try:
                parsed = json.loads(text[start : end + 1])
            except (TypeError, ValueError, RecursionError):
                pass
            else:
                if _quota_from_structured(parsed, depth + 1):
                    return True
    return False


def _quota_from_structured(value: object, depth: int = 0) -> bool:
    """Walk structured status/error fields for HTTP quota signals."""
    if depth > 8:
        return False
    status_keys = {
        "status_code",
        "http_status",
        "http_status_code",
        "status",
        "code",
        "error_code",
    }
    type_keys = {"type", "error_type", "name", "exception", "class", "code", "error_code"}
    text_keys = {"detail", "message", "error", "reason", "description", "title", "text"}
    if isinstance(value, dict):
        for key, item in value.items():
            lk = str(key).lower().replace("-", "_")
            if lk in status_keys:
                if isinstance(item, int) and not isinstance(item, bool) and item in (429, 402):
                    return True
                if isinstance(item, str):
                    token = item.strip()
                    if token in ("429", "402"):
                        return True
                    if _quota_type_token(token):
                        return True
            if lk in type_keys and isinstance(item, str) and _quota_type_token(item):
                return True
            if isinstance(item, (dict, list)):
                if _quota_from_structured(item, depth + 1):
                    return True
            elif isinstance(item, str) and lk in text_keys:
                if _quota_from_text(item, depth + 1):
                    return True
        return False
    if isinstance(value, list):
        return any(_quota_from_structured(item, depth + 1) for item in value)
    return False


def _is_quota_error(status: dict, event: dict | None = None) -> bool:
    """True when the run's recorded error indicates quota/rate limiting.

    Structured fields (``status_code``/``http_status``/``type``/``code`` and
    embedded JSON error bodies) are authoritative.  A bare ``429`` inside free
    text is not matched unless it is tied to an HTTP-status expression, and
    explicit quota phrases such as ``credit balance is too low`` are honoured.
    Only in-memory status/event fields are inspected; free text is never copied
    to a terminal event or escalation card.
    """
    for record in (status, event or {}):
        if not isinstance(record, dict):
            continue
        if _quota_from_structured(record):
            return True
        for key in ("detail", "error", "message"):
            value = record.get(key)
            if isinstance(value, str) and _quota_from_text(value):
                return True
    return False


def _intent_state(
    actions: list[str],
    retry_count: int,
    restart_used: bool,
    intent: dict,
) -> dict:
    """Build the pre-ack supervisor state carrying an in-flight queue intent."""
    return {
        "acked_id": None,
        "actions": list(actions),
        "retry_count": int(retry_count or 0),
        "restart_used": bool(restart_used),
        "next_started": False,
        "next_intent": intent,
    }


def _run_brief_key(store: RunStore, run_id: str) -> str | None:
    brief = read_json(store.run_dir(run_id) / "brief.json")
    key = brief.get("key") if isinstance(brief, dict) else None
    return key if isinstance(key, str) and key else None


def _unique_queue_entries(entries: list[object]) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("path")
        digest = entry.get("sha256")
        if not isinstance(raw, str) or not raw or not isinstance(digest, str) or not digest:
            continue
        key = (raw, digest)
        if key in seen:
            continue
        seen.add(key)
        out.append({"path": raw, "sha256": digest})
    return out


def _intent_consume_entries(intent: dict) -> list[dict]:
    """Return all hash-bound queue deletions recorded by an intent.

    Deletion requires the recorded content hash.  This is deliberately not a
    path-only list: a manager may replace 001.json with a new task while the
    supervisor is dead, and recovery must leave that new file alone (issue #74).
    """
    entries: list[object] = []
    if isinstance(intent.get("next_queue"), str) and intent.get("next_queue"):
        entries.append(
            {
                "path": intent.get("next_queue"),
                "sha256": intent.get("next_queue_hash"),
            }
        )
    if isinstance(intent.get("sealed_queue"), str) and intent.get("sealed_queue"):
        entries.append(
            {
                "path": intent.get("sealed_queue"),
                "sha256": intent.get("sealed_queue_hash"),
            }
        )
    raw = intent.get("consume_queues")
    if isinstance(raw, list):
        entries.extend(raw)
    return _unique_queue_entries(entries)


def _consume_intent_queues(intent: dict) -> None:
    """Delete only queue files whose content still matches the intent hash."""
    for entry in _intent_consume_entries(intent):
        _consume_queue_file(Path(entry["path"]), entry["sha256"])


def _resume_next_intent(
    store: RunStore,
    run_dir: Path,
    inbox_dir: Path,
    event: dict,
    event_id: str,
    status: dict,
    state: dict,
) -> dict:
    """Finish a queue-launch/verdict intent persisted before a SIGKILL.

    The launch itself already happened (idempotently by key) and the intent
    file is durable.  Re-emit the card if needed, now delete the queue items
    named in the intent (idempotent), and finally acknowledge the terminal
    event.  Crucially, no *following* queue item is launched on resume.
    """
    intent = state.get("next_intent")
    assert isinstance(intent, dict)
    run_id = run_dir.name
    actions = [str(a) for a in (intent.get("actions") or [])]
    retry_count = int(intent.get("retry_count") if intent.get("retry_count") is not None else state.get("retry_count") or 0)
    restart_used = bool(intent.get("restart_used", state.get("restart_used")))
    next_run_id = intent.get("next_run_id")
    if not isinstance(next_run_id, str) or not next_run_id:
        next_run_id = None

    diffstat = status.get("diffstat")
    if not isinstance(diffstat, str):
        diffstat = event.get("diffstat") if isinstance(event.get("diffstat"), str) else ""
    paths = _paths_for(run_dir, event, status)
    recommended_next = _next_command(run_id, store.runs_dir)

    card_path: str | None = None
    if intent.get("card_needed"):
        card_path = str(
            _write_card(
                inbox_dir,
                run_id,
                event,
                intent.get("reason"),
                actions,
                retry_count,
                diffstat,
                paths,
                recommended_next,
                kind=intent.get("card_kind"),
            )
        )

    # The card + intent are durable; deleting the queue items is now safe and
    # idempotent.  Each deletion is bound to the content hash captured in the
    # intent; a same-named replacement file is left as a new item (issue #74).
    _consume_intent_queues(intent)

    write_state(
        run_dir,
        {
            "acked_id": event_id,
            "actions": actions,
            "retry_count": retry_count,
            "restart_used": restart_used,
            "next_started": bool(next_run_id),
        },
    )
    result: dict = {
        "run_id": run_id,
        "event_id": event_id,
        "action": intent.get("result_action")
        or (ACTION_LAUNCH_NEXT if next_run_id else "ack"),
        "actions": actions,
        "next_run_id": next_run_id,
    }
    if card_path is not None:
        result["card"] = card_path
    if intent.get("verdict") is not None:
        result["verdict"] = intent.get("verdict")
    if "reason" in intent:
        result["reason"] = intent.get("reason")
    if "exit_code" in intent:
        result["exit_code"] = intent.get("exit_code")
    launch_errors = intent.get("launch_errors")
    if isinstance(launch_errors, list) and launch_errors:
        result["errors"] = [str(e) for e in launch_errors]
    return result


def _drain_run(
    store: RunStore,
    run_dir: Path,
    inbox_dir: Path,
    *,
    key_handoff_refused: bool = False,
    key_handoff_accepted: bool = False,
    insecure_key_in_worker: bool = False,
) -> dict | None:
    run_id = run_dir.name

    # The immutable terminal fact wins over advisory status.json.
    status = _authoritative_status(run_dir)
    if not isinstance(status, dict):
        return None
    if _group_for_run(store, run_dir, status):
        # Grouped best-of-N runs are settled together by the group sweep in
        # supervise_once (all sealed checks first, then winner/losers).
        # Ungrouped runs continue below byte-for-byte as S1-S3.
        return None
    run_state = status.get("state") if isinstance(status, dict) else None
    terminals = _terminal_events(run_dir / "events.jsonl")
    if run_state in ("done", "failed") and not _has_terminal_event(
        terminals, run_id, status
    ):
        # Reconcile a missed terminal event: events.jsonl missing, corrupt, or
        # truncated.  Synthesize one from status.json and drain it by the same
        # S1 rules.  The caller holds the supervisor flock; the per-run lock
        # is best-effort (a worker hook may still hold it — never block).
        with _best_effort_run_lock(run_dir):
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
    event = terminals[0]
    event_id = str(event.get("id"))

    state = read_state(run_dir)
    persisted_refusal = bool(state.get("key_handoff_refused"))
    effective_key_refusal = bool(
        key_handoff_refused or (persisted_refusal and not key_handoff_accepted)
    )
    clear_refusal_on_success = bool(key_handoff_accepted and persisted_refusal)

    def _save(_run_dir: Path, fields: dict) -> None:
        out = dict(fields)
        if effective_key_refusal:
            out["key_handoff_refused"] = True
        elif key_handoff_accepted:
            out["key_handoff_refused"] = False
        write_state(run_dir, out)

    if state.get("acked_id"):
        return None
    if run_state not in ("done", "failed"):
        return None
    # Resume a persisted intent BEFORE consulting queue heads or rerunning a
    # sealed check.  This is the kill -9 recovery path for issue #64.
    pending_intent = state.get("next_intent")
    if run_state == "done" and isinstance(pending_intent, dict):
        # A run has at most one terminal event, and a final ack clears the
        # intent.  Matching on the intent itself (rather than requiring the
        # original event id to survive) also recovers if the journal was
        # reconciled after the crash.
        return _resume_next_intent(
            store, run_dir, inbox_dir, event, event_id, status, state
        )
    if state.get("next_started"):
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
    recommended_next = _next_command(run_id, store.runs_dir)

    actions: list[str] = []
    card_path: str | None = None
    next_run_id: str | None = None

    if run_state == "done":
        sealed_spec, qfile = _sealed_for_run(store, run_id, brief)
        # Queue items bound to this run by run_id/key are check/self items,
        # never launchable next briefs (issue #74).  Capture their hashes now
        # so a replacement later cannot be deleted by this drain's intent.
        assoc_items = _run_association_queue_items(store, run_id, brief)
        assoc_entries = _unique_queue_entries([_queue_entry(p) for p in assoc_items])
        launch_errors: list[str] = []
        if sealed_spec is not None:
            actions.append(ACTION_SEALED_CHECK)
            sealed_digest = _queue_content_sha256(qfile) if qfile is not None else None
            if qfile is not None and sealed_digest:
                assoc_entries = _unique_queue_entries(
                    assoc_entries + [_queue_entry(qfile, sealed_digest)]
                )
            passed, check_reason, check_rc = _run_sealed_check(
                store, run_dir, sealed_spec
            )
            card_reason = check_reason or SEALED_CHECK_FAILED_REASON
            next_qfile: Path | None = None
            launch_meta: dict = {}
            if passed:
                # Launch the next brief without consuming it yet.  The launch
                # is idempotent via the brief key (deterministic for keyless
                # items); the intent below is written before either queue item
                # is unlinked, so a rerun never chains a following item.
                excluded = set(assoc_items)
                if qfile is not None:
                    excluded.add(qfile)
                try:
                    next_run_id, next_qfile = _launch_next_brief(
                        store,
                        exclude=excluded,
                        current_run_id=run_id,
                        errors=launch_errors,
                        consume=False,
                        meta=launch_meta,
                        launch_blocked_reason=(
                            KEY_HANDOFF_REFUSED_REASON
                            if effective_key_refusal
                            else None
                        ),
                        insecure_key_in_worker=bool(insecure_key_in_worker),
                    )
                except Exception as e:  # noqa: BLE001 - verdict must survive
                    launch_errors.append(f"chain: {type(e).__name__}")
                    next_run_id = None
                    next_qfile = None
                if next_run_id:
                    actions.append(ACTION_LAUNCH_NEXT)
                verdict_kind = SEALED_PASS_KIND
                verdict_reason = None
            else:
                verdict_kind = SEALED_FAIL_KIND
                verdict_reason = card_reason
            launch_refused = launch_meta.get("launch_refused")
            if launch_refused:
                actions.append(ACTION_ESCALATE)
                verdict_reason = launch_refused
            verdict = "pass" if passed else "fail"
            result_action = (
                ACTION_LAUNCH_NEXT if next_run_id else ACTION_SEALED_CHECK
            )
            consume_entries = _unique_queue_entries(
                assoc_entries
                + list(launch_meta.get("stale_queues") or [])
                + list(launch_meta.get("self_queues") or [])
            )
            intent = {
                "event_id": event_id,
                "result_action": result_action,
                "actions": list(actions),
                "next_run_id": next_run_id,
                "next_key": _run_brief_key(store, next_run_id) if next_run_id else None,
                "next_queue": str(next_qfile.resolve()) if next_qfile is not None else None,
                "next_queue_hash": launch_meta.get("queue_hash") if next_qfile is not None else None,
                "sealed_queue": str(qfile.resolve()) if qfile is not None else None,
                "sealed_queue_hash": sealed_digest if qfile is not None else None,
                "consume_queues": consume_entries,
                "card_needed": True,
                "card_kind": verdict_kind,
                "reason": verdict_reason,
                "verdict": verdict,
                "exit_code": check_rc,
                "retry_count": retry_count,
                "restart_used": restart_used,
                "launch_errors": list(launch_errors),
            }
            # 1) durable hash-bound intent, 2) durable verdict card, 3) only
            # then delete matching queue items, 4) finally ack the event.
            _save(
                run_dir,
                _intent_state(actions, retry_count, restart_used, intent),
            )
            if launch_refused:
                card_path = str(
                    _write_refusal_card(
                        inbox_dir,
                        run_id,
                        event,
                        verdict_reason,
                        actions,
                        retry_count,
                        diffstat,
                        paths,
                        recommended_next,
                        kind=verdict_kind,
                    )
                )
            else:
                card_path = str(
                    _write_card(
                        inbox_dir,
                        run_id,
                        event,
                        verdict_reason,
                        actions,
                        retry_count,
                        diffstat,
                        paths,
                        recommended_next,
                        kind=verdict_kind,
                    )
                )
            if launch_refused:
                # Keep the terminal event unacked and the queued item intact:
                # an operator who opts in can then continue the chain, while
                # the sealed verdict itself is already durable and cached.
                _save(
                    run_dir,
                    {
                        "acked_id": None,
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
                    "verdict": verdict,
                    "reason": verdict_reason,
                    "exit_code": check_rc,
                }
            _consume_intent_queues(intent)
            _save(
                run_dir,
                {
                    "acked_id": event_id,
                    "actions": actions,
                    "retry_count": retry_count,
                    "restart_used": restart_used,
                    "next_started": bool(next_run_id),
                },
            )
            result = {
                "run_id": run_id,
                "event_id": event_id,
                "action": result_action,
                "actions": actions,
                "next_run_id": next_run_id,
                "card": card_path,
                "verdict": verdict,
                "reason": verdict_reason,
                "exit_code": check_rc,
            }
            if launch_errors:
                result["errors"] = list(launch_errors)
            if clear_refusal_on_success:
                _remove_refusal_card(inbox_dir, run_id)
            return result

        # Plain done run (restart runs included: a retry that succeeds is a
        # done run and must keep the chain moving — issue #59).
        next_qfile = None
        launch_meta = {}
        excluded = set(assoc_items)
        try:
            next_run_id, next_qfile = _launch_next_brief(
                store,
                exclude=excluded,
                current_run_id=run_id,
                errors=launch_errors,
                consume=False,
                meta=launch_meta,
                launch_blocked_reason=(
                    KEY_HANDOFF_REFUSED_REASON if effective_key_refusal else None
                ),
                insecure_key_in_worker=bool(insecure_key_in_worker),
            )
        except Exception as e:  # noqa: BLE001 - never wedge the done run
            launch_errors.append(f"chain: {type(e).__name__}")
            next_run_id = None
            next_qfile = None
        if next_run_id:
            actions.append(ACTION_LAUNCH_NEXT)
        launch_refused = launch_meta.get("launch_refused")
        if launch_refused:
            actions.append(ACTION_ESCALATE)
            # Marker first: a kill before the card write must still prevent a
            # later keyless pass from launching a doomed continuation.
            _save(
                run_dir,
                {
                    "acked_id": None,
                    "actions": actions,
                    "retry_count": retry_count,
                    "restart_used": restart_used,
                    "next_started": False,
                },
            )
            card_path = str(
                _write_refusal_card(
                    inbox_dir,
                    run_id,
                    event,
                    launch_refused,
                    actions,
                    retry_count,
                    diffstat,
                    paths,
                    recommended_next,
                )
            )
            return {
                "run_id": run_id,
                "event_id": event_id,
                "action": ACTION_ESCALATE,
                "actions": actions,
                "card": card_path,
                "reason": launch_refused,
            }
        card_needed = bool(restart_used)
        consume_entries = _unique_queue_entries(
            assoc_entries
            + list(launch_meta.get("stale_queues") or [])
            + list(launch_meta.get("self_queues") or [])
        )
        if next_run_id or consume_entries:
            intent = {
                "event_id": event_id,
                "result_action": ACTION_LAUNCH_NEXT if next_run_id else "ack",
                "actions": list(actions),
                "next_run_id": next_run_id,
                "next_key": _run_brief_key(store, next_run_id) if next_run_id else None,
                "next_queue": str(next_qfile.resolve()) if next_qfile is not None else None,
                "next_queue_hash": launch_meta.get("queue_hash") if next_qfile is not None else None,
                "sealed_queue": None,
                "sealed_queue_hash": None,
                "consume_queues": consume_entries,
                "card_needed": card_needed,
                "card_kind": None,
                "reason": None,
                "retry_count": retry_count,
                "restart_used": restart_used,
                "launch_errors": list(launch_errors),
            }
            _save(
                run_dir,
                _intent_state(actions, retry_count, restart_used, intent),
            )
            # A restarted run that finally succeeds writes a card so the
            # chain's recovery is visible in the inbox.
            if card_needed:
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
                    )
                )
            _consume_intent_queues(intent)
            _save(
                run_dir,
                {
                    "acked_id": event_id,
                    "actions": actions,
                    "retry_count": retry_count,
                    "restart_used": restart_used,
                    "next_started": bool(next_run_id),
                },
            )
        else:
            if card_needed:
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
                    )
                )
            _save(
                run_dir,
                {
                    "acked_id": event_id,
                    "actions": actions,
                    "retry_count": retry_count,
                    "restart_used": restart_used,
                    "next_started": False,
                },
            )
        if clear_refusal_on_success:
            _remove_refusal_card(inbox_dir, run_id)
        result = {
            "run_id": run_id,
            "event_id": event_id,
            "action": ACTION_LAUNCH_NEXT if next_run_id else "ack",
            "actions": actions,
            "next_run_id": next_run_id,
        }
        if card_path:
            result["card"] = card_path
        if launch_errors:
            result["errors"] = list(launch_errors)
        return result

    quota_no_restart = reason == "model_error" and _is_quota_error(status, event)
    if effective_key_refusal and reason in INFRA_REASONS and not is_retry and not quota_no_restart:
        actions.append(ACTION_ESCALATE)
        # Do not increment retry_count/restart_used and do not ack: if the
        # operator opts in, a later supervise call can still perform the one
        # allowed retry; meanwhile the card names exactly what was refused.
        # Marker first so an interrupted pass cannot lose the refusal.
        _save(
            run_dir,
            {
                "acked_id": None,
                "actions": actions,
                "retry_count": retry_count,
                "restart_used": restart_used,
                "next_started": False,
            },
        )
        card_path = str(
            _write_refusal_card(
                inbox_dir,
                run_id,
                event,
                KEY_HANDOFF_REFUSED_REASON,
                actions,
                retry_count,
                diffstat,
                paths,
                recommended_next,
            )
        )
        return {
            "run_id": run_id,
            "event_id": event_id,
            "action": ACTION_ESCALATE,
            "actions": actions,
            "card": card_path,
            "reason": KEY_HANDOFF_REFUSED_REASON,
        }
    if reason in INFRA_REASONS and not is_retry and not quota_no_restart:
        # Retry inherits any original sealed acceptance association (issue #64)
        # so a successful retry is gated on the same check and consumes the
        # original queue item instead of stranding it.
        inherited_spec, inherited_qfile = _sealed_for_run(store, run_id, brief)
        try:
            next_run_id = _start_restart(
                store,
                brief,
                state,
                run_id=run_id,
                sealed_spec=inherited_spec,
                sealed_qfile=inherited_qfile,
                insecure_key_in_worker=bool(insecure_key_in_worker),
            )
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
            _save(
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
        _save(
            run_dir,
            {
                "acked_id": event_id,
                "actions": actions,
                "retry_count": retry_count + 1,
                "restart_used": True,
                "next_started": False,
            },
        )
        if clear_refusal_on_success:
            _remove_refusal_card(inbox_dir, run_id)
        return {
            "run_id": run_id,
            "event_id": event_id,
            "action": ACTION_RESTART,
            "actions": actions,
            "next_run_id": next_run_id,
        }

    # Non-infra failure, an infra failure after the one allowed retry, or a
    # quota/rate-limit model_error that must not be retried into a cap.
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
    _save(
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


def _drain_run_flagged(
    store: RunStore,
    run_dir: Path,
    inbox_dir: Path,
    *,
    key_handoff_refused: bool = False,
    key_handoff_accepted: bool = False,
    insecure_key_in_worker: bool = False,
) -> dict | None:
    """_drain_run + a ``reconciled`` flag when a synthesized event was drained."""
    status = _authoritative_status(run_dir)
    run_state = status.get("state") if isinstance(status, dict) else None
    terminals = _terminal_events(run_dir / "events.jsonl")
    needs_reconcile = (
        run_state in ("done", "failed")
        and not _has_terminal_event(terminals, run_dir.name, status)
    )
    res = _drain_run(
        store,
        run_dir,
        inbox_dir,
        key_handoff_refused=key_handoff_refused,
        key_handoff_accepted=key_handoff_accepted,
        insecure_key_in_worker=insecure_key_in_worker,
    )
    if res is not None:
        res["reconciled"] = bool(needs_reconcile)
    return res


def supervise_once(
    store: RunStore,
    inbox: str | Path | None = None,
    *,
    key_handoff_refused: bool = False,
    insecure_key_in_worker: bool = False,
) -> tuple[dict, int]:
    """Drain unacked terminal events under an exclusive flock.

    Returns ``(summary, exit_code)``.  Exit codes follow the manager contract:
    0 ok, 1 one or more duty actions failed, 3 environment problem (raised as
    ``EnvError`` for the CLI to format); 2 is handled by argparse usage errors.
    """
    store.ensure()
    store.cleanup_all_status_garbage()
    # A user-invoked ``supervise --once`` may carry the key in its own env.
    # Holding it is allowed only under true isolation or explicit opt-in
    # (issue #73); otherwise the credential is refused and the supervisor
    # continues keyless.  The refusal is reported in the JSON summary.
    key_present = bool(st.get_process_api_key()) or bool(
        os.environ.get("AGENTKIT_API_KEY") or os.environ.get("OPENAI_API_KEY")
    )
    key_handoff = None
    refused_handoff = bool(key_handoff_refused)
    handoff_accepted = False
    if key_present and st.key_handoff_allowed():
        if not st.get_process_api_key():
            st.set_process_api_key(
                os.environ.get("AGENTKIT_API_KEY") or os.environ.get("OPENAI_API_KEY")
            )
        key_handoff = "accepted"
        handoff_accepted = True
    elif key_present or refused_handoff:
        st.clear_process_api_key()
        refused_handoff = True
        key_handoff = "refused_no_isolation"
    st.harden_if_credentials()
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
        # Resume any complete run whose manager was SIGKILLed between the
        # atomic run-dir rename and worker spawn.  This runs before scanning
        # terminal events so a registered run is never left as a ghost that
        # later turns into a spurious crash/wall_limit card (issue #74).
        try:
            from . import runner as _runner

            _runner.resume_registered_runs(
                store,
                api_key=st.get_process_api_key(),
                insecure_key_in_worker=insecure_key_in_worker,
                key_via_supervisor=bool(
                    st.get_process_api_key() and st.key_handoff_allowed()
                ),
            )
        except Exception as e:  # noqa: BLE001 - recovery must never wedge a pass
            errors.append(f"resume: {type(e).__name__}")
        # A supervise call made right after ``run start`` can race the worker's
        # first terminal transition; wait briefly for it on a fresh runs dir.
        _await_first_terminal(store)
        # Snapshot: newly launched retry/queue runs are handled by their own
        # terminal hook or a subsequent supervise, not recursively in here.
        run_dirs = _iter_run_dirs(store)
        for run_dir in run_dirs:
            try:
                res = _drain_run_flagged(
                    store,
                    run_dir,
                    inbox_dir,
                    key_handoff_refused=refused_handoff,
                    key_handoff_accepted=handoff_accepted,
                    insecure_key_in_worker=insecure_key_in_worker,
                )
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

        # Best-of-N groups settle together: all grouped sealed checks run in
        # one deterministic sweep so the first passing member wins and every
        # other member becomes a loser (or one group_failed when none pass).
        for group_id in _group_ids_in_run(store):
            try:
                group_results = _settle_group(store, inbox_dir, group_id)
            except Exception as e:  # noqa: BLE001
                errors.append(f"group:{group_id}: {type(e).__name__}")
                continue
            for res in group_results:
                drained += 1
                if res.get("reconciled") and res.get("run_id") not in reconciled:
                    reconciled.append(str(res["run_id"]))
                results.append(res)
                for action in res.get("actions") or []:
                    if action not in actions:
                        actions.append(action)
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
    if key_handoff is not None:
        summary["key_handoff"] = key_handoff
    if handoff_accepted:
        # Not a plain in-manager holder: this pass holds a supervisor-handoff
        # credential.  Launched follow-up runs record holder_via_supervisor.
        summary["key_mode"] = "supervisor_handoff"
    if key_handoff == "refused_no_isolation":
        # Name the refusal and the explicit opt-in in the summary itself, not
        # only in the CLI post-processing wrapper.
        summary["key_handoff_reason"] = KEY_HANDOFF_REFUSED_REASON
        summary["reason"] = KEY_HANDOFF_REFUSED_REASON
    return summary, (1 if errors else 0)
