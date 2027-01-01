"""Supervisor + worker for the agentkit rebuild slice 1.

Process model
-------------
`run start` (CLI) creates the run dir + isolated git worktree under the runs
dir, then spawns a detached **worker** (this module, `--worker`) and a detached
**guardian** (`--guardian`).  The worker runs vendored mini's DefaultAgent with a
tiny subclass that only records step count/status/events.  The guardian enforces
the wall limit and detects a dead worker; status/result reads also self-heal a
run whose pid is gone so a run is never left "running".

The worker has no brakes beyond mini's own step limit: no zero-edit stall
detection, no inner acceptance, no retry.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from . import store as st
from . import supervisor as duty
from .store import (
    EnvError,
    RunStore,
    UsageError,
    append_event_raw,
    atomic_write_json,
    kill_tree,
    pid_alive,
    read_json,
    run_lock,
)

DEFAULT_STEP_LIMIT = 250
DEFAULT_WALL_MINUTES = 60.0
DEFAULT_MODEL_CLIENT = "auto"

SUBMIT_MARKER = "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
DEFAULT_DOCKER_CWD = "/testbed"
DOCKER_CONFIG = "benchmarks/swebench.yaml"
LOCAL_CONFIG = "mini.yaml"
CONTAINER_ID_FILE = "container_id"
CONTAINER_RECORD_FILE = "container.json"
SECRET_SUFFIXES = st.SECRET_ENV_SUFFIXES


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def now() -> float:
    return time.time()


def _print_redacted_exc() -> None:
    """Write the current exception traceback to stderr with credentials redacted."""
    try:
        data = traceback.format_exc()
        if data:
            sys.stderr.write(st.redact_text(data))
            sys.stderr.flush()
    except Exception:  # noqa: BLE001 - logging must never break the worker
        pass


def _exact_number(value: object) -> str | None:
    """Render a finite numeric value without rounding its stored magnitude."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    # repr() is the shortest round-tripping decimal for a float: 0.05 stays
    # "0.05" and 1/3 stays "0.3333333333333333" (never rounded to whole min).
    return repr(number)


def retry_command(repo: str, run_dir: Path, extra: str = "") -> str:
    """A directly executable shell command that re-runs the same task.

    Preserves the original run's --base, --group and exact --wall-minutes,
    plus --runs-dir when the run lives outside the effective default runs dir.
    The task itself is read from ``brief.json`` at execution time by the CLI
    (``--task-brief``), so it never bloats the one-line JSON contract, does
    not require ``jq``, and preserves trailing newlines exactly (shell command
    substitution would strip them; issue #65).
    """
    run_dir = Path(run_dir)
    brief_path = (run_dir / "brief.json").expanduser().resolve()
    cmd = (
        f"agentkit run start --repo {shlex.quote(str(repo))}"
        f" --task-brief {shlex.quote(str(brief_path))}"
    )
    data = read_json(brief_path) or {}

    base = data.get("base")
    if isinstance(base, str) and base:
        cmd += " --base " + shlex.quote(base)
    group = data.get("group")
    if isinstance(group, str) and group:
        cmd += " --group " + shlex.quote(group)
    wall_minutes = data.get("wall_minutes")
    wall_text = _exact_number(wall_minutes)
    if wall_text is None:
        # Legacy/synthetic briefs may only carry wall_limit_s; preserve the
        # value as an exact minute fraction rather than rounding it up.
        wall_limit_s = data.get("wall_limit_s")
        if isinstance(wall_limit_s, (int, float)) and not isinstance(wall_limit_s, bool):
            number = float(wall_limit_s)
            if math.isfinite(number) and number > 0:
                wall_text = _exact_number(number / 60.0)
    if wall_text is not None:
        cmd += " --wall-minutes " + shlex.quote(wall_text)
    model = data.get("model")
    if isinstance(model, str) and model:
        cmd += " --model " + shlex.quote(model)
    target_files = data.get("target_files")
    if isinstance(target_files, list) and target_files:
        cmd += " --target-files " + shlex.quote(",".join(str(x) for x in target_files))
    if isinstance(data.get("environment"), dict):
        env_json = json.dumps(data["environment"], separators=(",", ":"), sort_keys=True)
        cmd += " --environment " + shlex.quote(env_json)
    cmd += st.runs_dir_flag(run_dir.parent)
    if extra:
        cmd += " " + extra
    return cmd


def done_patch_issue(run_dir: Path | str) -> str | None:
    """Return why a claimed-done run has no usable patch.diff, else None.

    A done run is only actionable when its patch is a real non-empty regular
    file.  Empty or unreadable/corrupt content is not a done-with-patch
    outcome, and treating it as one makes ``next`` loop back to ``run result``.
    Symlinks are rejected for the same reason status.json symlinks are
    (never import another run's artifact).
    """
    path = Path(run_dir) / "patch.diff"
    info = _lstat(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        return "missing"
    if info.st_size == 0:
        return "empty"
    try:
        if info.st_size <= 1024 * 1024:
            data = path.read_bytes()
        else:
            with path.open("rb") as f:
                data = f.read(65536)
    except OSError:
        return "unreadable"
    if not data.strip():
        return "empty"
    if b"\x00" in data:
        return "corrupt"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        # A chunk cut out of a larger UTF-8 file can end mid-character; only
        # call it corrupt when the file is small enough to have been read whole.
        if info.st_size <= len(data):
            return "corrupt"
    return None


def next_for(store: RunStore, run_id: str, status: dict) -> str:
    state = status.get("state")
    suffix = st.runs_dir_flag(store.runs_dir)
    if state == "running":
        return f"agentkit run status {shlex.quote(run_id)}{suffix}"
    if state == "done":
        if done_patch_issue(store.run_dir(run_id)) is not None:
            # ``run result`` would fail for this non-transient reason; never
            # point next back at a command that just failed.  Listing is the
            # terminal actionable escape hatch.
            return f"agentkit run list{suffix}"
        return f"agentkit run result {shlex.quote(run_id)}{suffix}"
    # failed: result prints the reason + actionable retry command
    return f"agentkit run result {shlex.quote(run_id)}{suffix}"


KNOWN_REASON_ENUMS = frozenset(st.REASONS)

# Characters that must never travel raw in a one-line JSON contract: line
# separators (which Python str.splitlines() honors), C0/C1 controls, lone
# surrogates, and Unicode format/bidi controls.
_UNSAFE_ESCAPE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def sanitize_text(value: object) -> str:
    """Escape unsafe characters so a value is encodable and single-line safe."""
    text = value if isinstance(value, str) else str(value)
    if not text:
        return text
    if text.isprintable():
        return text
    out: list[str] = []
    for ch in text:
        cp = ord(ch)
        if ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif (
            cp < 0x20
            or 0x7F <= cp <= 0x9F
            or 0xD800 <= cp <= 0xDFFF
            or cp in (0x2028, 0x2029)
            or unicodedata.category(ch) in _UNSAFE_ESCAPE_CATEGORIES
        ):
            if cp <= 0xFFFF:
                out.append(f"\\u{cp:04x}")
            else:
                out.append(f"\\U{cp:08x}")
        else:
            out.append(ch)
    return "".join(out)


def sanitize_output(value: object) -> object:
    """Recursively escape unsafe text in any CLI JSON payload."""
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, dict):
        return {
            (sanitize_text(k) if isinstance(k, str) else k): sanitize_output(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_output(v) for v in value]
    return value


def _reason_original(raw: object) -> str:
    if isinstance(raw, str):
        return sanitize_text(raw)
    try:
        return sanitize_text(str(raw))
    except Exception:  # noqa: BLE001 - preserving malformed input must not fail
        return f"<unprintable {type(raw).__name__}>"


def is_contract_reason(value: object) -> bool:
    """True only for a documented reason enum (case-insensitive)."""
    if not isinstance(value, str):
        return False
    return value.strip(" \t").lower() in KNOWN_REASON_ENUMS


def normalize_reason(raw: object, *, failed: bool = False) -> tuple[str | None, str | None]:
    """Return ``(contract_reason, original_value_to_preserve_in_detail)``.

    Only the exact documented enum is accepted (case-insensitive with
    surrounding ASCII spaces/tabs trimmed).  Every other value -- including
    plain identifier-like words, punctuated non-enum values, non-strings,
    controls, and lone surrogates -- becomes ``crash`` with a sanitized copy
    of the original returned for ``detail``.
    """
    if raw is None:
        return ("crash" if failed else None), None
    if not isinstance(raw, str):
        return "crash", _reason_original(raw)
    cleaned = raw.strip(" \t")
    if not cleaned:
        return ("crash" if failed else None), None
    lowered = cleaned.lower()
    if lowered in KNOWN_REASON_ENUMS:
        return lowered, None
    return "crash", _reason_original(raw)


def _merge_reason_detail(target: dict, original: str, *, existing: object = None) -> None:
    """Place the sanitized original unknown reason in single-line ``detail``."""
    original = sanitize_text(original)
    if existing is None:
        existing = target.get("detail")
    if existing is None or existing == "":
        target["detail"] = original
        return
    if not isinstance(existing, str):
        existing = str(existing)
    existing = sanitize_text(existing)
    if original and original not in existing:
        target["detail"] = f"{existing}; original reason: {original}"
    else:
        target["detail"] = existing


def _status_path(run_dir: Path | str) -> Path:
    return Path(run_dir) / "status.json"


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def _read_status_safe(run_dir: Path | str, run_id: str | None = None) -> dict | None:
    """Read status.json only when it is a real regular file.

    Symlinks are rejected deliberately: a run copy whose status.json points at
    another run's status must never import that run's pid/state (issue #99).
    Missing, directory, special, unreadable and malformed files all read as
    ``None`` so callers take the corrupt-status recovery path.
    """
    path = _status_path(run_dir)
    try:
        st.cleanup_status_garbage(Path(run_dir))
    except Exception:  # noqa: BLE001 - cleanup must never block status reads
        pass
    info = _lstat(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        return None
    data = read_json(path)
    if not isinstance(data, dict):
        return None
    if run_id is not None:
        rid = data.get("run_id")
        if isinstance(rid, str) and rid and rid != run_id:
            return None
    return data


def _quarantine_status_path(path: Path) -> None:
    """Move an obstructing status.json directory out of the way (best effort)."""
    info = _lstat(path)
    if info is None or not stat.S_ISDIR(info.st_mode):
        return
    dest = path.with_name(f"{path.name}.corrupt-{os.getpid()}-{time.monotonic_ns()}")
    try:
        os.replace(path, dest)
    except OSError:
        pass
    else:
        try:
            st.cleanup_status_garbage(path.parent)
        except Exception:  # noqa: BLE001 - cap is best effort
            pass
        return
    try:
        shutil.rmtree(path)
    except OSError:
        pass


def _write_status_safe(run_dir: Path | str, status: dict) -> bool:
    """Publish status.json atomically, surviving a corrupt/unwritable path.

    ``os.replace`` cannot replace a directory; quarantine that directory and
    retry so terminal state remains readable via status/list.  Returns False
    instead of raising when the run directory itself is unwritable.
    """
    path = _status_path(run_dir)
    payload = st.redact_structured(status)
    payload = st.attach_artifact_secret_flags(Path(run_dir), payload)
    try:
        atomic_write_json(path, payload)
        return True
    except OSError:
        pass
    _quarantine_status_path(path)
    try:
        atomic_write_json(path, payload)
        return True
    except OSError:
        return False


def _append_event_safe(run_dir: Path | str, kind: str, reason: str | None = None) -> None:
    try:
        append_event_raw(Path(run_dir), kind, reason)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# authoritative terminal fact (slice B1 of issue #114)
# ---------------------------------------------------------------------------
# status.json is an advisory projection and events.jsonl is worker-appendable
# telemetry.  The first terminal transition published by an authoritative
# path (finalize/guardian/cancel/recovery) creates this O_EXCL record; every
# reader and later writer must prefer it.  First fact wins, never last.

TERMINAL_FACT_NAME = "terminal.json"
TERMINAL_STATES = ("done", "failed")


def _terminal_fact_path(run_dir: Path | str) -> Path:
    return Path(run_dir) / TERMINAL_FACT_NAME


def _read_terminal_fact(run_dir: Path | str, run_id: str | None = None) -> dict | None:
    """Read the immutable terminal fact, rejecting symlinks/corrupt data."""
    path = _terminal_fact_path(run_dir)
    info = _lstat(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        return None
    data = read_json(path)
    if not isinstance(data, dict):
        return None
    if data.get("kind") not in (None, "terminal"):
        return None
    if data.get("state") not in TERMINAL_STATES:
        return None
    rid = data.get("run_id")
    if run_id is not None and isinstance(rid, str) and rid and rid != run_id:
        return None
    return data


def _terminal_fact_payload(run_id: str, status: dict) -> dict:
    safe = st.redact_structured(dict(status))
    return {
        "v": 1,
        "kind": "terminal",
        "run_id": run_id,
        "state": safe.get("state"),
        "reason": safe.get("reason"),
        "ts": now(),
        "status": safe,
    }


def _publish_terminal_fact(
    run_dir: Path | str, run_id: str, status: dict
) -> tuple[dict | None, bool]:
    """Create terminal.json with O_EXCL.  Returns (winning_fact, created_now)."""
    path = _terminal_fact_path(run_dir)
    payload = _terminal_fact_payload(run_id, status)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags, 0o600)
    except FileExistsError:
        return _read_terminal_fact(run_dir, run_id), False
    except OSError:
        return None, False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload, sort_keys=True))
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
    except OSError:
        try:
            os.unlink(path)
        except OSError:
            pass
        return None, False
    return (_read_terminal_fact(run_dir, run_id) or payload), True


def _terminal_status_from_fact(fact: dict, fallback: dict | None = None) -> dict:
    """Project the immutable terminal fact over an advisory status snapshot."""
    out: dict = {}
    if isinstance(fallback, dict):
        out.update(fallback)
    snap = fact.get("status")
    if isinstance(snap, dict):
        out.update(snap)
    out["run_id"] = fact.get("run_id") or out.get("run_id")
    out["state"] = fact.get("state")
    out["reason"] = fact.get("reason")
    for key in ("started_at", "finished_at", "elapsed_s", "step", "wall_limit_s", "patch", "files", "diffstat", "detail"):
        if key in fact:
            out[key] = fact[key]
    return out


def _terminal_commit(run_dir: Path | str, run_id: str, status: dict) -> tuple[dict, bool]:
    """Publish/read first terminal fact and decide whether to write projection.

    Returns ``(winning_status, should_write_projection)``.  If another terminal
    fact was already present it wins and the status projection is left alone.
    """
    fact, created = _publish_terminal_fact(run_dir, run_id, status)
    if fact is None:
        return status, True
    if created:
        return status, True
    return _terminal_status_from_fact(fact, status), False


def _publish_terminal_transition(
    store: RunStore,
    run_id: str,
    status: dict,
    event_kind: str,
    event_reason: str | None,
) -> tuple[dict, bool]:
    """Publish the terminal fact, then the advisory status and telemetry events.

    Must be called while holding the per-run flock.  If a first terminal fact
    already exists, no projection write and no second terminal event happen.
    """
    run_dir = store.run_dir(run_id)
    status, write_projection = _terminal_commit(run_dir, run_id, status)
    if not write_projection:
        return status, False
    _write_status_safe(run_dir, status)
    try:
        duty.append_terminal_event(store, run_id, status=status, locked=True)
    except Exception:  # journal failure must never fail the run
        pass
    _append_event_safe(run_dir, event_kind, event_reason)
    return status, True


def _plausible_mtime(path: Path, *, allow_dir: bool = False) -> float | None:
    """Return a sane filesystem mtime without following symlinks.

    A symlink such as status.json -> /dev/null must never contribute the
    device node's timestamp (often epoch-ish / months old) to the wall clock
    origin; doing so produced an instant kill and ~57-year elapsed values.
    """
    info = _lstat(path)
    if info is None or stat.S_ISLNK(info.st_mode):
        return None
    if not (stat.S_ISREG(info.st_mode) or (allow_dir and stat.S_ISDIR(info.st_mode))):
        return None
    try:
        mtime = float(info.st_mtime)
    except (TypeError, ValueError, OverflowError):
        return None
    current = now()
    if not math.isfinite(mtime) or mtime <= 0 or mtime > current + 300:
        return None
    return mtime


def _plausible_start_timestamp(value: object) -> float | None:
    ts = _finite_timestamp(value)
    if ts is None or ts <= 0 or ts > now() + 300:
        return None
    # Epoch/1970-ish corruption must not be treated as a 57-year-old worker.
    if ts < 946684800.0:  # 2000-01-01
        return None
    return ts


def _bounded_start_candidate(
    value: object, *, lower_bound: float | None = None
) -> float | None:
    """Validate a start candidate against manager fact [lower_bound, now]."""
    ts = _plausible_start_timestamp(value)
    if ts is None:
        return None
    if ts > now():
        return None
    if lower_bound is not None and ts < lower_bound:
        return None
    return ts


def _plausible_start_mtime(
    path: Path,
    *,
    lower_bound: float | None = None,
    require_single_link: bool = False,
) -> float | None:
    """Return a usable mtime for start derivation, bounded by manager facts.

    Symlinks, other specials, multiply-linked status files and timestamps
    outside ``[lower_bound, now]`` are rejected rather than clamped into a
    spurious wall origin (issue #114 M3).
    """
    if require_single_link:
        info = _lstat(path)
        if info is None or stat.S_ISLNK(info.st_mode):
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            return None
    mtime = _plausible_mtime(path)
    if mtime is None:
        return None
    if mtime > now():
        return None
    if lower_bound is not None and mtime < lower_bound:
        return None
    return mtime


def _manager_run_lower_bound(
    run_dir: Path, brief: dict | None = None
) -> float | None:
    """Earliest manager-owned timestamp at which this run could have started.

    The manager writes ``created_at`` into manager-authored JSON before a
    worker exists.  We prefer that content over any file mtime because utime
    is worker-controlled; ``.agentkit-run`` marker content and then marker /
    run-dir mtimes are only fallbacks when no manager timestamp content
    survives (issue #114 M3).
    """
    run_dir = Path(run_dir)
    if brief is None:
        try:
            brief = read_json(run_dir / "brief.json")
        except OSError:
            brief = None
    created_candidates: list[float] = []
    registered: float | None = None
    if isinstance(brief, dict):
        created = _bounded_start_candidate(brief.get("created_at"))
        if created is not None:
            created_candidates.append(created)
        registered = _bounded_start_candidate(brief.get("registered_at"))
    try:
        marker = read_json(run_dir / st.MARKER)
    except OSError:
        marker = None
    if isinstance(marker, dict):
        ts = _bounded_start_candidate(marker.get("created_at"))
        if ts is not None:
            created_candidates.append(ts)
    # Real manager run ids embed their creation epoch ("r<epoch>-<hex>").
    # Keep that as an additional manager-owned creation fact so removing or
    # rewriting run-dir files cannot lower the bound; synthetic legacy ids that
    # do not carry an epoch simply skip this fallback.
    match = re.match(r"^r(\d{9,})(?:-|$)", run_dir.name)
    if match:
        epoch = _bounded_start_candidate(int(match.group(1)))
        if epoch is not None:
            created_candidates.append(epoch)
    if created_candidates:
        # Take the latest surviving creation fact: an attacker who utimes or
        # rewrites one manager-authored copy cannot lower the bound.
        return max(created_candidates)
    if registered is not None:
        return registered
    for path, allow_dir in ((run_dir / st.MARKER, False), (run_dir, True)):
        mtime = _plausible_mtime(path, allow_dir=allow_dir)
        if mtime is not None and mtime <= now():
            return mtime
    return None


def status_view(store: RunStore, run_id: str, status: dict) -> dict:
    def _safe_int(value: object, default: int = 0) -> int:
        if isinstance(value, bool):
            return default
        try:
            return int(value or 0)
        except (TypeError, ValueError, OverflowError):
            return default

    state = status.get("state", "running")
    current = now()
    started = _finite_timestamp(status.get("started_at"))
    if state == "running":
        lower = _manager_run_lower_bound(store.run_dir(run_id))
        if (
            started is None
            or started > current
            or (lower is not None and started < lower)
        ):
            worker_started = _finite_timestamp(status.get("worker_started_at"))
            if (
                worker_started is not None
                and worker_started <= current
                and (lower is None or worker_started >= lower)
            ):
                started = worker_started
            elif lower is not None:
                started = lower
            else:
                started = current
    elif started is None:
        started = current
    finished = _finite_timestamp(status.get("finished_at"))
    if state == "running" or finished is None:
        elapsed = int(max(0.0, current - started))
    else:
        elapsed = int(max(0.0, finished - started))
    raw_reason = status.get("reason")
    reason, unknown_original = normalize_reason(raw_reason, failed=(state == "failed"))
    view = {
        "run_id": run_id,
        "state": state,
        "step": _safe_int(status.get("step", 0)),
        "elapsed_s": elapsed,
        "wall_limit_s": _safe_int(status.get("wall_limit_s", 0)),
        "reason": reason,
        "next": next_for(store, run_id, status),
    }
    for flag_key in (
        "artifact_secret_detected",
        "artifact_secret_paths",
        "artifact_secret_warning",
    ):
        if flag_key in status:
            view[flag_key] = status[flag_key]
    if unknown_original is not None:
        _merge_reason_detail(view, unknown_original, existing=status.get("detail"))
    return sanitize_output(view)  # type: ignore[return-value]


def one_line(obj: dict) -> str:
    return json.dumps(sanitize_output(obj), separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# environment specs / docker container bookkeeping
# ---------------------------------------------------------------------------

def _is_secret_env_name(name: str) -> bool:
    return st.is_secret_env_name(name)


def _environment_class(environment: Any) -> str:
    if isinstance(environment, str):
        cls = environment
    elif isinstance(environment, dict):
        cls = environment.get("class") or environment.get("environment_class") or "local"
    else:
        return "local"
    cls = str(cls).strip()
    low = cls.lower()
    if low in ("", "local", "localenvironment", "minisweagent.environments.local.localenvironment"):
        return "local"
    if low in ("docker", "dockerenvironment", "minisweagent.environments.docker.dockerenvironment"):
        return "docker"
    return cls


def _is_docker_environment(environment: Any) -> bool:
    return _environment_class(environment) == "docker"


def _parse_environment_spec(value: Any) -> dict | None:
    """Parse an environment spec from a dict / JSON string / simple class token."""
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    if not isinstance(value, str):
        raise UsageError("environment must be a JSON object")
    text = value.strip()
    if not text:
        return None
    if text.startswith("@"):
        try:
            text = Path(text[1:]).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as e:
            raise UsageError(f"cannot read environment spec: {e}") from e
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except (ValueError, UnicodeError, RecursionError) as e:
            raise UsageError(f"invalid environment JSON: {e}") from e
        if not isinstance(parsed, dict):
            raise UsageError("environment JSON must be an object")
        return dict(parsed)
    # Simple key=value pairs, e.g. class=docker,image=foo,cwd=/testbed
    if "=" in text:
        out: dict[str, Any] = {}
        for item in text.split(","):
            if "=" not in item:
                raise UsageError(f"invalid environment spec item: {item!r}")
            key, val = item.split("=", 1)
            out[key.strip()] = val.strip()
        return out
    return {"class": text}


def _normalize_environment(
    environment: Any = None,
    *,
    docker_image: str | None = None,
    docker_cwd: str | None = None,
    environment_class: str | None = None,
) -> dict | None:
    """Combine explicit/env-var settings into the brief environment object.

    Local runs stay represented by ``None`` so their brief.json is unchanged.
    """
    if environment is None:
        environment = os.environ.get("AGENTKIT_ENVIRONMENT")
    spec = _parse_environment_spec(environment)
    image = docker_image or os.environ.get("AGENTKIT_DOCKER_IMAGE")
    cwd = docker_cwd or os.environ.get("AGENTKIT_DOCKER_CWD")
    env_cls = environment_class or os.environ.get("AGENTKIT_ENVIRONMENT_CLASS")

    if spec is None and (image or env_cls):
        spec = {}
    if spec is None:
        return None
    spec = dict(spec)
    if env_cls:
        spec.setdefault("class", env_cls)
    if image:
        spec["image"] = image
    if cwd:
        spec["cwd"] = cwd
    if "class" not in spec and "environment_class" in spec:
        spec["class"] = spec.pop("environment_class")
    if "class" not in spec and image:
        spec["class"] = "docker"

    cls = _environment_class(spec)
    if cls == "local":
        # Explicit local is still represented as absent: local briefs are unchanged.
        return None
    if cls != "docker":
        raise UsageError(f"unsupported environment class: {cls}")
    spec["class"] = "docker"
    image_val = spec.get("image")
    if not isinstance(image_val, str) or not image_val.strip():
        raise UsageError("docker environment requires a non-empty image")
    spec["image"] = image_val.strip()
    cwd_val = spec.get("cwd") or DEFAULT_DOCKER_CWD
    spec["cwd"] = str(cwd_val)
    return spec


def _docker_executable_from_spec(spec: dict | None) -> str:
    if isinstance(spec, dict) and spec.get("executable"):
        return str(spec["executable"])
    return (
        os.environ.get("MSWEA_DOCKER_EXECUTABLE")
        or os.environ.get("AGENTKIT_DOCKER_EXECUTABLE")
        or "docker"
    )


def _write_container_record(
    run_dir: Path, *, container_id: str, executable: str, image: str, cwd: str
) -> None:
    """Persist enough container identity for the guardian to remove it."""
    cid = str(container_id or "").strip()
    record = {
        "container_id": cid,
        "id": cid,
        "executable": executable,
        "image": image,
        "cwd": cwd,
    }
    try:
        (run_dir / CONTAINER_ID_FILE).write_text(cid, encoding="utf-8")
    except OSError:
        pass
    try:
        atomic_write_json(run_dir / CONTAINER_RECORD_FILE, record)
    except OSError:
        pass


def _read_container_record(run_dir: Path) -> tuple[str | None, str | None]:
    """Return (container_id, executable) recorded for a run, if any."""
    record = read_json(run_dir / CONTAINER_RECORD_FILE)
    if isinstance(record, dict):
        cid = record.get("container_id") or record.get("id")
        if cid:
            return str(cid), (str(record.get("executable")) if record.get("executable") else None)
    try:
        cid = (run_dir / CONTAINER_ID_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        cid = ""
    status = _read_status_safe(run_dir) or {}
    if not cid:
        cid = str(status.get("container_id") or "").strip()
    return (cid or None), None


def _remove_recorded_container(
    run_dir: Path,
    *,
    container_id: str | None = None,
    executable: str | None = None,
) -> bool:
    """Force-remove the recorded Docker container (best effort, never raises)."""
    cid, rec_exe = _read_container_record(run_dir)
    cid = str(container_id or cid or "").strip()
    if not cid:
        return False
    exe = (
        executable
        or rec_exe
        or os.environ.get("MSWEA_DOCKER_EXECUTABLE")
        or os.environ.get("AGENTKIT_DOCKER_EXECUTABLE")
        or "docker"
    )
    try:
        res = subprocess.run(
            [str(exe), "rm", "-f", cid],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        if res.returncode != 0:
            subprocess.run(
                [str(exe), "stop", cid],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return True


# ---------------------------------------------------------------------------
# status/events updates (locking)
# ---------------------------------------------------------------------------

def _update_running(store: RunStore, run_id: str, **fields) -> dict | None:
    run_dir = store.run_dir(run_id)
    with run_lock(run_dir):
        if _read_terminal_fact(run_dir, run_id) is not None:
            return None
        status = _read_status_safe(run_dir, run_id)
        if not status or status.get("state") != "running":
            return None
        status.update(st.redact_structured(dict(fields)))
        _write_status_safe(run_dir, status)
        return status


def _record_step(store: RunStore, run_id: str, step: int, started_at: float) -> None:
    run_dir = store.run_dir(run_id)
    t = now()
    with run_lock(run_dir):
        if _read_terminal_fact(run_dir, run_id) is not None:
            return
        status = _read_status_safe(run_dir, run_id)
        if status and status.get("state") == "running":
            status["step"] = int(step)
            status["last_step_at"] = t
            status["elapsed_s"] = int(max(0.0, t - started_at))
            _write_status_safe(run_dir, status)
            _append_event_safe(run_dir, "step", None)


_PENDING_HOOK_KEY: bytearray | None = None
# Legacy compatibility name; runner never pre-fills a secret pipe any more.
_PENDING_HOOK_KEY_FD: int | None = None
_PENDING_HOOK_KEY_REFUSED = False
_WORKER_KEY_STATE: dict[str, Any] | None = None
_WORKER_REAP_ENABLED = False
_WORKER_HOLDER_MODE = False


def _secret_buffer(value: Any) -> bytearray | None:
    """Copy key material into a mutable bytearray buffer."""
    if not value:
        return None
    if isinstance(value, bytearray):
        return bytearray(value)
    if isinstance(value, bytes):
        return bytearray(value)
    return bytearray(str(value).encode("utf-8"))


def _clear_model_secret(model: Any) -> None:
    """Drop and overwrite the API key held by a model object."""
    if model is None:
        return
    for attr in (
        "api_key",
        "_ak_api_key",
        "api_key_value",
        "_api_key_buf",
        "_ak_api_key_buf",
        "_proxy_env",
        "_ak_proxy_env",
    ):
        try:
            if hasattr(model, attr):
                value = getattr(model, attr, None)
                if isinstance(value, (bytearray, bytes)):
                    if isinstance(value, bytearray):
                        st.zero_secret_buffer(value)
                    elif isinstance(value, str):
                        setattr(model, attr, None)
                else:
                    setattr(model, attr, None)
                if attr in ("_api_key_buf", "_ak_api_key_buf"):
                    setattr(model, attr, None)
        except Exception:  # noqa: BLE001
            pass
    # Defensive scrub of serializable config if a future model adds one.
    try:
        cfg = getattr(model, "config", None)
        if cfg is not None and hasattr(cfg, "model_kwargs"):
            kwargs = getattr(cfg, "model_kwargs", None)
            if isinstance(kwargs, dict):
                kwargs.pop("api_key", None)
                kwargs.pop("api-key", None)
    except Exception:  # noqa: BLE001
        pass


def _stash_hook_key(api_key: Any) -> bytearray | None:
    """Hold key material in memory until the supervisor seals itself.

    Issue #112 M4: never pre-fill a secret pipe before supervisor Popen.  The
    bytes stay in this process until ``invoke_supervisor`` can write them only
    after the supervisor child signals sealed-ready.
    """
    global _PENDING_HOOK_KEY
    if api_key and _PENDING_HOOK_KEY is None:
        if isinstance(api_key, bytearray):
            _PENDING_HOOK_KEY = bytearray(api_key)
        elif isinstance(api_key, bytes):
            _PENDING_HOOK_KEY = bytearray(api_key)
        else:
            _PENDING_HOOK_KEY = bytearray(str(api_key).encode("utf-8"))
    return _PENDING_HOOK_KEY


def _release_worker_key_for_terminal() -> None:
    """Overwrite the worker's in-memory key and never restore dumpability.

    Called by ``_finalize`` immediately before the terminal status becomes
    visible.  A preloaded pipe fd may carry the credential to the supervisor
    only when the supervisor key-handoff policy allows it (issue #73); either
    way the in-process bytearray is zeroed and PR_SET_DUMPABLE stays 0.
    """
    global _WORKER_KEY_STATE, _PENDING_HOOK_KEY, _PENDING_HOOK_KEY_FD, _PENDING_HOOK_KEY_REFUSED
    state = _WORKER_KEY_STATE
    buf = st.process_api_key_bytes()
    if buf and st.key_handoff_allowed():
        _stash_hook_key(buf)
    else:
        if buf:
            # Issue #85: remember that a credential existed and was refused so
            # the detached supervisor can report/refuse keyless continuation.
            _PENDING_HOOK_KEY_REFUSED = True
        if _PENDING_HOOK_KEY is not None:
            st.zero_secret_buffer(_PENDING_HOOK_KEY)
            _PENDING_HOOK_KEY = None
        if _PENDING_HOOK_KEY_FD is not None:
            try:
                os.close(_PENDING_HOOK_KEY_FD)
            except OSError:
                pass
            _PENDING_HOOK_KEY_FD = None
    if state:
        _clear_model_secret(state.get("model"))
        env_snapshot = state.get("env_snapshot")
        if isinstance(env_snapshot, dict):
            for name in ("AGENTKIT_API_KEY", "OPENAI_API_KEY"):
                env_snapshot.pop(name, None)
        state["api_key"] = None
        state["model"] = None
        state["env_snapshot"] = None
        _WORKER_KEY_STATE = None
    for name in ("AGENTKIT_API_KEY", "OPENAI_API_KEY"):
        os.environ.pop(name, None)
    st.clear_process_api_key()
    # Issue #73: never call restore_dumpable() here.  Key bytes may remain in
    # allocator arenas and the preloaded pipe fd is still open until the
    # supervisor is spawned; dumpable=1 made both readable post-finalize.


def _reap_worker_leftovers(run_dir: Path) -> int:
    """SIGKILL all worker descendants/session leftovers before terminal publish.

    The worker marks itself a child subreaper at startup, so even a
    double-fork+setsid command survivor is reparented to the worker rather
    than init.  We kill descendants and any remaining members of the worker's
    session, then reap zombies, so no same-UID process can observe the
    post-finalize window.
    """
    _kill_active_command(run_dir)
    if not _WORKER_REAP_ENABLED or os.name != "posix":
        return 0
    me = os.getpid()
    killed = 0
    deadline = time.monotonic() + 1.0
    my_sid = None
    try:
        my_sid = os.getsid(0)
    except OSError:
        pass
    # Only scan and kill members of our own session when we are its leader
    # (manager-spawned workers use start_new_session=True).  A worker invoked
    # manually outside a new session shares its caller's session; scanning it
    # would SIGKILL the caller's whole process group on exit.  Descendants are
    # still reaped in every case via the subreaper relationship.
    scan_session = my_sid is not None and my_sid == me
    while time.monotonic() < deadline:
        targets: set[int] = set(st._descendants(me))
        if scan_session:
            try:
                for name in os.listdir("/proc"):
                    if not name.isdigit():
                        continue
                    pid = int(name)
                    if pid == me:
                        continue
                    try:
                        if os.getsid(pid) == my_sid:
                            targets.add(pid)
                    except OSError:
                        continue
            except OSError:
                pass
        targets.discard(me)
        if not targets:
            break
        for pid in sorted(targets, reverse=True):
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except OSError:
                pass
        time.sleep(0.02)
    # Reap adopted zombies without blocking.  ChildProcessError means none.
    try:
        while True:
            pid, _ = os.waitpid(-1, os.WNOHANG)
            if pid == 0:
                break
    except (ChildProcessError, OSError):
        pass
    return killed


def _invoke_supervisor(store: RunStore) -> None:
    """Invoke the duty hook, handing over the API key only when permitted.

    The key is never placed in the supervisor subprocess environment.  When no
    real cross-UID isolation exists and the operator has not explicitly opted
    in, the key is not handed over at all: the supervisor still drains terminal
    events and runs sealed checks, but retries/queued runs it launches will not
    receive a credential (issue #73).
    """
    global _PENDING_HOOK_KEY, _PENDING_HOOK_KEY_FD, _PENDING_HOOK_KEY_REFUSED
    pending = _PENDING_HOOK_KEY
    _PENDING_HOOK_KEY = None
    legacy_fd = _PENDING_HOOK_KEY_FD
    _PENDING_HOOK_KEY_FD = None
    if legacy_fd is not None:
        try:
            os.close(legacy_fd)
        except OSError:
            pass
    refused = _PENDING_HOOK_KEY_REFUSED
    _PENDING_HOOK_KEY_REFUSED = False
    try:
        if pending and st.key_handoff_allowed():
            # The supervisor parent writes these bytes only after its child
            # signals sealed-ready; no pre-filled pipe crosses Popen.
            duty.invoke_supervisor(store, api_key=pending)
            return
        if refused and not st.key_handoff_allowed():
            duty.invoke_supervisor(store, key_handoff_refused=True)
            return
        key = st.get_process_api_key() if st.key_handoff_allowed() else None
        duty.invoke_supervisor(store, api_key=key)
    finally:
        if pending is not None:
            st.zero_secret_buffer(pending)


def _finalize(
    store: RunStore,
    run_id: str,
    state: str,
    reason: str | None,
    event_kind: str,
    event_reason: str | None = None,
    **fields,
) -> bool:
    global _PENDING_HOOK_KEY_REFUSED
    """Write terminal status + journal under lock, then run the duty hook.

    The status write and the terminal event are serialized by the per-run
    flock, but the duty hook runs AFTER the lock is released: the supervisor
    works on the same run dir, and holding the lock across the hook deadlocks
    a grouped run against the supervisor's flock (issue #59).  Hook failure is
    swallowed and can never fail the worker run.
    """
    run_dir = store.run_dir(run_id)
    # Redact free-text fields while any in-memory key is still available.
    safe_fields = st.redact_structured(dict(fields))
    with run_lock(run_dir):
        fact = _read_terminal_fact(run_dir, run_id)
        status = _read_status_safe(run_dir, run_id) or {"run_id": run_id}
        if fact is not None or status.get("state") in ("done", "failed"):
            # First terminal fact (or an already-published terminal
            # projection) wins.  Still reap escaped descendants and zero the
            # credential before the worker exits; _finalize must never leave
            # key material or a setsid survivor behind (issue #73).
            _reap_worker_leftovers(run_dir)
            if st.process_api_key_bytes() and not st.key_handoff_allowed():
                _PENDING_HOOK_KEY_REFUSED = True
            st.clear_process_api_key()
            return False
        t = now()
        started = float(status.get("started_at") or t)
        status.update(safe_fields)
        status["state"] = state
        status["reason"] = st.redact_text(reason) if isinstance(reason, str) else reason
        status["finished_at"] = t
        status["elapsed_s"] = int(max(0.0, t - started))
        status = st.redact_structured(status)
        # Kill every worker command/descendant leftover BEFORE the terminal
        # status becomes visible (issue #73).
        _reap_worker_leftovers(run_dir)
        # Defense in depth while the key is still known to the redactor:
        # scrub any log/patch/trajectory artifact already on disk.
        st.scrub_run_files(run_dir)
        # Flag exact process-key occurrences in data artifacts while the key is
        # still available; artifacts themselves are never silently rewritten.
        status = st.attach_artifact_secret_flags(run_dir, status)
        # Overwrite the in-memory key and keep dumpable=0.  A supervisor pipe
        # fd is prepared only if key_handoff_allowed() has approved it.
        _release_worker_key_for_terminal()
        status, published = _publish_terminal_transition(
            store, run_id, status, event_kind, event_reason
        )
        if not published:
            return False
    if not _WORKER_HOLDER_MODE:
        _invoke_supervisor(store)
    return True


def _fail(store: RunStore, run_id: str, reason: str, detail: str = "", **fields) -> bool:
    if detail:
        safe_detail = st.redact_text(str(detail))
        fields.setdefault("detail", safe_detail[:2000])
    return _finalize(store, run_id, "failed", reason, "failed", reason, **fields)


# ---------------------------------------------------------------------------
# git / patch extraction
# ---------------------------------------------------------------------------

def _git(args: list[str], cwd: Path, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise EnvError(f"git {' '.join(args[:2])} failed: {e}") from e
    if check and res.returncode != 0:
        raise EnvError(
            f"git {' '.join(args[:2])} failed (rc={res.returncode}): {(res.stderr or res.stdout).strip()[:500]}"
        )
    return res


def resolve_repo(repo: str | Path) -> tuple[Path, str]:
    """Validate repo path and resolve base HEAD; returns (repo_root, head_sha)."""
    p = Path(repo).expanduser()
    if not p.exists():
        raise EnvError(f"repository not found: {repo}")
    if not p.is_dir():
        raise EnvError(f"repository path is not a directory: {repo}")
    p = p.resolve()
    try:
        res = _git(["rev-parse", "--is-inside-work-tree"], p, check=False)
    except EnvError as e:
        raise EnvError(f"not a git repository: {repo}") from e
    if res.returncode != 0 or res.stdout.strip() != "true":
        raise EnvError(f"not a git repository: {repo}")
    root = Path(_git(["rev-parse", "--show-toplevel"], p).stdout.strip())
    head = _git(["rev-parse", "HEAD"], root, check=False)
    if head.returncode != 0:
        raise EnvError(f"repository has no commits: {repo}")
    return root, head.stdout.strip()


def resolve_base(repo_root: Path, base: str | None) -> str:
    ref = base or "HEAD"
    res = _git(["rev-parse", "--verify", f"{ref}^{{commit}}"], repo_root, check=False)
    if res.returncode != 0:
        raise EnvError(f"cannot resolve base commit {ref!r}")
    return res.stdout.strip()


def create_worktree(repo_root: Path, worktree: Path, base_sha: str) -> None:
    if worktree.exists():
        raise EnvError(f"worktree path already exists: {worktree}")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    res = _git(["worktree", "add", "--detach", str(worktree), base_sha], repo_root, check=False)
    if res.returncode != 0:
        # prune stale metadata once and retry
        _git(["worktree", "prune"], repo_root, check=False)
        res = _git(["worktree", "add", "--detach", str(worktree), base_sha], repo_root, check=False)
    if res.returncode != 0:
        raise EnvError(f"git worktree add failed: {(res.stderr or res.stdout).strip()[:500]}")
    # verify worktree actually checked out the base
    head = _git(["rev-parse", "HEAD"], worktree, check=False)
    if head.returncode != 0 or head.stdout.strip() != base_sha:
        raise EnvError("worktree checkout does not match base commit")


def extract_patch(worktree: Path, base_sha: str) -> dict:
    """Extract the git diff of the worktree vs base, excluding the marker file.

    Returns {"patch": str, "files": [str], "diffstat": str}.
    Raises EnvError on git failure (caller turns that into failed/crash).
    """
    pathspec = [".", ":(exclude)" + st.MARKER]
    _git(["add", "-A", "--", *pathspec], worktree)
    diff = _git(["diff", "--cached", "--binary", base_sha, "--", *pathspec], worktree)
    files_res = _git(["diff", "--cached", "--name-only", base_sha, "--", *pathspec], worktree)
    stat_res = _git(["diff", "--cached", "--stat", base_sha, "--", *pathspec], worktree)
    files = [line.strip() for line in files_res.stdout.splitlines() if line.strip()]
    diffstat = stat_res.stdout.strip()
    return {"patch": diff.stdout, "files": files, "diffstat": diffstat}


# ---------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------

class ModelError(Exception):
    """Model endpoint/configuration failure -> reason model_error."""


def _load_stub_outputs(path: str) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError, RecursionError) as e:
        raise ModelError(f"cannot read stub transcript {path}: {e}") from e
    if isinstance(data, dict) and "outputs" in data:
        data = data["outputs"]
    if not isinstance(data, list):
        raise ModelError("stub transcript must be a list of mini output messages or {'outputs': [...]}")
    outputs = []
    for item in data:
        if isinstance(item, str):
            item = {"role": "assistant", "content": "", "extra": {"actions": [{"command": item}], "cost": 0.0}}
        if not isinstance(item, dict):
            raise ModelError("invalid stub output entry")
        outputs.append(item)
    return outputs


def _mini_observation_template() -> str:
    return (
        "{%- if output.output | length < 10000 -%}\n"
        "{\n"
        '  "returncode": {{ output.returncode }},\n'
        '  "output": {{ output.output | tojson }}\n'
        "  {%- if output.exception_info %}, \"exception_info\": {{ output.exception_info | tojson }}{% endif %}\n"
        "}\n"
        "{%- else -%}\n"
        "{\n"
        '  "returncode": {{ output.returncode }},\n'
        '  "output_head": {{ output.output[:5000] | tojson }},\n'
        '  "output_tail": {{ output.output[-5000:] | tojson }},\n'
        '  "elided_chars": {{ output.output | length - 10000 }},\n'
        '  "warning": "Output too long."\n'
        "  {%- if output.exception_info %}, \"exception_info\": {{ output.exception_info | tojson }}{% endif %}\n"
        "}\n"
        "{%- endif -%}"
    )


class _MinimalOpenAIModel:
    """Minimal OpenAI-compatible chat-completions client implementing mini's Model protocol.

    Used when litellm is not installed.  POSTs to {api_base}/chat/completions
    with a single bash tool definition and parses tool_calls with mini's own
    parser so observations match the vendored model classes.
    """

    def __init__(
        self,
        *,
        model_name: str,
        api_base: str | None,
        api_key: str | None,
        context_window: int,
        proxy_env: dict[str, str] | None = None,
        observation_template: str | None = None,
        format_error_template: str | None = None,
        multimodal_regex: str | None = None,
    ):
        if not model_name:
            raise ModelError("no model configured (use --model or AGENTKIT_MODEL)")
        if not api_base:
            raise ModelError("no API base configured (set AGENTKIT_API_BASE)")
        self.model_name = model_name
        self.api_base = st.sanitize_api_base(api_base.rstrip("/")) if api_base else api_base
        # Keep the credential in a zeroable buffer rather than a persistent str.
        self._api_key_buf = _secret_buffer(api_key)
        self.api_key = None
        self._context_window = int(context_window)
        self._observation_template = observation_template or _mini_observation_template()
        self._format_error_template = format_error_template or (
            "Tool call error:\n\n<error>\n{{error}}\n</error>\n\n"
            "Reply with exactly one bash tool call with arguments {\"command\": \"your_command_here\"}."
        )
        self._multimodal_regex = multimodal_regex or ""
        self._proxy_env = st.proxy_credentials(proxy_env) if proxy_env else {}
        self.config = type("Cfg", (), {"model_name": model_name, "context_window": context_window})()

    @property
    def context_window(self) -> int:
        return self._context_window

    # --- protocol -------------------------------------------------------
    def _chat(self, messages: list[dict], tools: list[dict] | None) -> dict:
        payload: dict[str, Any] = {"model": self.model_name, "messages": messages}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key_buf:
            key = bytes(self._api_key_buf).decode("utf-8", errors="replace")
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(self.api_base + "/chat/completions", data=data, headers=headers, method="POST")
        opener = urllib.request.urlopen
        if self._proxy_env:
            proxies = urllib.request.getproxies()
            for proxy_name, proxy_value in self._proxy_env.items():
                scheme = proxy_name.lower()
                if scheme.endswith("_proxy"):
                    scheme = scheme[:-6]
                proxies[scheme] = proxy_value
            opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies)).open
        try:
            with opener(req, timeout=300) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            raise ModelError(f"model HTTP {e.code}: {detail}") from e
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            OSError,
            TimeoutError,
        ) as e:
            raise ModelError(f"model request failed: {e}") from e
        try:
            decoded = json.loads(body)
        except (ValueError, UnicodeError, RecursionError) as e:
            raise ModelError(f"model returned invalid JSON: {body[:300]}") from e
        if not isinstance(decoded, dict):
            raise ModelError(f"unexpected model response: {body[:300]}")
        return decoded

    @staticmethod
    def _unexpected_response(response: Any, detail: str = "") -> ModelError:
        suffix = f" ({detail})" if detail else ""
        return ModelError(f"unexpected model response{suffix}: {str(response)[:300]}")

    @classmethod
    def _validate_tool_call(cls, tc: Any, response: Any) -> None:
        if isinstance(tc, dict):
            fn = tc.get("function")
            if not isinstance(fn, dict):
                raise cls._unexpected_response(response, "tool call must contain a function object")
            name = fn.get("name", "")
            arguments = fn.get("arguments", "")
        else:
            fn = getattr(tc, "function", None)
            if fn is None:
                raise cls._unexpected_response(response, "tool call must contain a function object")
            name = getattr(fn, "name", "")
            arguments = getattr(fn, "arguments", "")
        if not isinstance(name, str) or not isinstance(arguments, str):
            raise cls._unexpected_response(
                response, "tool call function name/arguments must be strings"
            )

    @classmethod
    def _validate_content(cls, content: Any, response: Any) -> None:
        if content is None or isinstance(content, str):
            return
        if isinstance(content, list) and all(isinstance(part, dict) for part in content):
            return
        raise cls._unexpected_response(response, "message content has invalid type")

    @classmethod
    def _extract_response(cls, response: Any) -> tuple[dict, dict]:
        if not isinstance(response, dict):
            raise cls._unexpected_response(response, "response must be an object")
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices:
            raise cls._unexpected_response(response, "choices must be a non-empty list")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise cls._unexpected_response(response, "choice must be an object")
        if "delta" in choice and "message" not in choice:
            raise cls._unexpected_response(response, "delta-style streaming payload")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise cls._unexpected_response(response, "message must be an object")
        cls._validate_content(message.get("content"), response)
        tool_calls = message.get("tool_calls")
        if tool_calls is not None:
            if not isinstance(tool_calls, list):
                raise cls._unexpected_response(response, "tool_calls must be a list")
            for tc in tool_calls:
                cls._validate_tool_call(tc, response)
        finish_reason = choice.get("finish_reason")
        if finish_reason is not None and not isinstance(finish_reason, str):
            raise cls._unexpected_response(response, "finish_reason must be a string")
        usage = response.get("usage")
        if usage is not None and not isinstance(usage, dict):
            raise cls._unexpected_response(response, "usage must be an object")
        return choice, message

    @staticmethod
    def _prepare(messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            item = {k: v for k, v in m.items() if k in ("role", "content", "tool_calls", "tool_call_id", "name")}
            if item.get("role") == "tool" and "content" not in item:
                item["content"] = ""
            out.append(item)
        return out

    def query(self, messages: list[dict], **kwargs) -> dict:
        from minisweagent.exceptions import FormatError
        from minisweagent.models.utils.actions_toolcall import (
            BASH_TOOL,
            format_toolcall_observation_messages,
            parse_toolcall_actions,
        )

        response = self._chat(self._prepare(messages), tools=[BASH_TOOL])
        choice, msg = self._extract_response(response)
        tool_calls = msg.get("tool_calls") or []
        finish_reason = choice.get("finish_reason")
        try:
            actions = parse_toolcall_actions(
                _ToolCallShim.wrap(tool_calls),
                format_error_template=self._format_error_template,
                # parse_toolcall_actions() supplies ``has_tool_calls`` itself
                # when rendering format errors; passing it again raises a
                # duplicate-keyword TypeError on text-only or malformed tool
                # replies (issue #86).  Keep only the caller context.
                template_kwargs={"finish_reason": finish_reason},
            )
        except FormatError as e:
            e.messages[0].setdefault("extra", {}).update(
                {"cost": 0.0, "response": response, "timestamp": time.time()}
            )
            raise
        except (AttributeError, TypeError, KeyError, IndexError) as e:
            raise self._unexpected_response(response, f"tool call parse failed: {e}") from e
        out = {"role": "assistant", "content": msg.get("content")}
        if tool_calls:
            out["tool_calls"] = tool_calls
        out["extra"] = {"actions": actions, "response": response, "cost": 0.0, "timestamp": time.time()}
        return out

    def query_text(self, messages: list[dict]) -> dict:
        response = self._chat(self._prepare(messages), tools=None)
        _choice, msg = self._extract_response(response)
        content = msg.get("content") or ""
        return {"role": "assistant", "content": content, "extra": {"response": response, "cost": 0.0}}

    def format_message(self, **kwargs) -> dict:
        return kwargs

    def format_observation_messages(
        self, message: dict, outputs: list[dict], template_vars: dict | None = None
    ) -> list[dict]:
        from minisweagent.models.utils.actions_toolcall import format_toolcall_observation_messages

        actions = message.get("extra", {}).get("actions", [])
        return format_toolcall_observation_messages(
            actions=actions,
            outputs=outputs,
            observation_template=self._observation_template,
            template_vars=template_vars,
        )

    def get_template_vars(self, **kwargs) -> dict[str, Any]:
        return {"model_name": self.model_name, "context_window": self._context_window}

    def serialize(self) -> dict:
        return st.redact_value(
            {
                "info": {
                    "config": {
                        "model": {"model_name": self.model_name, "api_base": self.api_base},
                        "model_type": "agentkit.runner._MinimalOpenAIModel",
                    }
                }
            }
        )


class _ToolCallShim:
    """Give dict tool_calls the .id/.function.name/.function.arguments attributes mini expects."""

    @staticmethod
    def wrap(tool_calls: list[dict]):
        if not isinstance(tool_calls, (list, tuple)):
            raise ModelError(
                f"unexpected model response: tool_calls must be a list: {str(tool_calls)[:300]}"
            )
        wrapped = []
        for tc in tool_calls:
            if not isinstance(tc, dict):
                fn = getattr(tc, "function", None)
                if fn is None:
                    raise ModelError(
                        f"unexpected model response: tool call must be an object: {str(tc)[:300]}"
                    )
                name = getattr(fn, "name", "")
                arguments = getattr(fn, "arguments", "")
                if not isinstance(name, str) or not isinstance(arguments, str):
                    raise ModelError(
                        "unexpected model response: tool call function name/arguments must be strings"
                    )
                wrapped.append(tc)
                continue
            fn = tc.get("function")
            if not isinstance(fn, dict):
                raise ModelError(
                    "unexpected model response: tool call must contain a function object: "
                    f"{str(tc)[:300]}"
                )
            name = fn.get("name", "")
            arguments = fn.get("arguments", "")
            if not isinstance(name, str) or not isinstance(arguments, str):
                raise ModelError(
                    "unexpected model response: tool call function name/arguments must be strings"
                )
            wrapped.append(
                type(
                    "TC",
                    (),
                    {
                        "id": tc.get("id") or f"call_{len(wrapped)}",
                        "function": type(
                            "FN",
                            (),
                            {"name": name, "arguments": arguments},
                        )(),
                    },
                )()
            )
        return wrapped


def _api_key_from(env: dict[str, str]) -> str | None:
    """Explicit AGENTKIT_API_KEY first; OPENAI_API_KEY as fallback (captured before env scrub)."""
    return env.get("AGENTKIT_API_KEY") or env.get("OPENAI_API_KEY") or None


def redact_secrets(value: Any, secret: str | None = None) -> Any:
    """Return a deep copy of *value* with credential fields/values redacted.

    Delegates to the shared store implementation so model configs, template
    context, trajectories and persisted artifacts all use the same rules:
    credential fields, embedded API-base credentials (user:pass@ / query
    params), and plain/base64/URL/hex encodings of known keys are redacted.
    """
    return st.redact_value(value, secret)


class _SecretSafeLitellmModelMixin:
    """Keep the API key out of mini's serializable pydantic model config.

    ``LitellmModel`` stores ``model_kwargs`` (including ``api_key``) in a
    pydantic model that vendor code serializes into trajectory.json and exposes
    through template vars.  This wrapper keeps the key on a private attribute
    and injects it into the completion call at query time only.
    """

    def _ak_store_key(self, api_key: str | bytes | bytearray | None) -> None:
        self._ak_api_key_buf = _secret_buffer(api_key)
        self._ak_api_key = None

    def _ak_materialize_key(self) -> str | None:
        buf = getattr(self, "_ak_api_key_buf", None)
        if not buf:
            return None
        return bytes(buf).decode("utf-8", errors="replace")

    def _ak_inject_key(self, kwargs: dict) -> dict:
        key = self._ak_materialize_key()
        if key:
            kwargs = dict(kwargs)
            kwargs.setdefault("api_key", key)
        return kwargs

    def _ak_store_proxy_env(self, proxy_env: dict[str, str] | None) -> None:
        clean = st.proxy_credentials(proxy_env) if proxy_env else {}
        try:
            object.__setattr__(self, "_ak_proxy_env", clean)
        except Exception:  # noqa: BLE001 - pydantic variants differ
            self._ak_proxy_env = clean

    def _query(self, messages, **kwargs):  # type: ignore[override]
        proxy_env = getattr(self, "_ak_proxy_env", None) or {}
        previous: dict[str, str | None] = {}
        try:
            for name, value in proxy_env.items():
                previous[name] = os.environ.get(name)
                os.environ[name] = value
            return super()._query(messages, **self._ak_inject_key(kwargs))
        finally:
            for name, old_value in previous.items():
                if old_value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old_value

    def get_template_vars(self, **kwargs):  # type: ignore[override]
        return redact_secrets(super().get_template_vars(**kwargs), self._ak_materialize_key())

    def serialize(self):  # type: ignore[override]
        return redact_secrets(super().serialize(), self._ak_materialize_key())


def _make_secret_safe_litellm_model(cls):
    """Build an agentkit-owned subclass of the vendored LitellmModel (vendor untouched)."""

    class SecretSafeLitellmModel(_SecretSafeLitellmModelMixin, cls):
        def __init__(
            self,
            *,
            ak_api_key: str | None = None,
            ak_proxy_env: dict[str, str] | None = None,
            **kwargs,
        ):
            model_kwargs = dict(kwargs.get("model_kwargs") or {})
            # The key must not live in the serializable pydantic config.
            model_kwargs.pop("api_key", None)
            model_kwargs.pop("api-key", None)
            kwargs["model_kwargs"] = model_kwargs
            super().__init__(**kwargs)
            self._ak_store_key(ak_api_key)
            self._ak_store_proxy_env(ak_proxy_env)

    return SecretSafeLitellmModel


def _build_litellm_model(
    brief: dict,
    env: dict[str, str],
    model_name: str,
    model_cfg: dict | None = None,
    apply_model_config: bool = False,
):
    import litellm  # noqa: F401  (presence check)
    from minisweagent.models.litellm_model import LitellmModel

    if apply_model_config and model_cfg:
        kwargs: dict[str, Any] = dict(model_cfg.get("model_kwargs") or {})
        kwargs.setdefault("drop_params", True)
    else:
        kwargs = {"drop_params": True}
    api_base = env.get("AGENTKIT_API_BASE")
    api_key = _api_key_from(env)
    if api_base:
        kwargs["api_base"] = api_base
    # api_key is passed separately and never enters model_kwargs.
    kwargs.pop("api_key", None)
    kwargs.pop("api-key", None)
    litellm_name = model_name if "/" in model_name else f"openai/{model_name}"
    context_window = int(brief.get("context_window") or env.get("AGENTKIT_CONTEXT_WINDOW") or 200000)
    extra: dict[str, Any] = {}
    if apply_model_config and model_cfg:
        for key in ("observation_template", "format_error_template", "multimodal_regex"):
            if model_cfg.get(key) is not None:
                extra[key] = model_cfg[key]
    safe_cls = _make_secret_safe_litellm_model(LitellmModel)
    return safe_cls(
        model_name=litellm_name,
        model_kwargs=kwargs,
        cost_tracking="ignore_errors",
        context_window=context_window,
        ak_api_key=api_key,
        ak_proxy_env=st.proxy_credentials(env) or None,
        **extra,
    )


def _import_error_module_name(exc: ImportError) -> str:
    """Extract the actual missing module name from an import failure."""
    name = getattr(exc, "name", None)
    if isinstance(name, str) and name:
        return name
    match = re.search(r"No module named ['\"]?([^'\"\s]+)", str(exc))
    if match:
        return match.group(1)
    detail = str(exc).strip()
    return detail or type(exc).__name__


def build_model(
    brief: dict,
    env: dict[str, str],
    *,
    model_cfg: dict | None = None,
    apply_model_config: bool = False,
):
    stub = env.get("AGENTKIT_STUB_TRANSCRIPT") or brief.get("stub_transcript")
    if stub:
        from minisweagent.models.test_models import DeterministicModel

        outputs = _load_stub_outputs(stub)
        model_kwargs: dict[str, Any] = {"outputs": outputs}
        if apply_model_config and model_cfg and model_cfg.get("observation_template") is not None:
            model_kwargs["observation_template"] = model_cfg["observation_template"]
        return DeterministicModel(**model_kwargs)
    model_name = brief.get("model") or env.get("AGENTKIT_MODEL") or ""
    client = (env.get("AGENTKIT_MODEL_CLIENT") or DEFAULT_MODEL_CLIENT).lower()
    if not model_name:
        raise ModelError("no model configured (use --model or AGENTKIT_MODEL)")
    if client not in ("auto", "minimal", "litellm"):
        raise ModelError(f"unknown AGENTKIT_MODEL_CLIENT: {client}")
    if client != "minimal":
        try:
            return _build_litellm_model(brief, env, model_name, model_cfg, apply_model_config)
        except ImportError as e:
            missing = _import_error_module_name(e)
            # auto mode falls back to the minimal client only when litellm
            # itself is unavailable. Any other missing dependency on the
            # vendor path must be reported instead of being mislabelled.
            if client == "auto" and missing.split(".")[0] == "litellm":
                pass
            else:
                raise ModelError(f"missing required module: {missing}") from e
        except Exception as e:  # noqa: BLE001
            raise ModelError(f"cannot initialise litellm model: {e}") from e
    context_window = int(brief.get("context_window") or env.get("AGENTKIT_CONTEXT_WINDOW") or 200000)
    minimal_kwargs: dict[str, Any] = {
        "model_name": model_name,
        "api_base": env.get("AGENTKIT_API_BASE"),
        "api_key": _api_key_from(env),
        "context_window": context_window,
        "proxy_env": st.proxy_credentials(env) or None,
    }
    if apply_model_config and model_cfg:
        for key in ("observation_template", "format_error_template", "multimodal_regex"):
            if model_cfg.get(key) is not None:
                minimal_kwargs[key] = model_cfg[key]
    return _MinimalOpenAIModel(**minimal_kwargs)


def scrub_env(env: dict[str, str] | None = None) -> list[str]:
    """Remove secret-looking vars from the process environment (used by bash children)."""
    env = os.environ if env is None else env
    removed = []
    for key in list(env.keys()):
        if st.is_secret_env_name(key):
            env.pop(key, None)
            removed.append(key)
    return removed


# ---------------------------------------------------------------------------
# worker
# ---------------------------------------------------------------------------

def _load_mini_agent_config(environment: dict | None = None) -> dict:
    st.ensure_vendor_on_path()
    import yaml
    import minisweagent

    config_dir = Path(minisweagent.__file__).resolve().parent / "config"
    rel = DOCKER_CONFIG if _is_docker_environment(environment) else LOCAL_CONFIG
    data = yaml.safe_load((config_dir / rel).read_text(encoding="utf-8"))
    return data or {}


def _make_supervised_agent(
    store: RunStore,
    run_id: str,
    model,
    env,
    task: str,
    scan_stub: bool,
    *,
    configuration: dict | None = None,
):
    """Build a DefaultAgent subclass that only hooks step() for status/events."""
    st.ensure_vendor_on_path()
    from minisweagent.agents.default import DefaultAgent

    cfg = configuration if configuration is not None else _load_mini_agent_config()
    agent_cfg = dict(cfg.get("agent") or {})
    model_cfg = dict(cfg.get("model") or {})
    env_cfg = dict(cfg.get("environment") or {})
    run_dir = store.run_dir(run_id)

    class SupervisedAgent(DefaultAgent):
        def step(self):
            try:
                return super().step()
            finally:
                _record_step(store, run_id, self.n_calls, self._ak_started_at)

        def get_template_vars(self, **kwargs) -> dict:
            # Defense in depth: template context must never carry a credential
            # (issue #58), whatever the model/env contributes.
            return redact_secrets(
                super().get_template_vars(**kwargs), st.get_process_api_key()
            )

        def serialize(self, *extra_dicts) -> dict:
            # Defense in depth: whatever the model/env/config serialize, never
            # let a credential reach trajectory.json.
            data = super().serialize(*extra_dicts)
            return redact_secrets(data, st.get_process_api_key())

    agent = SupervisedAgent(
        model,
        env,
        system_template=agent_cfg.get("system_template", "You are a helpful assistant."),
        instance_template=agent_cfg.get("instance_template", "Please solve this issue: {{task}}"),
        step_limit=DEFAULT_STEP_LIMIT,
        cost_limit=0.0,  # disabled: only step_limit + supervisor wall limit
        wall_time_limit_seconds=0,  # enforced by guardian/supervisor wall-clock kill
        max_consecutive_format_errors=int(agent_cfg.get("max_consecutive_format_errors", 3)),
        output_path=run_dir / "trajectory.json",
        context=dict(agent_cfg.get("context") or {}),
    )
    agent.extra_template_vars = dict(agent_cfg.get("extra_template_vars") or {})
    return agent, model_cfg, env_cfg


def _docker_environment_kwargs(
    spec: dict,
    env_cfg: dict,
    env_snapshot: dict[str, str],
    brief: dict | None = None,
) -> dict:
    """Build DockerEnvironment kwargs from the brief environment + swebench template."""
    if not isinstance(spec, dict):
        raise EnvError("docker environment spec is missing")
    image = spec.get("image")
    if not isinstance(image, str) or not image.strip():
        raise EnvError("docker environment requires a non-empty image")
    kwargs: dict[str, Any] = {}
    for key in ("timeout", "run_args", "container_timeout", "pull_timeout", "interpreter"):
        if key in env_cfg:
            kwargs[key] = env_cfg[key]
    # Static in-container env starts from swebench.yaml. Host secrets are never
    # merged here and secret-looking keys from the brief are dropped.
    env_map: dict[str, str] = {}
    for src in (env_cfg.get("env"), spec.get("env")):
        if isinstance(src, dict):
            for key, value in src.items():
                if not _is_secret_env_name(str(key)):
                    env_map[str(key)] = str(value)
    kwargs["env"] = st.sanitize_child_env(env_map)
    for key in ("timeout", "run_args", "container_timeout", "pull_timeout", "interpreter"):
        if key in spec:
            kwargs[key] = spec[key]
    # Vendored default is 120s; real eval images are 4-11GB and routinely
    # exceed that on a cold pull. Default generously, spec/env may override.
    kwargs.setdefault("pull_timeout", 1800)
    kwargs["image"] = image.strip()
    kwargs["cwd"] = str(spec.get("cwd") or env_cfg.get("cwd") or DEFAULT_DOCKER_CWD)

    # Never forward host secrets implicitly.  Forwarding uses the same
    # safe-whitelist model as the worker env: a name must not be credential-
    # like and must actually exist in the whitelisted worker environment
    # (env_snapshot) that DockerEnvironment.execute reads from.
    explicit_forward = spec.get("forward_env")
    if explicit_forward is None and isinstance(brief, dict):
        explicit_forward = brief.get("forward_env")
    if explicit_forward is None:
        candidates: list[str] = []
    elif isinstance(explicit_forward, (list, tuple)):
        candidates = [str(x) for x in explicit_forward]
    else:
        raise EnvError("docker forward_env must be a list of variable names")
    forward: list[str] = []
    seen: set[str] = set()
    for name in candidates:
        if not name or name in seen:
            continue
        if _is_secret_env_name(name):
            continue
        # The same whitelist promise: a Docker forward can only expose a
        # variable that the worker environment itself is allowed to hold.
        if name not in env_snapshot:
            continue
        seen.add(name)
        forward.append(name)
    kwargs["forward_env"] = forward

    exe = (
        spec.get("executable")
        or env_snapshot.get("MSWEA_DOCKER_EXECUTABLE")
        or env_snapshot.get("AGENTKIT_DOCKER_EXECUTABLE")
    )
    if exe:
        kwargs["executable"] = str(exe)
    return kwargs


def _docker_error_detail(e: BaseException) -> str:
    if isinstance(e, subprocess.CalledProcessError):
        output = e.stderr if e.stderr is not None else e.stdout
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        output = str(output or "").strip()
        detail = f"docker command failed (rc={e.returncode})"
        return f"{detail}: {output[:1000]}" if output else detail
    if isinstance(e, subprocess.TimeoutExpired):
        return f"docker command timed out: {e}"
    if isinstance(e, OSError):
        return f"docker executable error: {e}"
    return f"{type(e).__name__}: {e}"


def _patch_metadata_from_text(patch_text: str) -> dict:
    """Derive files/diffstat metadata for a submission patch (no worktree needed)."""
    files: list[str] = []

    def add(path: str) -> None:
        path = str(path).strip().split("\t", 1)[0].strip()
        if path.startswith(("a/", "b/")):
            path = path[2:]
        if path and path != "/dev/null" and path not in files:
            files.append(path)

    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            rest = line[len("diff --git "):]
            try:
                parts = shlex.split(rest)
            except ValueError:
                parts = rest.split()
            for part in parts[:2]:
                add(part)
        elif line.startswith("--- ") or line.startswith("+++ "):
            add(line[4:])

    diffstat = ""
    try:
        with tempfile.TemporaryDirectory(prefix="agentkit-patch-") as tmp:
            res = subprocess.run(
                ["git", "apply", "--stat", "-"],
                input=patch_text,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                cwd=tmp,
            )
        if res.returncode == 0 and res.stdout.strip():
            diffstat = res.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    if not diffstat or (files and not any(name in diffstat for name in files)):
        diffstat = "\n".join(files)
    return {"files": files, "diffstat": diffstat}


ACTIVE_COMMAND_FILE = "active-command.json"


def _record_active_command(run_dir: Path, pid: int) -> None:
    """Remember the active per-command session so cancel/wall can reap it."""
    try:
        atomic_write_json(
            Path(run_dir) / ACTIVE_COMMAND_FILE,
            {"pid": int(pid), "start_time": st.process_start_time(int(pid))},
        )
    except OSError:
        pass


def _clear_active_command(run_dir: Path, pid: int) -> None:
    path = Path(run_dir) / ACTIVE_COMMAND_FILE
    try:
        data = read_json(path)
    except OSError:
        data = None
    if isinstance(data, dict) and data.get("pid") == int(pid):
        try:
            path.unlink()
        except OSError:
            pass


def _read_active_command(run_dir: Path) -> dict | None:
    """Read active-command.json only when it is a real regular file."""
    path = Path(run_dir) / ACTIVE_COMMAND_FILE
    info = _lstat(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        return None
    data = read_json(path)
    return data if isinstance(data, dict) else None


def _kill_active_command(run_dir: Path) -> bool:
    """Kill any in-flight local command session provably owned by *run_dir*.

    Vendored LocalEnvironment starts each bash command in its own session, so
    killing only the worker's process group would leave an active command (and
    any nohup/background child) orphaned.  The worker records the command
    session leader here; cancel/guardian/recovery reap both the worker group
    and this command group.  The copied marker alone is never authority: the
    live session must be tied to this exact runs-dir through its worker
    ancestry (or, for a dead leader, through a surviving verified member).
    """
    run_dir = Path(run_dir)
    run_id = run_dir.name
    path = run_dir / ACTIVE_COMMAND_FILE
    data = _read_active_command(run_dir)
    killed = False
    if isinstance(data, dict):
        pid = data.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
            start = data.get("start_time")
            if st.pid_alive(pid):
                if _process_owned_by_run(
                    pid, run_dir, run_id=run_id, allow_unknown=False
                ):
                    try:
                        st.kill_tree(
                            pid,
                            expected_start_time=start,
                            run_id=run_id,
                            identity_verified=True,
                        )
                        killed = True
                    except Exception:  # noqa: BLE001 - best-effort cleanup
                        pass
            else:
                try:
                    members = st.live_process_group_members(pid)
                except Exception:  # noqa: BLE001
                    members = []
                if any(
                    _process_owned_by_run(
                        member, run_dir, run_id=run_id, allow_unknown=False
                    )
                    for member in members
                ):
                    try:
                        st.kill_tree(
                            pid,
                            expected_start_time=start,
                            run_id=run_id,
                            identity_verified=True,
                        )
                        killed = True
                    except Exception:  # noqa: BLE001
                        pass
    try:
        path.unlink()
    except OSError:
        pass
    return killed


def _proc_args(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part]


def _arg_value(args: list[str], flag: str) -> str | None:
    """Return the last value following *flag* (or ``--flag=value``) in argv."""
    value = None
    prefix = flag + "="
    for i, arg in enumerate(args):
        if arg.startswith(prefix):
            value = arg[len(prefix):]
        elif arg == flag and i + 1 < len(args):
            value = args[i + 1]
    return value


def _process_matches_run_dir(pid: int, run_dir: Path) -> bool:
    """Verify that a worker-shaped process belongs to *run_dir*.

    Two runs with the same id may exist under different runs directories (a
    copy, a backup, an adversarial layout).  Matching only ``--run-id`` let
    cancel/guardian in one directory kill the other directory's worker
    (issue #99).  The worker argv always carries ``--runs-dir``; the run-dir
    env marker and inherited log file descriptors are defense in depth for
    older invocations.
    """
    try:
        expected = Path(run_dir).resolve()
    except OSError:
        return False
    args = _proc_args(pid)
    runs_arg = _arg_value(args, "--runs-dir")
    if runs_arg is not None:
        try:
            return Path(runs_arg).expanduser().resolve() == expected.parent
        except OSError:
            return False
    try:
        env = st.process_environ(pid) or {}
    except Exception:  # noqa: BLE001 - /proc unreadable
        env = {}
    run_dir_env = env.get("AGENTKIT_RUN_DIR")
    if run_dir_env:
        try:
            return Path(run_dir_env).expanduser().resolve() == expected
        except OSError:
            return False
    runs_dir_env = env.get("AGENTKIT_RUNS_DIR")
    if runs_dir_env:
        try:
            return Path(runs_dir_env).expanduser().resolve() == expected.parent
        except OSError:
            return False
    # Real workers inherit stdout/stderr opened on <run_dir>/worker.log.
    try:
        prefix = str(expected) + os.sep
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if target.startswith(prefix):
                return True
    except OSError:
        pass
    return False


def _proc_ppid(pid: int) -> int | None:
    """Return the parent pid from /proc, or None when unavailable."""
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text(
            encoding="utf-8", errors="replace"
        )
        ppid = int(stat_line.rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return None
    return ppid if ppid > 1 else None


def _proc_is_worker(pid: int) -> bool:
    return "--worker" in _proc_args(pid)


def _normalize_proc_path(value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return Path(value).expanduser().resolve()
    except (OSError, ValueError):
        return None


def _proc_run_identity(pid: int, run_dir: Path, run_id: object = None) -> str:
    """Classify a process's observable run identity as match/mismatch/unknown.

    The proof is intentionally outside copyable per-run files: a live process
    carries the runs-dir/run-id it was actually launched with in argv, or in
    the private env markers reserved for manager-spawned processes, or in an
    inherited file descriptor under this exact run directory.  A plain copy of
    a run directory cannot change any of those.
    """
    try:
        expected_dir = Path(run_dir).expanduser().resolve()
    except OSError:
        return "unknown"
    expected_runs = expected_dir.parent
    expected_rid = run_id if isinstance(run_id, str) and run_id else expected_dir.name

    args = _proc_args(pid)
    runs_arg = _arg_value(args, "--runs-dir")
    rid_arg = _arg_value(args, "--run-id")

    conflict = False
    strong_match = False
    if runs_arg is not None:
        got = _normalize_proc_path(runs_arg)
        if got is None or got != expected_runs:
            conflict = True
        else:
            strong_match = True
    if rid_arg is not None and expected_rid:
        if rid_arg != expected_rid:
            conflict = True

    # Explicit argv is authoritative when present.  A process may inherit an
    # unrelated manager's AGENTKIT_RUN_DIR from a harness/test parent; only a
    # worker-shaped process with no argv identity may treat an env mismatch as
    # a conflict.  For other processes env can only supply positive proof.
    if runs_arg is None and rid_arg is None:
        try:
            env = st.process_environ(pid) or {}
        except Exception:  # noqa: BLE001 - /proc may be unreadable
            env = {}
        env_conflict_allowed = _proc_is_worker(pid)
        env_dir = env.get("AGENTKIT_RUN_DIR")
        if env_dir:
            got = _normalize_proc_path(env_dir)
            if got is not None and got == expected_dir:
                strong_match = True
            elif env_conflict_allowed:
                conflict = True
        env_rid = env.get("AGENTKIT_RUN_ID")
        if env_rid and expected_rid and env_rid != expected_rid:
            if env_conflict_allowed:
                conflict = True

    if not strong_match and not conflict:
        try:
            prefix = str(expected_dir) + os.sep
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    target = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if target.startswith(prefix):
                    strong_match = True
                    break
        except OSError:
            pass

    if conflict:
        return "mismatch"
    return "match" if strong_match else "unknown"


def _process_owned_by_run(
    pid: int,
    run_dir: Path,
    *,
    run_id: object = None,
    allow_unknown: bool = True,
    follow_ancestors: bool = True,
) -> bool:
    """True only when *pid* is provably owned by this exact run directory.

    A direct run-identity mismatch always fails closed.  When the pid itself
    carries no identity (for example a shell command started by the worker),
    an ancestor worker's identity is checked: a command descended from another
    runs-dir's worker is rejected, while a command under this run's worker is
    accepted.  ``allow_unknown`` preserves legacy/synthetic process handling
    only when no conflicting identity was observable at all.
    """
    direct = _proc_run_identity(pid, run_dir, run_id)
    if direct == "mismatch":
        return False
    if direct == "match":
        return True
    if follow_ancestors:
        # An active command carries no run markers in its own argv.  It is
        # launched directly by its worker (bwrap, when enabled, is the Popen
        # child and the worker is its parent), so only the direct parent is
        # inspected.  Looking further would pick up unrelated outer workers
        # (e.g. a harness) and reject legitimate legacy/synthetic processes.
        parent = _proc_ppid(pid)
        if parent is not None and _proc_is_worker(parent):
            ident = _proc_run_identity(parent, run_dir, run_id)
            return ident == "match"
    return allow_unknown


def _find_run_worker_pid(run_id: str, run_dir: Path | None = None) -> int | None:
    """Find a live ``agentkit.runner --worker --run-id <id>`` process.

    Used only when status has no pid yet (e.g. the manager was SIGKILLed
    immediately after spawn).  When *run_dir* is supplied, the candidate must
    also prove it belongs to that exact directory; a same-id copy elsewhere
    can never be adopted.
    """
    if not isinstance(run_id, str) or not run_id:
        return None
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        args = _proc_args(pid)
        if not args:
            continue
        if "--worker" not in args or "--run-id" not in args:
            continue
        rid = _arg_value(args, "--run-id")
        if rid != run_id:
            continue
        if not any("agentkit.runner" in a for a in args):
            continue
        if run_dir is not None and not _process_matches_run_dir(pid, run_dir):
            continue
        return pid
    return None


def _run_command_reaping(command, cwd, env, timeout, run_dir):
    """Run one bash command in its own session, then reap that session.

    Vendored ``LocalEnvironment._run`` deliberately puts each command in a new
    session for timeout safety, but that means a ``nohup ... &`` child can
    outlive the command and the worker (issue #65 hint 7a).  We keep the same
    isolation and timeout semantics, then kill any survivors left in the
    command's process group and clear the active-command marker.

    Issue #73: untrusted commands run inside unprivileged bubblewrap when the
    probe works: source/package/site-packages stay read-only, only the worktree
    and tmp dirs are writable, and the host PID namespace/UID remain unchanged
    (PR_SET_DUMPABLE=0 still protects worker memory).
    """
    popen_kwargs: dict[str, Any] = {
        "text": True,
        "cwd": cwd,
        "env": env,
        "encoding": "utf-8",
        "errors": "replace",
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "start_new_session": os.name == "posix",
    }
    raw_cmd = ["/bin/sh", "-c", str(command)]
    sandboxed = raw_cmd
    if os.name == "posix":
        try:
            brief = read_json(Path(run_dir) / "brief.json") or {}
            ro_paths = [
                str(brief.get("repo") or ""),
                str(st.next_dir_of_package()),
                str(st.next_dir_of_package() / "vendor"),
                *st._site_package_dirs(),
            ]
            git_rw = st.git_metadata_write_paths(cwd)
            sandboxed = st.sandbox_command(
                raw_cmd,
                read_write_paths=[str(cwd), str(run_dir)],
                read_only_paths=ro_paths,
                read_write_overrides=git_rw,
            )
        except Exception:  # noqa: BLE001 - degrade gracefully to unwrapped shell
            sandboxed = raw_cmd
    if os.name == "posix" and sandboxed and sandboxed[0] != raw_cmd[0]:
        process = subprocess.Popen(sandboxed, shell=False, **popen_kwargs)
    else:
        process = subprocess.Popen(command, shell=True, **popen_kwargs)
    command_start_time = st.process_start_time(process.pid)
    _record_active_command(Path(run_dir), process.pid)
    try:
        try:
            stdout, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                # Kill the bwrap leader and its descendant tree so a
                # setsid/background child cannot escape (issue #117), but
                # only signal the process group after identity verification;
                # never raw killpg on an unverified identity (#114 I2).
                # The Popen handle still proves the pid is our direct child,
                # so terminate it individually and reap below.
                try:
                    st.kill_tree(
                        process.pid,
                        expected_start_time=command_start_time,
                        run_id=Path(run_dir).name,
                    )
                except Exception:  # noqa: BLE001 - cleanup must not mask timeout
                    pass
            _terminate_direct_child_process(process)
            try:
                stdout, _ = process.communicate(timeout=5)
            except subprocess.TimeoutExpired as e:
                try:
                    process.wait(timeout=1)
                except Exception:  # noqa: BLE001
                    pass
                stdout = e.output or ""
            raise subprocess.TimeoutExpired(command, timeout, output=stdout)
        return subprocess.CompletedProcess(command, process.returncode, stdout=stdout)
    finally:
        if os.name == "posix":
            try:
                st.kill_process_group(
                    process.pid,
                    expected_start_time=command_start_time,
                    run_id=Path(run_dir).name,
                )
            except Exception:  # noqa: BLE001 - cleanup must never break the step
                pass
        _clear_active_command(Path(run_dir), process.pid)


def _make_local_environment(worktree: str, env_cfg: dict, run_dir: Path):
    """Build a LocalEnvironment subclass that reaps per-command sessions."""
    from minisweagent.environments.local import LocalEnvironment

    class _ReapingLocalEnvironment(LocalEnvironment):
        def execute(self, action: dict, cwd: str = "", *, timeout: int | None = None) -> dict:
            command = action.get("command", "")
            effective_cwd = cwd or self.config.cwd or os.getcwd()
            try:
                result = _run_command_reaping(
                    command,
                    effective_cwd,
                    st.sanitize_child_env(os.environ | self.config.env),
                    timeout or self.config.timeout,
                    run_dir,
                )
                output = {
                    "output": result.stdout,
                    "returncode": result.returncode,
                    "exception_info": "",
                }
            except Exception as e:  # noqa: BLE001 - mirror vendor LocalEnvironment
                raw_output = getattr(e, "output", None)
                raw_output = (
                    raw_output.decode("utf-8", errors="replace")
                    if isinstance(raw_output, bytes)
                    else (raw_output or "")
                )
                output = {
                    "output": raw_output,
                    "returncode": -1,
                    "exception_info": f"An error occurred while executing the command: {e}",
                    "extra": {"exception_type": type(e).__name__, "exception": str(e)},
                }
            self._check_finished(output)
            return output

    return _ReapingLocalEnvironment(
        cwd=worktree,
        env=dict(env_cfg.get("env") or {}),
        timeout=int(env_cfg.get("timeout", 30)),
    )


def _read_api_key_fd(fd: int | None) -> str | None:
    """Read the API key handed to this process over an inherited pipe fd."""
    return st.read_secret_fd(fd)


def _resolve_api_key() -> str | None:
    """API key for launching a worker: live env first, else the in-memory fd copy."""
    return (
        os.environ.get("AGENTKIT_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or st.get_process_api_key()
    )


HOLDER_META_FILE = "holder.json"

KEY_MODE_NONE = "none"
KEY_MODE_HOLDER = "holder"
KEY_MODE_HOLDER_VIA_SUPERVISOR = "holder_via_supervisor"
KEY_MODE_INSECURE = "insecure_in_worker"
# Minimal local mirrors of key_holder constants.  The manager must never import
# key_holder (that would execute a worker-writable module in a key-bearing
# process); it reads the source bytes from the install tree only.
_HOLDER_DUMMY_KEY = "agentkit-holder-dummy"
_HOLDER_DEFAULT_MAX_BYTES = 64 * 1024 * 1024
_INSECURE_KEY_WARNING = (
    "WARNING: --insecure-key-in-worker is enabled: the real API credential is "
    "placed in the worker process on the legacy path and is readable by the "
    "same UID; status key_mode=insecure_in_worker (tainted)."
)
_PTRACE_ZERO_WARNING = (
    "WARNING: kernel.yama.ptrace_scope=0: same-UID processes may ptrace the "
    "key holder; use --strict-isolation to refuse this configuration."
)
_PTRACE_UNKNOWN_WARNING = (
    "WARNING: kernel.yama.ptrace_scope is absent or unreadable: cannot verify "
    "that same-UID processes are blocked from ptracing the key holder; use "
    "--strict-isolation to refuse this configuration."
)
PTRACE_SCOPE_PATH = Path("/proc/sys/kernel/yama/ptrace_scope")
HOLDER_RETARGETABLE_PROVIDERS = frozenset({"openai"})
_HOLDER_ENV_KEEP = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LC_MESSAGES",
        "TMPDIR",
        "TMP",
        "TEMP",
        "TZ",
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "MSWEA_GLOBAL_CONFIG_DIR",
        "MSWEA_DOCKER_EXECUTABLE",
    }
)
# Public, non-credential manager config the holder may need only so its
# terminal supervisor hook can relaunch a retry with the same provider
# settings.  Secret-looking names are never in this set, and worker_env()
# strips embedded credentials from AGENTKIT_API_BASE before this filter.
_HOLDER_PUBLIC_CONFIG_KEEP = frozenset(
    {
        "AGENTKIT_MODEL",
        "AGENTKIT_MODEL_CLIENT",
        "AGENTKIT_API_BASE",
        "AGENTKIT_CONTEXT_WINDOW",
        "AGENTKIT_ALLOW_UNISOLATED_KEY",
        "AGENTKIT_DOCKER_EXECUTABLE",
        "AGENTKIT_DOCKER_IMAGE",
        "AGENTKIT_DOCKER_CWD",
        "AGENTKIT_ENVIRONMENT",
        "AGENTKIT_ENVIRONMENT_CLASS",
    }
)


def read_ptrace_scope(path: Path | str | None = None) -> int | None:
    """Read yama ptrace_scope, returning None when absent/unreadable/malformed."""
    target = PTRACE_SCOPE_PATH if path is None else Path(path)
    try:
        raw = target.read_text(encoding="ascii").strip()
        value = int(raw)
    except (OSError, ValueError, UnicodeError):
        return None
    return value if value >= 0 else None


def _apply_ptrace_scope_policy(strict_isolation: bool = False) -> dict[str, Any]:
    """Warn on unreadable or zero ptrace_scope by default; refuse under strict.

    Strict mode also refuses when the sysctl cannot be read because it then
    cannot verify that the holder is protected from same-UID ptrace.  Default
    mode must never stay silent when the scope cannot be read: it emits a
    stderr warning and returns a status record carrying ``ptrace_scope: null``
    plus the warning text.
    """
    scope = read_ptrace_scope()
    if scope is None:
        if strict_isolation:
            raise EnvError(
                "refusing to start: --strict-isolation requires a readable "
                "kernel.yama.ptrace_scope (1 or greater)"
            )
        print(_PTRACE_UNKNOWN_WARNING, file=sys.stderr, flush=True)
        return {
            "ptrace_scope": None,
            "ptrace_scope_warning": _PTRACE_UNKNOWN_WARNING,
        }
    if scope == 0:
        if strict_isolation:
            raise EnvError(
                "refusing to start: --strict-isolation forbids "
                "kernel.yama.ptrace_scope=0 because same-UID processes can "
                "ptrace the key holder"
            )
        print(_PTRACE_ZERO_WARNING, file=sys.stderr, flush=True)
        return {"ptrace_scope": 0, "ptrace_scope_warning": _PTRACE_ZERO_WARNING}
    return {"ptrace_scope": scope}


def _parse_holder_upstream(upstream_base: str) -> dict[str, Any]:
    """Validate the upstream without importing the key_holder module into the manager."""
    if not isinstance(upstream_base, str) or not upstream_base.strip():
        raise ValueError("upstream base is required")
    parts = urllib.parse.urlsplit(upstream_base.strip())
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("upstream scheme must be http or https")
    host = parts.hostname
    if not host:
        raise ValueError("upstream host is required")
    if parts.username or parts.password:
        raise ValueError("upstream base must not embed credentials")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as e:
        raise ValueError("invalid upstream port") from e
    base_path = parts.path.rstrip("/")
    if base_path and not base_path.startswith("/"):
        raise ValueError("invalid upstream path")
    for segment in base_path.split("/"):
        if segment in (".", ".."):
            raise ValueError("invalid upstream path")
    return {
        "scheme": scheme,
        "host": host,
        "port": int(port),
        "base_path": base_path,
        "allowed_path": base_path + "/chat/completions",
    }


def _holder_package_root_inside_worker_writable(
    store: RunStore, run_id: str, brief: dict | None
) -> bool:
    """True when the manager's install tree is inside the run's repo/worktree."""
    try:
        package_root = Path(__file__).resolve().parents[1]
    except (OSError, RuntimeError):
        return True
    candidates: list[str] = []
    if isinstance(brief, dict):
        for name in ("worktree", "repo"):
            value = brief.get(name)
            if isinstance(value, str) and value:
                candidates.append(value)
    try:
        candidates.append(str(store.worktree_dir(run_id)))
    except Exception:  # noqa: BLE001 - trust check must stay fail-closed
        pass
    for candidate in candidates:
        try:
            root = Path(candidate).resolve()
        except (OSError, RuntimeError):
            continue
        try:
            if package_root == root or package_root.is_relative_to(root):
                return True
        except ValueError:
            continue
    return False


def _holder_retarget_refusal_reason(
    *,
    model: str | None,
    stub_transcript: str | None,
    upstream: str | None,
) -> str | None:
    """Return why this config cannot be retargeted through the key holder."""
    if stub_transcript:
        return (
            "deterministic stub-transcript runs do not call a model endpoint "
            "that the key holder can proxy"
        )
    if not isinstance(upstream, str) or not upstream.strip():
        return "AGENTKIT_API_BASE is missing"
    try:
        _parse_holder_upstream(upstream)
    except Exception as e:  # noqa: BLE001 - classify any invalid base
        return f"AGENTKIT_API_BASE is invalid for the key holder: {e}"
    name = model if isinstance(model, str) else ""
    if "/" in name:
        provider = name.split("/", 1)[0].strip().lower()
        if provider and provider not in HOLDER_RETARGETABLE_PROVIDERS:
            return (
                f"model provider '{provider}' from --model/AGENTKIT_MODEL "
                "cannot be retargeted through the OpenAI-compatible key holder"
            )
    return None


def _resolve_key_mode(
    api_key: str | None,
    *,
    model: str | None,
    stub_transcript: str | None,
    upstream: str | None,
    insecure_key_in_worker: bool = False,
) -> str:
    """Resolve the credential mode; refuse non-retargetable configs by default."""
    if stub_transcript or os.environ.get("AGENTKIT_STUB_TRANSCRIPT"):
        # Stub-transcript runs make no model endpoint call, so no credential
        # is needed and the worker must never receive the real key.
        return KEY_MODE_NONE
    if not api_key:
        return KEY_MODE_NONE
    if insecure_key_in_worker:
        return KEY_MODE_INSECURE
    reason = _holder_retarget_refusal_reason(
        model=model,
        stub_transcript=stub_transcript,
        upstream=upstream,
    )
    if reason:
        raise EnvError(
            "refusing to start: model provider/config cannot be retargeted "
            f"through the key holder: {reason}; use --insecure-key-in-worker "
            "to explicitly opt into the legacy in-worker key path (tainted)"
        )
    return KEY_MODE_HOLDER


def _holder_env(run_dir: Path) -> dict[str, str]:
    """Construct the holder's minimal env with no inherited worker surface.

    No manager proxy/CA values, PYTHON* variables, AGENTKIT_* settings, or
    manager HOME are inherited.  HOME/XDG are fresh private directories under
    the run dir, constructed by the parent, so dotenv/config discovery cannot
    reach the manager's real home.
    """
    base = st.worker_env(
        os.environ,
        home_parent=run_dir,
        home_prefix=".holder-home-",
    )
    env = {
        k: v
        for k, v in base.items()
        if k in _HOLDER_ENV_KEEP or k in _HOLDER_PUBLIC_CONFIG_KEEP
    }
    forbidden_upper = {name.upper() for name in (*st.PROXY_ENV_NAMES, *st.CERT_ENV_NAMES)}
    for name in list(env):
        upper = name.upper()
        if (
            upper.startswith("PYTHON")
            or upper in forbidden_upper
            or st.is_secret_env_name(name)
        ):
            env.pop(name, None)
    if "AGENTKIT_API_BASE" in env:
        env["AGENTKIT_API_BASE"] = st.sanitize_api_base(env["AGENTKIT_API_BASE"])
    return env


_HOLDER_BOOTSTRAP = (
    "import ctypes, hashlib, os, sys\n"
    "PR_SET_DUMPABLE = 4\n"
    "PR_GET_DUMPABLE = 3\n"
    "_libc = ctypes.CDLL(None, use_errno=True)\n"
    "if int(_libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)) != 0:\n"
    "    raise SystemExit(2)\n"
    "if int(_libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0)) != 0:\n"
    "    raise SystemExit(2)\n"
    "fd = int(sys.argv[1])\n"
    "want = sys.argv[2]\n"
    "src = bytearray()\n"
    "while True:\n"
    "    chunk = os.read(fd, 65536)\n"
    "    if not chunk:\n"
    "        break\n"
    "    src.extend(chunk)\n"
    "os.close(fd)\n"
    "if hashlib.sha256(bytes(src)).hexdigest() != want:\n"
    "    raise SystemExit(126)\n"
    "g = {'__name__': '<agentkit-key-holder>', '__file__': '<sealed-memfd>'}\n"
    "exec(compile(bytes(src), '<sealed-memfd>', 'exec'), g)\n"
    "raise SystemExit(g['main'](sys.argv[3:]))\n"
)


def _holder_source_path() -> Path:
    """Return the install-tree key_holder.py path the manager reads."""
    return Path(__file__).parent / "key_holder.py"


def _path_writable_by_current_uid(path: Path, *, directory: bool = False) -> bool:
    """True when this UID can write the file, or write+search the directory."""
    mode = os.W_OK | (os.X_OK if directory else 0)
    try:
        return bool(os.access(path, mode))
    except (OSError, ValueError):
        # If writability cannot be established, surface degraded rather than
        # silently claiming the tree is read-only.
        return True


def _assess_holder_source_tree(package_root: Path | str) -> dict[str, Any]:
    """Report whether the holder source tree is same-UID writable.

    The memfd SHA-256 and seal are self-consistent only with the bytes read
    from this tree; they are not a trusted anchor.  A prior same-UID run can
    replace ``key_holder.py`` when the file or its containing package root is
    writable, so record that condition explicitly.  Editable installs are not
    refused: they proceed with degraded status and a stderr warning.
    """
    root = Path(package_root)
    src_path = root / "key_holder.py"
    writable_paths: list[str] = []
    if _path_writable_by_current_uid(src_path):
        writable_paths.append(str(src_path))
    if _path_writable_by_current_uid(root, directory=True):
        writable_paths.append(str(root))
    degraded = bool(writable_paths)
    return {
        "degraded": degraded,
        "status": "degraded" if degraded else "clean",
        "writable_path": writable_paths[0] if writable_paths else None,
        "writable_paths": writable_paths,
        "source_path": str(src_path),
        "package_root": str(root),
    }


def _holder_source_degradation_message(status: dict[str, Any] | None) -> str | None:
    if not isinstance(status, dict) or not status.get("degraded"):
        return None
    writable_paths = status.get("writable_paths")
    if isinstance(writable_paths, list) and writable_paths:
        path = ", ".join(str(item) for item in writable_paths)
    else:
        path = str(status.get("writable_path") or "<unknown>")
    return (
        "warning: holder source degraded: install tree is writable by the "
        f"current UID ({path}); a prior same-UID run could plant key_holder.py "
        "and the self-consistent SHA-256/memfd seal does not cover the "
        "writable tree"
    )


def _emit_holder_source_degradation(
    status: dict[str, Any] | None, *, stream: Any = None
) -> None:
    message = _holder_source_degradation_message(status)
    if not message:
        return
    target = sys.stderr if stream is None else stream
    try:
        target.write(message + "\n")
        target.flush()
    except Exception:  # noqa: BLE001 - warning must never abort holder spawn
        pass


def _holder_source_memfd() -> tuple[int, str]:
    """Copy holder source bytes from the install tree into a sealed memfd.

    The manager must never import the key_holder module (that would execute a
    worker-writable module in a key-bearing process).  It reads only
    ``Path(__file__).parent / "key_holder.py"``.  A same-UID writable file or
    package root is self-consistent with any planted bytes, so callers surface
    that as degraded status and a stderr warning instead of treating the memfd
    hash as a trusted anchor; a package root inside a worker-writable run
    worktree/repo is refused before this read.  The child still verifies the
    SHA-256 before executing the bytes from an isolated stdlib-only interpreter.
    """
    src_path = _holder_source_path()
    src = src_path.read_bytes()
    digest = hashlib.sha256(src).hexdigest()
    if not hasattr(os, "memfd_create"):
        raise EnvError("sealed holder launch requires Linux memfd_create")
    flags = int(getattr(os, "MFD_ALLOW_SEALING", 2))
    fd = int(os.memfd_create("agentkit-key-holder", flags))
    try:
        view = memoryview(src)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            import fcntl
        except ImportError as e:
            raise EnvError("sealed holder memfd requires fcntl") from e
        try:
            # F_ADD_SEALS(1033) with SEAL|SHRINK|GROW|WRITE.
            seal_result = fcntl.fcntl(fd, 1033, 1 | 2 | 4 | 8)
        except (OSError, ValueError) as e:
            raise EnvError(f"failed to seal holder memfd: {e}") from e
        if seal_result != 0:
            raise EnvError(
                f"failed to seal holder memfd: F_ADD_SEALS returned {seal_result!r}"
            )
        os.set_inheritable(fd, True)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd, digest


def _holder_command(
    *,
    upstream: str,
    secret_fd: int,
    ready_fd: int,
    control_fd: int,
    max_requests: int,
    max_bytes: int,
    wall_seconds: float,
    runs_dir: Path,
    run_id: str,
    code_fd: int | None = None,
    code_sha256: str | None = None,
) -> list[str]:
    """Build a stdlib-only, isolated holder command.

    The holder code is read from an inherited sealed memfd (or a verified
    source hash) and executed with ``-I -S -B``.  No repo, vendor, cwd, site,
    ``.pth`` or ``__pycache__`` path is placed on the holder's ``sys.path``.
    """
    return [
        os.path.realpath(sys.executable),
        "-I",
        "-S",
        "-B",
        "-c",
        _HOLDER_BOOTSTRAP,
        str(-1 if code_fd is None else int(code_fd)),
        str(code_sha256 or ""),
        "--upstream",
        str(upstream),
        "--secret-fd",
        str(secret_fd),
        "--ready-fd",
        str(ready_fd),
        "--control-fd",
        str(control_fd),
        "--max-requests",
        str(max_requests),
        "--max-bytes",
        str(max_bytes),
        "--wall-seconds",
        str(wall_seconds),
        "--runs-dir",
        str(runs_dir),
        "--run-id",
        run_id,
    ]


def _holder_restart_refused(run_dir: Path) -> bool:
    """True once a worker has started for this run: holders never restart."""
    try:
        status = _read_status_safe(run_dir)
    except OSError:
        return False
    if not isinstance(status, dict):
        return False
    return bool(status.get("worker_started")) or status.get("launch_state") == "started"


def _holder_meta_path(run_dir: Path) -> Path:
    return Path(run_dir) / HOLDER_META_FILE


def _read_holder_meta(run_dir: Path) -> dict | None:
    path = _holder_meta_path(run_dir)
    info = _lstat(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        return None
    try:
        data = read_json(path)
    except OSError:
        return None
    return data if isinstance(data, dict) else None


def _record_holder_meta(run_dir: Path, info: dict) -> None:
    try:
        atomic_write_json(_holder_meta_path(run_dir), st.redact_value(dict(info)))
    except OSError:
        pass


def _record_holder_status(store: RunStore, run_id: str, info: dict) -> None:
    run_dir = store.run_dir(run_id)
    mode = info.get("key_mode")
    if mode not in (KEY_MODE_HOLDER, KEY_MODE_HOLDER_VIA_SUPERVISOR):
        mode = KEY_MODE_HOLDER
    fields = {
        "key_mode": mode,
        "holder_pid": info.get("pid"),
        "holder_port": info.get("port"),
        "holder_url": info.get("base_url"),
        "holder_source_status": info.get("holder_source_status"),
        "holder_source_degraded": bool(info.get("holder_source_degraded")),
        "holder_source_writable_path": info.get("holder_source_writable_path"),
        "holder_source_writable_paths": info.get("holder_source_writable_paths"),
        "holder_source_warning": info.get("holder_source_warning"),
    }
    try:
        with run_lock(run_dir):
            if _read_terminal_fact(run_dir, run_id) is not None:
                return
            status = _read_status_safe(run_dir, run_id)
            if not isinstance(status, dict):
                return
            # Insecure opt-in is tainted monotic: never relabel it as holder.
            if status.get("key_mode") == KEY_MODE_INSECURE:
                return
            status.update(fields)
            _write_status_safe(run_dir, status)
    except OSError:
        pass


def _record_insecure_key_status(store: RunStore, run_id: str) -> None:
    run_dir = store.run_dir(run_id)
    fields = {
        "key_mode": KEY_MODE_INSECURE,
        "key_mode_tainted": True,
        "key_mode_warning": _INSECURE_KEY_WARNING,
        "warning": _INSECURE_KEY_WARNING,
    }
    try:
        with run_lock(run_dir):
            if _read_terminal_fact(run_dir, run_id) is not None:
                return
            status = _read_status_safe(run_dir, run_id)
            if not isinstance(status, dict):
                return
            status.update(fields)
            _write_status_safe(run_dir, status)
    except OSError:
        pass


def _terminate_holder_process(proc: subprocess.Popen | None) -> None:
    """Best-effort stop of a holder Popen owned by this process."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.terminate()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=1.0)
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.kill()
        proc.wait(timeout=1.0)
    except Exception:  # noqa: BLE001
        pass


def _terminate_holder(run_dir: Path) -> bool:
    """Stop the run's holder process (identity-checked) if it is still alive."""
    run_dir = Path(run_dir)
    meta = _read_holder_meta(run_dir)
    if not isinstance(meta, dict):
        return False
    pid = meta.get("pid")
    start = meta.get("pid_start_time")
    if not st.pid_alive(pid):
        return False
    # A copied or forged holder.json must never signal another process.
    # Production holders carry --runs-dir/--run-id in argv, so kill authority
    # is tied to this exact run instead of to a worker-writable pid field.
    if not _process_owned_by_run(
        pid,
        run_dir,
        run_id=run_dir.name,
        allow_unknown=False,
        follow_ancestors=False,
    ):
        return False
    if not st.pid_start_matches(pid, start):
        return False
    try:
        os.kill(int(pid), signal.SIGTERM)
    except (OSError, ValueError, OverflowError):
        return False
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and st.pid_alive(pid):
        time.sleep(0.01)
    if st.pid_alive(pid):
        _kill_worker(pid, start, run_id=run_dir.name, run_dir=run_dir)
    return True


def _holder_mode_enabled(
    api_key: str | None,
    brief: dict,
    *,
    insecure_key_in_worker: bool = False,
) -> bool:
    """Compatibility predicate: True only when holder policy is properly usable."""
    if not api_key or insecure_key_in_worker:
        return False
    if not isinstance(brief, dict):
        return False
    if brief.get("stub_transcript") or os.environ.get("AGENTKIT_STUB_TRANSCRIPT"):
        return False
    model = brief.get("model") or os.environ.get("AGENTKIT_MODEL") or ""
    upstream = os.environ.get("AGENTKIT_API_BASE") or ""
    return (
        _holder_retarget_refusal_reason(
            model=model,
            stub_transcript=brief.get("stub_transcript"),
            upstream=upstream,
        )
        is None
    )


def _ensure_loopback_no_proxy(env: dict[str, str]) -> None:
    """Keep the worker's model client off the manager proxy for 127.0.0.1."""
    existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
    parts = [p.strip() for p in str(existing).split(",") if p.strip()]
    for host in ("127.0.0.1", "localhost"):
        if host not in parts:
            parts.append(host)
    value = ",".join(parts)
    has_proxy = any(name in env for name in st.PROXY_ENV_NAMES if name not in ("NO_PROXY", "no_proxy"))
    if value and (has_proxy or "NO_PROXY" in env or "no_proxy" in env):
        env["NO_PROXY"] = value
        env["no_proxy"] = value


def _read_ready_pipe(fd: int, timeout: float = 5.0) -> dict:
    try:
        ready, _, _ = select.select([fd], [], [], max(0.0, timeout))
    except OSError:
        ready = []
    if not ready:
        raise EnvError("key holder did not become ready")
    buf = bytearray()
    try:
        while len(buf) < 65536:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf.extend(chunk)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        data = json.loads(bytes(buf).decode("utf-8", errors="replace"))
    except (ValueError, UnicodeError) as e:
        raise EnvError(f"key holder returned invalid ready message: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("port"), int):
        raise EnvError("key holder ready message missing port")
    return data


def _holder_sys_path_entry_allowed(entry: object) -> bool:
    if not isinstance(entry, str) or not entry or not os.path.isabs(entry):
        return False
    try:
        resolved = os.path.realpath(entry)
    except (OSError, ValueError):
        return False
    base_prefix = os.path.realpath(sys.base_prefix)
    repo_root = os.path.realpath(str(Path(__file__).resolve().parents[1]))
    lowered_parts = {part.lower() for part in Path(resolved).parts}
    if lowered_parts & {"vendor", "worktree", "worktrees"}:
        return False
    if resolved == repo_root or resolved.startswith(repo_root + os.sep):
        return False
    if resolved == base_prefix or resolved.startswith(base_prefix + os.sep):
        return True
    return False


def _holder_tracer_pid(pid: int) -> int | None:
    try:
        with open(
            f"/proc/{int(pid)}/status", "r", encoding="ascii", errors="replace"
        ) as fh:
            for line in fh:
                if line.startswith("TracerPid:"):
                    return int(line.split(":", 1)[1].strip())
    except (OSError, TypeError, ValueError):
        return None
    return None


def _validate_holder_ready(ready: dict, holder_pid: int) -> None:
    if ready.get("ready") != "HOLDER_READY" or ready.get("sealed") is not True:
        raise EnvError(
            "key holder did not complete its seal handshake before startup"
        )
    sys_path = ready.get("sys_path")
    if (
        not isinstance(sys_path, list)
        or not sys_path
        or not all(_holder_sys_path_entry_allowed(entry) for entry in sys_path)
    ):
        raise EnvError("key holder sys.path is not stdlib-only")
    tracer_pid = _holder_tracer_pid(holder_pid)
    if tracer_pid != 0:
        raise EnvError(f"key holder is traced (TracerPid={tracer_pid!r})")


def _holder_supervisor_spec(store: RunStore, api_key: str | None) -> dict:
    """Describe the terminal supervisor subprocess for stdlib-only holder code."""
    allowed = bool(st.key_handoff_allowed())
    refused = bool(api_key) and not allowed
    cmd = st.isolated_python_command(
        "agentkit.cli:main",
        ["supervise", "--once", "--runs-dir", str(store.runs_dir)],
    )
    try:
        env = duty._supervisor_subprocess_env(None, home_parent=store.runs_dir)
    except Exception:  # noqa: BLE001 - best effort; holder hook is non-critical
        env = st.worker_env(
            os.environ,
            home_parent=store.runs_dir,
            home_prefix=".supervisor-home-",
        )
    proxy_credentials = st.proxy_credentials()
    proxy_credentials.update(st.get_process_proxy_credentials())
    return {
        "cmd": cmd,
        "env": env,
        "key_handoff_allowed": allowed,
        "key_handoff_refused": refused,
        "proxy_credentials": proxy_credentials,
    }


def _spawn_holder(
    store: RunStore,
    run_id: str,
    *,
    api_key: str,
    upstream: str,
    brief: dict,
    caller_token: str | None = None,
    pinned_model: str | None = None,
    max_tokens_cap: int | None = None,
    key_via_supervisor: bool = False,
) -> tuple[subprocess.Popen, dict, int]:
    """Start the sibling holder before the worker and return its control pipe.

    K1 two-stage handshake: the secret pipe starts EMPTY; the holder seals
    itself, verifies TracerPid, starts listening, and writes HOLDER_READY; only
    then does the manager write the credential into the pipe.
    """
    run_dir = store.run_dir(run_id)
    trust_brief = dict(brief) if isinstance(brief, dict) else {}
    try:
        persisted_brief = read_json(run_dir / "brief.json")
    except Exception:  # noqa: BLE001 - trust check must remain fail-closed
        persisted_brief = None
    if isinstance(persisted_brief, dict):
        for name in ("worktree", "repo"):
            if not trust_brief.get(name):
                trust_brief[name] = persisted_brief.get(name)
    if _holder_package_root_inside_worker_writable(store, run_id, trust_brief):
        raise EnvError(
            "refusing key holder: package install tree is inside the "
            "worker-writable run worktree/repo"
        )
    if _holder_restart_refused(run_dir):
        raise EnvError(
            "refusing to restart the key holder after this run's worker has started"
        )
    holder_source_status = _assess_holder_source_tree(_holder_source_path().parent)
    _emit_holder_source_degradation(holder_source_status)
    if not caller_token:
        caller_token = "agentkit-holder-" + secrets.token_urlsafe(32)
    raw_proxies: dict[str, str] = {}
    for name in st.PROXY_ENV_NAMES:
        if name in ("NO_PROXY", "no_proxy"):
            continue
        value = os.environ.get(name)
        if isinstance(value, str) and value:
            raw_proxies[name] = value
    # A supervisor spawned through the holder receives a sanitized environment;
    # authenticated proxy credentials arrive over a private pipe and live in
    # process memory.  Overlay them here so the next holder is not keyless at
    # the proxy (which surfaced as an upstream 502).
    for name, value in st.get_process_proxy_credentials().items():
        if name in st.PROXY_ENV_NAMES and isinstance(value, str) and value:
            raw_proxies[name] = value

    step_limit = brief.get("step_limit") if isinstance(brief, dict) else None
    try:
        step_limit_i = int(step_limit or DEFAULT_STEP_LIMIT)
    except (TypeError, ValueError, OverflowError):
        step_limit_i = DEFAULT_STEP_LIMIT
    max_requests = max(32, step_limit_i * 2 + 16)
    wall_s = brief.get("wall_limit_s") if isinstance(brief, dict) else None
    try:
        wall_seconds = max(5.0, float(wall_s or DEFAULT_WALL_MINUTES * 60.0) + 30.0)
    except (TypeError, ValueError, OverflowError):
        wall_seconds = max(5.0, DEFAULT_WALL_MINUTES * 60.0 + 30.0)

    secret_payload = json.dumps(
        {
            "api_key": api_key,
            "holder_token": caller_token,
            "proxies": raw_proxies,
            "pinned_model": pinned_model,
            "max_tokens_cap": max_tokens_cap,
            "supervisor": _holder_supervisor_spec(store, api_key),
        },
        separators=(",", ":"),
    ).encode("utf-8")

    code_fd, code_sha = _holder_source_memfd()
    secret_r, secret_w = os.pipe()
    ready_r, ready_w = os.pipe()
    ctrl_r, ctrl_w = os.pipe()
    proc: subprocess.Popen | None = None
    try:
        holder_env = _holder_env(run_dir)
        holder_cmd = _holder_command(
            upstream=str(upstream),
            secret_fd=secret_r,
            ready_fd=ready_w,
            control_fd=ctrl_r,
            max_requests=max_requests,
            max_bytes=_HOLDER_DEFAULT_MAX_BYTES,
            wall_seconds=wall_seconds,
            runs_dir=store.runs_dir,
            run_id=run_id,
            code_fd=code_fd,
            code_sha256=code_sha,
        )
        try:
            proc = _spawn_detached(
                holder_cmd,
                "/",
                holder_env,
                run_dir / "holder.log",
                pass_fds=(code_fd, secret_r, ready_w, ctrl_r),
            )
        finally:
            for fd in (code_fd, secret_r, ready_w, ctrl_r):
                try:
                    os.close(fd)
                except OSError:
                    pass
        try:
            ready = _read_ready_pipe(ready_r)
        except BaseException:
            _terminate_holder_process(proc)
            raise
        try:
            _validate_holder_ready(ready, proc.pid)
        except BaseException:
            _terminate_holder_process(proc)
            try:
                os.close(secret_w)
            except OSError:
                pass
            secret_w = -1
            raise
        # HOLDER_READY was sent only after the holder sealed and checked
        # TracerPid.  Now, and only now, send the credential over the pipe.
        view = memoryview(secret_payload)
        while view:
            written = os.write(secret_w, view)
            view = view[written:]
        try:
            os.close(secret_w)
        except OSError:
            pass
        secret_w = -1
        info = {
            "pid": proc.pid,
            "pid_start_time": st.process_start_time(proc.pid),
            "port": int(ready["port"]),
            "base_url": str(ready.get("base_url") or f"http://127.0.0.1:{ready['port']}"),
            "key_mode": (
                KEY_MODE_HOLDER_VIA_SUPERVISOR
                if key_via_supervisor
                else KEY_MODE_HOLDER
            ),
            "ready": str(ready.get("ready") or ""),
            "sealed": bool(ready.get("sealed")),
            "sys_path": list(ready.get("sys_path") or []),
            "holder_code_origin": str(ready.get("holder_code_origin") or ""),
            "holder_source_status": holder_source_status["status"],
            "holder_source_degraded": bool(holder_source_status["degraded"]),
            "holder_source_writable_path": holder_source_status["writable_path"],
            "holder_source_writable_paths": list(
                holder_source_status["writable_paths"]
            ),
            "holder_source_warning": _holder_source_degradation_message(
                holder_source_status
            ),
        }
        _record_holder_meta(run_dir, info)
        _record_holder_status(store, run_id, info)
        return proc, info, ctrl_w
    except BaseException:
        try:
            os.close(ready_r)
        except OSError:
            pass
        if secret_w >= 0:
            try:
                os.close(secret_w)
            except OSError:
                pass
        try:
            os.close(ctrl_w)
        except OSError:
            pass
        if proc is not None:
            _terminate_holder_process(proc)
        raise


def _register_worker_pid(store: RunStore, run_id: str) -> None:
    """Write our own pid/start-time immediately.

    ``run start`` normally records the popped pid, but the manager can be
    SIGKILLed right after spawning this process (issue #65).  Registering from
    inside the worker closes that race so the guardian always has a pid to
    supervise and the run is never mistaken for "never launched" while alive.
    """
    run_dir = store.run_dir(run_id)
    try:
        with run_lock(run_dir):
            if _read_terminal_fact(run_dir, run_id) is not None:
                return
            status = _read_status_safe(run_dir, run_id)
            if not isinstance(status, dict) or status.get("state") != "running":
                return
            status["pid"] = os.getpid()
            # Always record *our own* start time.  When a sandbox wrapper
            # (bwrap) sits between the manager and the worker, the manager may
            # initially write the wrapper PID; overwriting both fields keeps
            # pid+start-time a consistent identity for the real worker.
            status["pid_start_time"] = st.process_start_time(os.getpid())
            # Registration is now definitively complete: recovery must never
            # treat this run as "never started" and spawn a second worker.
            # Record the actual spawn clock too (issue #75): the initial
            # started_at may predate slow worktree creation.
            if _finite_timestamp(status.get("worker_started_at")) is None:
                spawned_at = now()
                status["worker_started_at"] = spawned_at
                if not status.get("worker_started"):
                    status["started_at"] = spawned_at
            status["launch_state"] = LAUNCH_STATE_STARTED
            status["worker_started"] = True
            _write_status_safe(run_dir, status)
    except OSError:
        pass


def worker_main(
    runs_dir: Path,
    run_id: str,
    api_key_fd: int | None = None,
    model_proxy_fd: int | None = None,
) -> int:
    global _WORKER_REAP_ENABLED, _WORKER_KEY_STATE, _WORKER_HOLDER_MODE
    # Defense in depth: argv-based package-import hardening and the -I -S
    # bootstrap already ran, but never allow secret-fd handling before dumpable=0.
    if api_key_fd is not None or model_proxy_fd is not None:
        st.disable_dumpable()
    # Adopt orphaned double-fork/setsid survivors so _finalize can kill them
    # before publishing terminal status (issue #73).
    st.set_child_subreaper(True)
    _WORKER_REAP_ENABLED = True
    st.ensure_vendor_on_path()
    store = RunStore(runs_dir)
    run_dir = store.run_dir(run_id)
    # A worker-writable status.json is only a projection.  A manually
    # restarted worker must never re-enter the agent loop when durable
    # terminal evidence already exists (the immutable terminal fact, a
    # terminal journal event, or a durable patch).  Check this before
    # registering our pid or otherwise mutating the run directory.
    terminal_fact = _read_terminal_fact(run_dir, run_id)
    if terminal_fact is not None:
        durable_terminal = _terminal_status_from_fact(
            terminal_fact, _read_status_safe(run_dir, run_id)
        )
    else:
        durable_terminal = _infer_terminal_status(run_dir, run_id)
    if durable_terminal is not None:
        state = durable_terminal.get("state") or "failed"
        print(
            f"refusing to restart terminal run {run_id}: state={state}",
            file=sys.stderr,
            flush=True,
        )
        return 1
    _register_worker_pid(store, run_id)
    brief = read_json(run_dir / "brief.json")
    if brief is None:
        print(f"missing brief.json in {run_dir}", file=sys.stderr)
        return 1
    status_snapshot = _read_status_safe(run_dir, run_id) or {}
    if status_snapshot.get("state") in ("done", "failed"):
        # A guardian/recovery may have declared this run dead before our
        # startup completed; never run a worker for an already-terminal run.
        return 0
    started_at = float(status_snapshot.get("started_at") or now())

    # Authoritative mode comes from the manager-written status file, never
    # from an environment spelling that a caller might smuggle in.
    holder_mode = status_snapshot.get("key_mode") in (
        KEY_MODE_HOLDER,
        KEY_MODE_HOLDER_VIA_SUPERVISOR,
    )
    _WORKER_HOLDER_MODE = holder_mode
    # In holder mode the worker has no real credential: the dummy key is a
    # placeholder replaced by the holder on the upstream leg.  Preserve the
    # legacy fd path only for non-holder runs.
    if holder_mode:
        api_key = None
        proxy_credentials: dict[str, str] = {}
        st.clear_process_api_key()
        env_snapshot = st.sanitize_child_env(os.environ)
        model_env = st.model_client_env(env_snapshot, proxy_credentials)
        holder_caller = os.environ.get("AGENTKIT_HOLDER_CALLER") or ""
        model_env["AGENTKIT_API_KEY"] = holder_caller or _HOLDER_DUMMY_KEY
    else:
        # The API key arrives over a private pipe fd (never via env), is held
        # only in process memory, and is closed before any bash child can run.
        api_key = _read_api_key_fd(api_key_fd) or _api_key_from(os.environ)
        proxy_credentials = st.read_proxy_credentials_fd(model_proxy_fd)
        # Direct-spawn fallback: capture authenticated proxy env for the model
        # client, but never forward it into shell/Docker command environments.
        for _name, _value in st.proxy_credentials(os.environ).items():
            proxy_credentials.setdefault(_name, _value)
        st.set_process_api_key(api_key)
        st.harden_if_credentials()
        # env vars for mini's LitellmModel / minimal client are read before
        # scrubbing.  The sanitized snapshot never carries raw proxy
        # credentials; model_env is a separate model-client-only copy.
        env_snapshot = st.sanitize_child_env(os.environ)
        if api_key and not _api_key_from(env_snapshot):
            env_snapshot["AGENTKIT_API_KEY"] = api_key
        model_env = st.model_client_env(env_snapshot, proxy_credentials)
    proxy_credentials = None
    # Drop the immutable string local; the canonical copy is now a zeroable
    # bytearray in store and model clients copy it into their own buffers.
    api_key = None
    _WORKER_KEY_STATE = {
        "api_key": None,
        "model": None,
        "env_snapshot": env_snapshot,
    }
    if brief.get("model"):
        os.environ.setdefault("AGENTKIT_MODEL", brief["model"])

    environment = brief.get("environment")
    if not isinstance(environment, dict):
        environment = None
    docker_mode = _is_docker_environment(environment)
    cfg = _load_mini_agent_config(environment)
    model_cfg = dict(cfg.get("model") or {})
    env_cfg = dict(cfg.get("environment") or {})

    try:
        model = build_model(
            brief,
            model_env,
            model_cfg=model_cfg if docker_mode else None,
            apply_model_config=docker_mode,
        )
        # The model client now owns its own zeroable key buffer and proxy
        # config.  Remove credential strings from both env dicts.
        for name in ("AGENTKIT_API_KEY", "OPENAI_API_KEY"):
            env_snapshot.pop(name, None)
            model_env.pop(name, None)
        model_env = None
        if _WORKER_KEY_STATE is not None:
            _WORKER_KEY_STATE["model"] = model
    except ModelError as e:
        _print_redacted_exc()
        _fail(store, run_id, "model_error", str(e))
        return 0
    except Exception as e:  # noqa: BLE001
        _print_redacted_exc()
        _fail(store, run_id, "crash", f"model setup failed: {e}")
        return 0

    # Scrub secrets from the worker's own environment BEFORE any bash child runs.
    # LocalEnvironment merges os.environ at execute time; DockerEnvironment
    # forwards named variables from os.environ at execute time. The model client
    # has already captured its credentials.
    scrub_env()

    docker_env = None
    docker_cleaned = False

    def cleanup_docker() -> None:
        nonlocal docker_cleaned
        if docker_env is None or docker_cleaned:
            return
        docker_cleaned = True
        cid = getattr(docker_env, "container_id", None)
        exe = None
        try:
            exe = docker_env.config.executable
        except Exception:  # noqa: BLE001
            pass
        _remove_recorded_container(
            run_dir,
            container_id=str(cid) if cid else None,
            executable=str(exe) if exe else _docker_executable_from_spec(environment),
        )
        # We did the synchronous removal ourselves; clear the vendor object's
        # id so DockerEnvironment.__del__ does not launch a second async cleanup.
        try:
            docker_env.container_id = None
        except Exception:  # noqa: BLE001
            pass

    try:
        if docker_mode:
            from minisweagent.environments.docker import DockerEnvironment

            try:
                docker_kwargs = _docker_environment_kwargs(environment, env_cfg, env_snapshot, brief=brief)
                docker_env = DockerEnvironment(**docker_kwargs)
            except EnvError as e:
                _print_redacted_exc()
                _fail(store, run_id, "env_error", str(e))
                return 3
            except Exception as e:  # noqa: BLE001
                _print_redacted_exc()
                _fail(store, run_id, "env_error", _docker_error_detail(e))
                return 3

            cid = str(getattr(docker_env, "container_id", "") or "").strip()
            exe = None
            try:
                exe = docker_env.config.executable
            except Exception:  # noqa: BLE001
                pass
            exe = str(exe or _docker_executable_from_spec(environment))
            _write_container_record(
                run_dir,
                container_id=cid,
                executable=exe,
                image=environment["image"],
                cwd=environment.get("cwd") or DEFAULT_DOCKER_CWD,
            )
            _update_running(store, run_id, container_id=cid, environment="docker")
            env_obj = docker_env
        else:
            worktree = brief["worktree"]
            env_obj = _make_local_environment(worktree, env_cfg, run_dir)

        agent, _model_cfg, _env_cfg = _make_supervised_agent(
            store,
            run_id,
            model,
            None,
            brief.get("task", ""),
            True,
            configuration=cfg,
        )
        status_now = _read_status_safe(run_dir, run_id) or {}
        try:
            agent._ak_started_at = float(status_now.get("started_at", started_at))
        except (TypeError, ValueError, OverflowError):
            agent._ak_started_at = started_at
        agent.env = env_obj

        task = brief.get("task", "")
        if brief.get("target_files"):
            task = f"{task}\n\nHint: focus on these files: {', '.join(brief['target_files'])}"
        agent.extra_template_vars |= {"task": task}

        try:
            info = agent.run(task)
        except Exception as e:  # noqa: BLE001
            cleanup_docker()
            _print_redacted_exc()
            reason = "model_error" if _is_model_exception(e) else "crash"
            # Persist/redact while the key is still available to the redactor;
            # _fail -> _finalize then releases it before publishing status.
            _safe_save_trajectory(agent, run_dir)
            _fail(store, run_id, reason, f"{type(e).__name__}: {e}")
            return 0

        # Clean up before the terminal status becomes visible so a reader that
        # sees done/failed can rely on the container already being gone.
        cleanup_docker()
        _safe_save_trajectory(agent, run_dir)

        exit_status = info.get("exit_status", "") if isinstance(info, dict) else ""
        submission = info.get("submission", "") if isinstance(info, dict) else ""
        step = agent.n_calls

        if exit_status == "Submitted":
            _append_event_safe(run_dir, "submitted", None)
            if docker_mode:
                patch_text = "" if submission is None else str(submission)
                try:
                    patch_path = run_dir / "patch.diff"
                    patch_path.write_text(patch_text, encoding="utf-8")
                except OSError as e:
                    _fail(store, run_id, "crash", f"cannot write patch.diff: {e}", step=step)
                    return 0
                if not patch_text.strip():
                    _fail(
                        store,
                        run_id,
                        "empty_submission",
                        "agent submitted but submission is empty",
                        step=step,
                        files=[],
                        diffstat="",
                    )
                    return 0
                metadata = _patch_metadata_from_text(patch_text)
                _finalize(
                    store,
                    run_id,
                    "done",
                    None,
                    "done",
                    None,
                    step=step,
                    patch=str(patch_path.resolve()),
                    files=metadata["files"],
                    diffstat=metadata["diffstat"],
                    submission_len=len(patch_text),
                )
                return 0

            worktree = brief["worktree"]
            try:
                extracted = extract_patch(Path(worktree), brief["base_sha"])
            except Exception as e:  # noqa: BLE001
                _print_redacted_exc()
                detail = st.redact_text(f"patch extraction failed: {e}")
                (run_dir / "extract_error.txt").write_text(detail + "\n", encoding="utf-8")
                _fail(store, run_id, "crash", detail, step=step)
                return 0
            patch_text = str(extracted["patch"])
            files = [str(x) for x in extracted["files"]]
            diffstat = str(extracted["diffstat"])
            try:
                patch_path = run_dir / "patch.diff"
                patch_path.write_text(patch_text, encoding="utf-8")
            except OSError as e:
                _fail(store, run_id, "crash", f"cannot write patch.diff: {e}", step=step)
                return 0
            if not patch_text.strip():
                _fail(
                    store,
                    run_id,
                    "empty_submission",
                    "agent submitted but worktree diff is empty",
                    step=step,
                    files=[],
                    diffstat="",
                )
                return 0
            _finalize(
                store,
                run_id,
                "done",
                None,
                "done",
                None,
                step=step,
                patch=str(patch_path.resolve()),
                files=files,
                diffstat=diffstat,
                submission_len=len(submission or ""),
            )
            return 0

        # Non-submitted terminal conditions from mini's loop.
        if exit_status == "LimitsExceeded":
            _fail(store, run_id, "step_limit", f"step limit reached ({DEFAULT_STEP_LIMIT})", step=step)
        elif exit_status == "TimeExceeded":
            _fail(store, run_id, "wall_limit", "wall time limit reached", step=step)
        elif exit_status == "RepeatedFormatError":
            _fail(store, run_id, "model_error", "repeated format errors from model", step=step)
        elif exit_status in ("UserInterruption", "NeedsInput"):
            _fail(store, run_id, "needs_input", f"agent stopped: {exit_status}", step=step)
        elif exit_status == "Submitted":
            pass
        else:
            _fail(store, run_id, "crash", f"agent exited with status {exit_status!r}", step=step)
        return 0
    finally:
        cleanup_docker()


def _is_model_exception(e: BaseException) -> bool:
    if isinstance(e, ModelError):
        return True
    mod = type(e).__module__ or ""
    root = mod.split(".")[0]
    return root in {
        "litellm",
        "openai",
        "httpx",
        "requests",
        "urllib",
        "urllib3",
        "aiohttp",
        "httpcore",
        "http",
    }


def _safe_save_trajectory(agent, run_dir: Path) -> None:
    path = run_dir / "trajectory.json"
    try:
        agent.save(path)
    except Exception:  # noqa: BLE001
        _print_redacted_exc()
    finally:
        st.redact_file(path)


# ---------------------------------------------------------------------------
# guardian (detached wall-clock killer + dead-pid watcher)
# ---------------------------------------------------------------------------

def _status_pid_start(status: dict) -> object:
    """Read the recorded process start time, tolerating alias field names."""
    for key in ("pid_start_time", "pid_start_ticks", "process_start_time"):
        if key in status:
            return status.get(key)
    return None


def _worker_pid_state(status: dict) -> str:
    """Classify the recorded worker pid: missing/gone/reused/alive.

    A live pid whose kernel start time differs from the recorded one is a
    recycled pid: the original worker is gone, but the current process is a
    stranger and must never be signalled.
    """
    pid = status.get("pid")
    if pid is None:
        return "missing"
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return "gone"
    if not pid_alive(pid):
        return "gone"
    recorded = _status_pid_start(status)
    if recorded is not None and not isinstance(recorded, bool):
        try:
            expected = int(recorded)
        except (TypeError, ValueError, OverflowError):
            expected = None
        if expected is not None:
            try:
                current = st.process_start_time(pid)
            except Exception:  # noqa: BLE001 - /proc unreadable
                current = None
            if current is not None and current != expected:
                return "reused"
    return "alive"


CORRUPT_STATUS_GRACE_S = 1.0


def _brief_wall_limit_s(brief: dict) -> int:
    """Best-effort wall limit (seconds) from a run brief.

    ``wall_minutes`` is the canonical manager input; legacy/synthetic briefs
    may only carry ``wall_limit_s``.
    """
    if not isinstance(brief, dict):
        return 0
    minutes = brief.get("wall_minutes")
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool):
        try:
            value = float(minutes)
        except (TypeError, ValueError, OverflowError):
            value = 0.0
        if math.isfinite(value) and value > 0:
            return max(1, int(round(value * 60.0)))
    seconds = brief.get("wall_limit_s")
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
        try:
            value = float(seconds)
        except (TypeError, ValueError, OverflowError):
            value = 0.0
        if math.isfinite(value) and value > 0:
            return max(1, int(round(value)))
    return 0


def _best_effort_run_start(run_dir: Path, status_path: Path) -> float:
    """Recover an approximate wall-clock start from events or file mtimes.

    Every candidate is bounded by the manager-owned run creation time: a
    worker-writable status mtime (truncated status, utime, or a hardlink to an
    older run) must never pull the wall origin years into the past.  Invalid
    candidates are rejected; the manager bound is the fallback.
    """
    run_dir = Path(run_dir)
    status_path = Path(status_path)
    lower = _manager_run_lower_bound(run_dir)
    events_path = run_dir / "events.jsonl"
    candidates: list[float] = []
    try:
        with open(events_path, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(25):
                line = f.readline()
                if not line:
                    break
                try:
                    obj = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(obj, dict):
                    ts = _bounded_start_candidate(
                        obj.get("ts"), lower_bound=lower
                    )
                    if ts is not None:
                        candidates.append(ts)
                        break
    except OSError:
        pass
    events_mtime = _plausible_start_mtime(events_path, lower_bound=lower)
    if events_mtime is not None:
        candidates.append(events_mtime)
    status_mtime = _plausible_start_mtime(
        status_path, lower_bound=lower, require_single_link=True
    )
    if status_mtime is not None:
        candidates.append(status_mtime)
    if candidates:
        # Earliest valid origin: best-effort wall enforcement must not
        # under-count elapsed time when any timestamp/mtime survived.
        return min(candidates)
    if lower is not None:
        return lower
    return now()


def _read_events_objects(run_dir: Path) -> list[dict]:
    path = Path(run_dir) / "events.jsonl"
    info = _lstat(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        return []
    events: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (TypeError, ValueError, RecursionError):
                    continue
                if isinstance(obj, dict):
                    events.append(obj)
    except OSError:
        pass
    return events


def _infer_terminal_status(run_dir: Path, run_id: str) -> dict | None:
    """Recover a terminal state from durable artifacts after status corruption.

    The journal and a non-empty patch are independent evidence of a run that
    already reached a terminal state.  Cancel must not overwrite such a run
    with a fresh failed/crash card (issue #99).
    """
    terminal = None
    # First terminal fact wins, never last: appended forgeries after the
    # original terminal event must not promote a failed run to done (M4).
    for event in _read_events_objects(run_dir):
        kind = event.get("kind")
        if kind == "terminal":
            state = event.get("state")
            if state in ("done", "failed"):
                terminal = {
                    "state": state,
                    "reason": event.get("reason"),
                    "ts": event.get("ts"),
                }
            break
        elif kind in ("done", "failed", "cancelled"):
            state = "failed" if kind == "cancelled" else kind
            reason = event.get("reason")
            if kind == "cancelled" and not reason:
                reason = "cancelled"
            terminal = {"state": state, "reason": reason, "ts": event.get("ts")}
            break
    if terminal is not None:
        out: dict[str, object] = {
            "run_id": run_id,
            "state": terminal["state"],
            "reason": terminal.get("reason") if terminal["state"] == "failed" else None,
        }
        ts = _finite_timestamp(terminal.get("ts"))
        if ts is not None and ts > 0:
            out["started_at"] = ts
            out["finished_at"] = ts
        if terminal["state"] == "done":
            patch = Path(run_dir) / "patch.diff"
            pinfo = _lstat(patch)
            if pinfo is not None and stat.S_ISREG(pinfo.st_mode):
                out["patch"] = str(patch.resolve())
        return out
    # A non-empty patch.diff is written only on the success path.  It is
    # durable evidence that a done run existed even if status and events were
    # corrupted/deleted afterwards.
    patch = Path(run_dir) / "patch.diff"
    pinfo = _lstat(patch)
    if pinfo is not None and stat.S_ISREG(pinfo.st_mode) and pinfo.st_size > 0:
        try:
            text = patch.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if text.strip():
            return {
                "run_id": run_id,
                "state": "done",
                "reason": None,
                "patch": str(patch.resolve()),
            }
    return None


def _recover_corrupt_guardian_status(run_dir: Path, run_id: str, pid: int) -> dict:
    """Build a running status for an adopted worker when status.json is bad."""
    brief = read_json(run_dir / "brief.json") or {}
    started = _best_effort_run_start(run_dir, run_dir / "status.json")
    return {
        "run_id": run_id,
        "state": "running",
        "step": 0,
        "elapsed_s": 0,
        "wall_limit_s": _brief_wall_limit_s(brief),
        "reason": None,
        "pid": pid,
        "pid_start_time": st.process_start_time(pid),
        "started_at": started,
        "worker_started_at": started,
        "launch_state": LAUNCH_STATE_STARTED,
        "worker_started": True,
    }


def _guardian_trusted_wall_s(brief: dict, arg_value: object = None) -> int:
    """Wall limit from manager argv, else the manager-written brief.

    Worker-writable ``status.json`` is deliberately never consulted here.
    A guardian launched directly by legacy tests has no argv value and falls
    back to the brief; manager-spawned guardians always receive explicit argv.
    """
    if arg_value is not None and not isinstance(arg_value, bool):
        try:
            return max(0, int(arg_value))
        except (TypeError, ValueError, OverflowError):
            return 0
    return _brief_wall_limit_s(brief if isinstance(brief, dict) else {})


def _guardian_trusted_started_at(
    run_dir: Path, brief: dict, arg_value: object = None
) -> float:
    """Wall-clock origin from manager argv, else manager-written evidence.

    ``status.json`` and its mtime are never candidates: they are worker
    writable.  Direct legacy guardian invocations fall back to manager-written
    brief timestamps and then to run-dir artifact mtimes.
    """
    if arg_value is not None and not isinstance(arg_value, bool):
        ts = _plausible_start_timestamp(arg_value)
        if ts is not None:
            return ts
    if isinstance(brief, dict):
        for key in ("registered_at", "created_at"):
            ts = _plausible_start_timestamp(brief.get(key))
            if ts is not None:
                return ts
    candidates: list[float] = []
    for name in ("events.jsonl", "brief.json"):
        mtime = _plausible_mtime(run_dir / name)
        if mtime is not None:
            candidates.append(mtime)
    if candidates:
        return min(candidates)
    return now()


def _guardian_legacy_synthetic_clock(
    run_dir: Path, brief: dict, status: dict
) -> tuple[int, float] | None:
    """Legacy synthetic-fixture compatibility only.

    Some historical direct ``guardian_main`` tests construct a bare run dir
    with no manager argv, no events file, no manager provenance in brief.json
    and a status.json whose recorded pid identity is already mismatched.  Keep
    that narrow compatibility shim so those tests retain their old wall-clock
    assertion.  A real manager-spawned guardian always has argv values, and
    normal run directories carry brief provenance/events, so this cannot make
    status.json authoritative for production runs.
    """
    if not isinstance(status, dict) or not isinstance(brief, dict):
        return None
    if any(k in status for k in ("launch_state", "worker_started", "worker_started_at")):
        return None
    if any(k in brief for k in ("registered_at", "created_at", "wall_limit_s")):
        return None
    if _lstat(run_dir / "events.jsonl") is not None:
        return None
    if _worker_pid_state(status) != "reused":
        return None
    raw_wall = status.get("wall_limit_s")
    if isinstance(raw_wall, bool) or not isinstance(raw_wall, (int, float)):
        return None
    try:
        wall = int(raw_wall)
    except (TypeError, ValueError, OverflowError):
        return None
    if wall <= 0:
        return None
    started = _plausible_start_timestamp(status.get("started_at"))
    if started is None:
        return None
    return wall, started


def guardian_main(
    runs_dir: Path,
    run_id: str,
    *,
    trusted_wall_s: int | None = None,
    trusted_started_at: float | None = None,
) -> int:
    store = RunStore(runs_dir)
    run_dir = store.run_dir(run_id)
    try:
        brief_data = read_json(run_dir / "brief.json")
    except OSError:
        brief_data = None
    brief_snapshot = brief_data if isinstance(brief_data, dict) else {}
    manager_clock = trusted_wall_s is not None or trusted_started_at is not None
    trusted_wall = _guardian_trusted_wall_s(brief_snapshot, trusted_wall_s)
    trusted_start = _guardian_trusted_started_at(
        run_dir, brief_snapshot, trusted_started_at
    )
    corrupt_since: float | None = None
    while True:
        sleep_for = 0.25
        settled = False
        with run_lock(run_dir):
            if _read_terminal_fact(run_dir, run_id) is not None:
                return 0
            status = _read_status_safe(run_dir, run_id)
            if isinstance(status, dict) and status.get("state") in ("done", "failed"):
                # status.json is advisory and worker-writable.  Only an
                # independently observed live worker can contradict a terminal
                # claim; without one, respect an already-finished worker
                # (issues #86/#99).
                live_worker = _find_run_worker_pid(run_id, run_dir)
                if live_worker is None:
                    return 0
                # A live worker plus a terminal status must be a forged death
                # certificate.  Re-assert running; wall/observed exit will
                # decide the real terminal state (S2 of issue #114).
                status = dict(status)
                status.update(
                    state="running",
                    reason=None,
                    finished_at=None,
                    pid=live_worker,
                    pid_start_time=st.process_start_time(live_worker),
                    launch_state=LAUNCH_STATE_STARTED,
                    worker_started=True,
                )
                # Replace any worker-forged clock fields with the manager-owned
                # values already snapshotted in guardian memory.
                status["started_at"] = trusted_start
                status["worker_started_at"] = trusted_start
                if trusted_wall > 0:
                    status["wall_limit_s"] = trusted_wall
                _write_status_safe(run_dir, status)
            if not isinstance(status, dict) or status.get("state") != "running":
                # Corrupt or missing status.json must not silently kill
                # supervision while the worker is alive (issue #86).
                found = _find_run_worker_pid(run_id, run_dir)
                if found is not None:
                    status = _recover_corrupt_guardian_status(run_dir, run_id, found)
                    _write_status_safe(run_dir, status)
                    corrupt_since = None
                else:
                    if corrupt_since is None:
                        corrupt_since = time.monotonic()
                    remaining = CORRUPT_STATUS_GRACE_S - (
                        time.monotonic() - corrupt_since
                    )
                    if remaining > 0:
                        sleep_for = max(0.02, min(sleep_for, remaining))
                    else:
                        inferred = _infer_terminal_status(run_dir, run_id)
                        if inferred is not None:
                            # A terminal journal/patch survived the status
                            # corruption.  Never turn a finished run into a
                            # fresh crash card (issue #99).
                            return 0
                        t = now()
                        brief = read_json(run_dir / "brief.json") or {}
                        status = {
                            "run_id": run_id,
                            "state": "failed",
                            "reason": "crash",
                            "finished_at": t,
                            "elapsed_s": 0,
                            "wall_limit_s": _brief_wall_limit_s(brief),
                            "detail": "status.json unreadable and no live worker found",
                        }
                        _kill_active_command(run_dir)
                        _remove_recorded_container(run_dir)
                        status, _published = _publish_terminal_transition(
                            store, run_id, status, "failed", "crash"
                        )
                        st.scrub_run_files(run_dir)
                        settled = True

            if not settled and isinstance(status, dict) and status.get("state") == "running":
                pid = status.get("pid")
                if pid is None:
                    # The manager may have been SIGKILLed after spawning the
                    # worker but before writing its pid.  Adopt the live worker
                    # by its command line instead of falsely declaring it
                    # never launched.
                    found = _find_run_worker_pid(run_id, run_dir)
                    if found is not None:
                        pid = found
                        status["pid"] = found
                        status["pid_start_time"] = st.process_start_time(found)
                        if _finite_timestamp(status.get("worker_started_at")) is None:
                            status["worker_started_at"] = now()
                            if _launch_pending(status):
                                status["started_at"] = status["worker_started_at"]
                        status["launch_state"] = LAUNCH_STATE_STARTED
                        status["worker_started"] = True
                        _write_status_safe(run_dir, status)
                # Wall limit and its origin come only from manager-owned
                # sources (argv at spawn, then manager-written brief/events),
                # never from worker-writable status.json.  Snapshotting them
                # once in guardian memory also prevents mid-run rewrites.
                started = trusted_start
                wall = trusted_wall
                if not manager_clock:
                    legacy_clock = _guardian_legacy_synthetic_clock(
                        run_dir, brief_snapshot, status
                    )
                    if legacy_clock is not None:
                        wall, started = legacy_clock
                t = now()
                guarded_worker = _find_run_worker_pid(run_id, run_dir)
                if guarded_worker is not None and pid != guarded_worker:
                    # status.json is worker-writable.  When the real worker is
                    # observable in /proc, it replaces any forged pid before
                    # wall/crash kills (issue #114 M2).
                    pid = guarded_worker
                    status["pid"] = guarded_worker
                    status["pid_start_time"] = st.process_start_time(guarded_worker)
                # An observably live worker is never still "pending launch";
                # a worker-forged launch flag must not disable the wall clock.
                pending_launch = _launch_pending(status)
                if guarded_worker is not None:
                    pending_launch = False
                # A run stuck in ``starting`` must not stay pending forever.
                # Both deadlines share the manager-owned clock origin; whichever
                # expires first decides the terminal reason.  A forged/old
                # worker-written started_at is never consulted here.
                wall_due = bool(wall > 0 and t - started >= wall)
                launch_due = bool(
                    pending_launch and t - started >= LAUNCH_TIMEOUT_S
                )
                if pending_launch and (wall_due or launch_due):
                    if wall_due and wall <= LAUNCH_TIMEOUT_S:
                        reason = "wall_limit"
                        detail = (
                            f"wall limit {wall}s exceeded before worker launch; "
                            "no worker started"
                        )
                    else:
                        reason = "crash"
                        detail = (
                            f"launch timed out after {LAUNCH_TIMEOUT_S:g}s; "
                            "worker never started"
                        )
                    status.update(
                        state="failed",
                        reason=reason,
                        finished_at=t,
                        elapsed_s=int(max(0.0, t - started)),
                        wall_limit_s=wall,
                        started_at=started,
                        detail=detail,
                    )
                    # Clean up any partial child group only through
                    # identity-verified helpers; a forged status pid or pgid
                    # must never be signalled.
                    _kill_active_command(run_dir)
                    if guarded_worker is not None:
                        _kill_worker(
                            guarded_worker,
                            st.process_start_time(guarded_worker),
                            run_id=run_id,
                            run_dir=run_dir,
                        )
                    elif pid is not None:
                        _kill_worker(
                            pid,
                            _status_pid_start(status),
                            run_id=run_id,
                            run_dir=run_dir,
                        )
                    _terminate_holder(run_dir)
                    _remove_recorded_container(run_dir)
                    status, _published = _publish_terminal_transition(
                        store, run_id, status, "failed", reason
                    )
                    st.scrub_run_files(run_dir)
                    settled = True
                elif not pending_launch and wall_due:
                    status.update(
                        state="failed",
                        reason="wall_limit",
                        finished_at=t,
                        elapsed_s=int(max(0.0, t - started)),
                        wall_limit_s=wall,
                        started_at=started,
                        detail=f"wall limit {wall}s exceeded; worker killed",
                    )
                    _kill_active_command(run_dir)
                    _kill_worker(pid, _status_pid_start(status), run_id=run_id, run_dir=run_dir)
                    _terminate_holder(run_dir)
                    _remove_recorded_container(run_dir)
                    status, _published = _publish_terminal_transition(
                        store, run_id, status, "failed", "wall_limit"
                    )
                    st.scrub_run_files(run_dir)
                    settled = True
                elif pid is not None and _worker_pid_state(status) in ("gone", "reused"):
                    # Double-check: maybe worker finalised just before dying.
                    status2 = _read_status_safe(run_dir, run_id)
                    if isinstance(status2, dict) and status2.get("state") in ("done", "failed"):
                        return 0
                    terminal = (
                        status2
                        if isinstance(status2, dict)
                        and status2.get("state") == "running"
                        else status
                    )
                    terminal.update(
                        state="failed",
                        reason="crash",
                        finished_at=t,
                        elapsed_s=int(max(0.0, t - started)),
                        started_at=started,
                        detail="worker process died without writing terminal status",
                    )
                    if wall > 0:
                        terminal["wall_limit_s"] = wall
                    # Dead leader: still clean up its same-pgid children.  A
                    # recycled live pid is refused by _kill_worker's identity
                    # check, so the stale-pid safety rule is preserved.
                    _kill_active_command(run_dir)
                    _kill_worker(
                        terminal.get("pid"),
                        _status_pid_start(terminal),
                        run_id=run_id,
                        run_dir=run_dir,
                    )
                    _terminate_holder(run_dir)
                    _remove_recorded_container(run_dir)
                    terminal, _published = _publish_terminal_transition(
                        store, run_id, terminal, "failed", "crash"
                    )
                    st.scrub_run_files(run_dir)
                    settled = True
                elif (
                    not pending_launch
                    and pid is None
                    and t - started > 5
                    and _spawn_marker_set(status)
                    and not (
                        _is_registered_not_started(status)
                        and _run_launch_owner_alive(status)
                    )
                ):
                    _kill_active_command(run_dir)
                    status.update(
                        state="failed",
                        reason="crash",
                        finished_at=t,
                        elapsed_s=int(max(0.0, t - started)),
                        detail="worker was never launched",
                    )
                    _remove_recorded_container(run_dir)
                    status, _published = _publish_terminal_transition(
                        store, run_id, status, "failed", "crash"
                    )
                    st.scrub_run_files(run_dir)
                    settled = True
                elif pending_launch:
                    remaining = [LAUNCH_TIMEOUT_S - (t - started)]
                    if wall > 0:
                        remaining.append(wall - (t - started))
                    sleep_for = max(0.02, min(sleep_for, min(remaining)))
                elif wall > 0:
                    sleep_for = max(0.02, min(sleep_for, wall - (t - started)))
        if settled:
            # Hook after releasing the per-run flock (issue #59 deadlock).
            _invoke_supervisor(store)
            return 0
        time.sleep(sleep_for)


def _reap_direct_child(pid: int | None) -> bool:
    """Kill and waitpid a direct child when its incarnation is unverifiable.

    A Popen/direct child pid cannot be recycled while it remains unreaped, so
    signalling the single pid and reaping it with waitpid is safe even when
    /proc identity is unavailable.  We deliberately never use killpg here:
    process-group authority requires verified identity (issue #114 I2).
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        if _proc_ppid(pid) != os.getpid():
            return False
    except Exception:  # noqa: BLE001 - /proc unavailable
        return False
    try:
        descendants = st._descendants(pid)
    except Exception:  # noqa: BLE001
        descendants = []
    for descendant in descendants:
        try:
            os.kill(descendant, signal.SIGKILL)
        except OSError:
            pass
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        os.waitpid(pid, 0)
    except (ChildProcessError, OSError):
        pass
    return True


def _terminate_direct_child_process(proc: subprocess.Popen) -> None:
    """Terminate a Popen child and its descendants without killpg.

    Used when group identity cannot be verified.  The unreaped direct child
    prevents pid reuse, so individual pid kills plus ``communicate``/waitpid
    close the orphan/zombie window without signalling an unrelated group.
    """
    pid = proc.pid
    try:
        descendants = st._descendants(pid)
    except Exception:  # noqa: BLE001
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


def _kill_worker(
    pid: int | None,
    pid_start_time: object = None,
    *,
    run_id: object = None,
    run_dir: Path | None = None,
) -> bool:
    """SIGKILL the recorded worker (and its whole group) after identity check.

    Identity rules:
      * when *run_dir* is supplied, the target must be provably tied to this
        exact run directory: a worker-shaped process needs this runs-dir/run-id
        in argv, and a non-worker needs the same argv identity, a matching
        ancestor worker, or an inherited run-dir descriptor.  A pid field in a
        worker-writable per-run file is never identity proof on its own;
      * live pid + matching kernel start time: verified, kill pid + process
        group + descendants;
      * live pid + mismatched start time: a recycled stranger, never signal;
      * live pid + missing start time: only an identity-verified process is
        killed; an unknown process is left alone;
      * dead pid: its process group can outlive it (docker exec, git, shells),
        so clean up by pgid only when group-member identity is verified via
        the inherited run-id marker or the recorded worker start time.  If
        identity cannot be verified, fail closed (issue #75).
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    if st.pid_alive(pid):
        if run_dir is not None:
            owned_dir = Path(run_dir)
            if _proc_is_worker(pid):
                if _proc_run_identity(pid, owned_dir, run_id) != "match":
                    return False
            elif not _process_owned_by_run(
                pid, owned_dir, run_id=run_id, allow_unknown=False
            ):
                return False
        expected = None
        if pid_start_time is not None and not isinstance(pid_start_time, bool):
            try:
                expected = int(pid_start_time)
            except (TypeError, ValueError, OverflowError):
                expected = None
        start_verified = False
        if expected is not None:
            try:
                current = st.process_start_time(pid)
            except Exception:  # noqa: BLE001 - /proc unreadable
                current = None
            if current is not None and current != expected:
                return False
            if current is None:
                # The incarnation cannot be verified.  Never killpg here; if
                # this is our own unreaped direct child, terminate and reap it
                # with waitpid so it cannot leak as an orphan/zombie.
                return _reap_direct_child(pid)
            start_verified = True
        # Only let kill_tree use killpg when this run's ownership was proved
        # earlier (run_dir identity check) or the leader's incarnation start
        # time matched the recorded value.  Otherwise it signals only the
        # explicit pid/descendants.
        group_verified = bool(start_verified or run_dir is not None)
        kill_tree(
            pid,
            expected_start_time=expected if start_verified else None,
            run_id=run_id,
            identity_verified=group_verified,
        )
        # SIGKILL delivery is asynchronous; bound the wait so callers that
        # publish a terminal state (guardian/cancel/recovery) do so only after
        # the worker is observably gone.  A recycled pid is never re-sent a
        # signal; we merely stop waiting.
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and st.pid_alive(pid):
            time.sleep(0.01)
        return True
    if run_dir is not None:
        owned_dir = Path(run_dir)
        try:
            members = st.live_process_group_members(pid)
        except Exception:  # noqa: BLE001
            members = []
        if not members:
            return False
        for member in members:
            if _proc_is_worker(member):
                if _proc_run_identity(member, owned_dir, run_id) != "match":
                    return False
            elif _proc_run_identity(member, owned_dir, run_id) == "mismatch":
                return False
    return st.kill_process_group(
        pid, expected_start_time=pid_start_time, run_id=run_id
    )


# ---------------------------------------------------------------------------
# recovery on read (never leave a run stuck "running")
# ---------------------------------------------------------------------------

# How long ``recover_status`` waits for a just-written terminal transition's
# duty action to settle before returning the terminal view anyway.  The hook
# no longer holds the run lock (issue #59), so this is a bounded courtesy for
# the normal quick case — never an unbounded (or 30 s) block on a long sealed
# check, which the supervisor settles asynchronously.
DUTY_SETTLE_WAIT_S = 1.5


def _wait_duty_settled(
    run_dir: Path,
    timeout: float = DUTY_SETTLE_WAIT_S,
    *,
    deadline: float | None = None,
) -> None:
    """Bounded wait for a terminal run's supervisor-state to record acked_id.

    ``deadline`` (a ``time.monotonic()`` value) lets ``run list`` share one
    total settle budget across every unacked terminal run instead of paying a
    per-run wait.
    """
    try:
        state = read_json(run_dir / "supervisor-state.json")
    except OSError:
        state = None
    if isinstance(state, dict) and state.get("acked_id"):
        return
    if deadline is None:
        deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        time.sleep(0.05)
        state = read_json(run_dir / "supervisor-state.json")
        if isinstance(state, dict) and state.get("acked_id"):
            return


def recover_status(
    store: RunStore,
    run_id: str,
    *,
    notify: bool = True,
    duty_deadline: float | None = None,
) -> dict | None:
    run_dir = store.run_dir(run_id)
    healed = False
    with run_lock(run_dir):
        terminal_fact = _read_terminal_fact(run_dir, run_id)
        if terminal_fact is not None:
            status = _terminal_status_from_fact(
                terminal_fact, _read_status_safe(run_dir, run_id)
            )
        else:
            status = _read_status_safe(run_dir, run_id)
            state = status.get("state") if isinstance(status, dict) else None
            if status is None or state not in ("running", "done", "failed"):
                # Corrupt/missing/unknown-state status must not strand a live
                # worker or crash the reader (issues #86 and #99).
                found = _find_run_worker_pid(run_id, run_dir)
                if found is not None:
                    status = _recover_corrupt_guardian_status(run_dir, run_id, found)
                    _write_status_safe(run_dir, status)
                else:
                    inferred = _infer_terminal_status(run_dir, run_id)
                    if inferred is not None:
                        # Durable terminal evidence (journal/patch) wins; do not
                        # rewrite a terminal run's status on read.
                        status = inferred
                    else:
                        brief = read_json(run_dir / "brief.json")
                        marker = _lstat(run_dir / st.MARKER)
                        events_path = run_dir / "events.jsonl"
                        einfo = _lstat(events_path)
                        has_artifacts = (
                            isinstance(brief, dict)
                            or (marker is not None and stat.S_ISREG(marker.st_mode))
                            or (einfo is not None and stat.S_ISREG(einfo.st_mode))
                        )
                        if status is None and not has_artifacts:
                            return None
                        t = now()
                        base = dict(status) if isinstance(status, dict) else {"run_id": run_id}
                        base.update(
                            state="failed",
                            reason="crash",
                            finished_at=t,
                            elapsed_s=0,
                            wall_limit_s=_brief_wall_limit_s(brief if isinstance(brief, dict) else {}),
                            detail="status.json unreadable and no live worker found",
                        )
                        status = base
                        status, _published = _publish_terminal_transition(
                            store, run_id, status, "failed", "crash"
                        )
                        st.scrub_run_files(run_dir)
                        healed = True

            if isinstance(status, dict) and status.get("state") == "running":
                # A complete run whose creator was SIGKILLed between the atomic
                # rename and worker spawn is resumed here (issue #74).  It must be
                # started exactly once and never turn into a ghost crash card.
                if _is_registered_not_started(status) and not _run_launch_owner_alive(status):
                    status = _ensure_worker_started(
                        store, run_id, api_key=_resolve_api_key(), status=status
                    ) or status
                t = now()
                started = _worker_clock_start(
                    status, run_dir / "status.json", run_dir=run_dir
                )
                try:
                    wall = int(status.get("wall_limit_s", 0) or 0)
                except (TypeError, ValueError, OverflowError):
                    wall = 0
                pid = status.get("pid")
                found = _find_run_worker_pid(run_id, run_dir)
                if found is not None and pid != found:
                    # A worker-writable status pid cannot displace the live
                    # worker that /proc proves belongs to this exact run.
                    pid = found
                    status["pid"] = found
                    status["pid_start_time"] = st.process_start_time(found)
                if pid is None:
                    if found is not None:
                        pid = found
                        status["pid"] = found
                        status["pid_start_time"] = st.process_start_time(found)
                        if _finite_timestamp(status.get("worker_started_at")) is None:
                            status["worker_started_at"] = t
                            if _launch_pending(status):
                                status["started_at"] = t
                        status["launch_state"] = LAUNCH_STATE_STARTED
                        status["worker_started"] = True
                        _write_status_safe(run_dir, status)
                pending_launch = _launch_pending(status)
                if not pending_launch and wall > 0 and t - started > wall + 1:
                    status.update(
                        state="failed",
                        reason="wall_limit",
                        finished_at=t,
                        elapsed_s=int(max(0.0, t - started)),
                        detail="wall limit exceeded (detected on status read)",
                    )
                    _kill_active_command(run_dir)
                    _kill_worker(pid, _status_pid_start(status), run_id=run_id, run_dir=run_dir)
                    _terminate_holder(run_dir)
                    _remove_recorded_container(run_dir)
                    status, _published = _publish_terminal_transition(
                        store, run_id, status, "failed", "wall_limit"
                    )
                    st.scrub_run_files(run_dir)
                    healed = True
                elif pid is not None and _worker_pid_state(status) in ("gone", "reused"):
                    status.update(
                        state="failed",
                        reason="crash",
                        finished_at=t,
                        elapsed_s=int(max(0.0, t - started)),
                        detail="worker process is gone (detected on status read)",
                    )
                    # Never signal a stale/reused pid; dead leaders still clean
                    # up their surviving same-group children.
                    _kill_active_command(run_dir)
                    _kill_worker(pid, _status_pid_start(status), run_id=run_id, run_dir=run_dir)
                    _terminate_holder(run_dir)
                    _remove_recorded_container(run_dir)
                    status, _published = _publish_terminal_transition(
                        store, run_id, status, "failed", "crash"
                    )
                    st.scrub_run_files(run_dir)
                    healed = True
                elif (
                    not pending_launch
                    and pid is None
                    and t - started > 5
                    and _spawn_marker_set(status)
                    and not (
                        _is_registered_not_started(status)
                        and _run_launch_owner_alive(status)
                    )
                ):
                    _kill_active_command(run_dir)
                    status.update(
                        state="failed",
                        reason="crash",
                        finished_at=t,
                        elapsed_s=int(max(0.0, t - started)),
                        detail="worker pid missing (detected on status read)",
                    )
                    _remove_recorded_container(run_dir)
                    status, _published = _publish_terminal_transition(
                        store, run_id, status, "failed", "crash"
                    )
                    st.scrub_run_files(run_dir)
                    healed = True
    # Outside the per-run flock: the terminal hook must never be invoked while
    # holding it (issue #59), and a status reader must never wait on a hook.
    if healed and notify:
        _invoke_supervisor(store)
    if isinstance(status, dict) and status.get("state") in ("done", "failed"):
        # Bounded courtesy wait (never the old 30 s lock block): a manager that
        # polls `run status` right after the transition usually observes the
        # deterministic duty action already settled.  A caller supplying a
        # shared deadline (run list) gets one total budget, not one per run.
        _wait_duty_settled(run_dir, deadline=duty_deadline)
    return status


# ---------------------------------------------------------------------------
# start
# ---------------------------------------------------------------------------

def _spawn_detached(
    cmd: list[str],
    cwd: Path | str,
    env: dict[str, str],
    log_path: Path,
    *,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as logf:
        return subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            pass_fds=tuple(pass_fds),
        )


def _first_child_pid(parent_pid: int, timeout: float = 0.5) -> int | None:
    """Find the real child PID behind a thin wrapper such as bubblewrap.

    Linux exposes direct children at /proc/<pid>/task/<pid>/children.  The
    worker should be recorded with its own PID (not the wrapper's), so pid +
    kernel start time remain a consistent identity for guardian/cancel.
    """
    if not isinstance(parent_pid, int) or parent_pid <= 1:
        return None
    children_path = Path(f"/proc/{parent_pid}/task/{parent_pid}/children")
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            parts = children_path.read_text(encoding="utf-8").split()
            if parts:
                return int(parts[0])
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.005)


def _spawn_worker(
    store: RunStore,
    run_id: str,
    *,
    api_key: str | None,
    insecure_key_in_worker: bool = False,
    key_via_supervisor: bool = False,
) -> subprocess.Popen:
    """Spawn a worker with a clean whitelisted env.

    Default policy: a real credential is handed only to a sibling key holder
    that retargets the provider endpoint; the worker gets a dummy key.  A
    config that cannot be retargeted refuses to start unless the caller
    explicitly passed ``--insecure-key-in-worker``, in which case the legacy
    in-worker path is used and the run is marked tainted.
    """
    brief = read_json(store.run_dir(run_id) / "brief.json")
    brief = brief if isinstance(brief, dict) else {}
    model_name = brief.get("model") or os.environ.get("AGENTKIT_MODEL") or ""
    upstream = os.environ.get("AGENTKIT_API_BASE") or ""
    key_mode = _resolve_key_mode(
        api_key,
        model=model_name,
        stub_transcript=brief.get("stub_transcript"),
        upstream=upstream,
        insecure_key_in_worker=insecure_key_in_worker,
    )
    extra_allow = st.worker_extra_env_allowlist(brief, os.environ)
    env = st.worker_env(
        os.environ,
        extra_allow=extra_allow,
        home_parent=store.run_dir(run_id),
        home_prefix=".worker-home-",
    )
    # Do not export manager-private run-dir/run-id markers into the untrusted
    # worker environment (they would be inherited by worker bash commands).
    # Run-dir ownership is proven by argv (--runs-dir), and group cleanup uses
    # recorded kernel start times when needed.
    # -I -S bootstrap: no PYTHONPATH, cwd, sitecustomize, usercustomize or .pth
    # can influence a key-holding worker.  The manager's pre-existing
    # PYTHONPATH entries are frozen into the bootstrap paths once, here.
    worker_cmd = st.isolated_python_command(
        "agentkit.runner:runner_cli",
        [
            "--worker",
            "--runs-dir",
            str(store.runs_dir),
            "--run-id",
            run_id,
        ],
        include_site_packages=True,
        extra_paths=st.inherited_python_paths(),
    )

    holder_proc: subprocess.Popen | None = None
    holder_info: dict | None = None
    ctrl_w: int | None = None
    holder_mode = key_mode == KEY_MODE_HOLDER
    read_fd: int | None = None
    proxy_fd: int | None = None
    if key_mode == KEY_MODE_INSECURE:
        print(_INSECURE_KEY_WARNING, file=sys.stderr, flush=True)
        _record_insecure_key_status(store, run_id)
        env.pop("AGENTKIT_KEY_MODE", None)
    if holder_mode and api_key:
        if _holder_restart_refused(store.run_dir(run_id)):
            raise EnvError(
                "refusing to restart the key holder after this run's worker has started"
            )
        # Clean up any stale pre-worker holder from a failed launch attempt;
        # the restart guard above prevents replacing a live started holder.
        _terminate_holder(store.run_dir(run_id))
        upstream = st.sanitize_api_base(upstream)
        holder_token = "agentkit-holder-" + secrets.token_urlsafe(32)
        if isinstance(brief.get("max_tokens"), int) and not isinstance(brief.get("max_tokens"), bool):
            max_tokens_cap = max(1, int(brief["max_tokens"]))
        else:
            max_tokens_cap = None
        holder_proc, holder_info, ctrl_w = _spawn_holder(
            store,
            run_id,
            api_key=api_key,
            upstream=upstream,
            brief=brief,
            caller_token=holder_token,
            pinned_model=model_name or None,
            max_tokens_cap=max_tokens_cap,
            key_via_supervisor=key_via_supervisor,
        )
        env["AGENTKIT_API_BASE"] = str(holder_info["base_url"])
        env["AGENTKIT_API_KEY"] = holder_token
        env["AGENTKIT_HOLDER_CALLER"] = holder_token
        env["AGENTKIT_KEY_MODE"] = KEY_MODE_HOLDER
        _ensure_loopback_no_proxy(env)
    else:
        # Only the explicit legacy insecure path delivers a real key to the
        # worker.  Stub-transcript runs resolve to key_mode=none and must not
        # receive a key fd even if one is configured in the manager.
        if key_mode == KEY_MODE_INSECURE and api_key:
            read_fd = st.make_secret_pipe(api_key)
            if read_fd is not None:
                worker_cmd += ["--api-key-fd", str(read_fd)]
        proxy_fd = st.make_secret_pipe(st.serialized_proxy_credentials(os.environ))
        if proxy_fd is not None:
            worker_cmd += ["--model-proxy-fd", str(proxy_fd)]

    # The worker runtime stays outside bubblewrap so its supervisor hook can
    # create follow-up worktrees; untrusted agent commands executed by
    # _run_command_reaping are bwrap-confined instead (issue #73).
    try:
        proc = _spawn_detached(
            worker_cmd,
            "/",
            env,
            store.run_dir(run_id) / "worker.log",
            pass_fds=tuple(fd for fd in (read_fd, proxy_fd) if fd is not None),
        )
    except BaseException:
        _terminate_holder_process(holder_proc)
        if ctrl_w is not None:
            try:
                os.close(ctrl_w)
            except OSError:
                pass
        raise
    finally:
        for _fd in (read_fd, proxy_fd):
            if _fd is not None:
                try:
                    os.close(_fd)
                except OSError:
                    pass

    if holder_proc is not None and holder_info is not None:
        # Tell the holder which worker incarnation to watch.  The holder also
        # exits on EOF if this parent dies before writing this line.
        if ctrl_w is not None:
            try:
                os.write(ctrl_w, f"{proc.pid}\n".encode("ascii"))
            except OSError:
                pass
            finally:
                try:
                    os.close(ctrl_w)
                except OSError:
                    pass
        try:
            proc.ak_holder_pid = holder_info.get("pid")  # type: ignore[attr-defined]
            proc.ak_holder_port = holder_info.get("port")  # type: ignore[attr-defined]
            proc.ak_holder_url = holder_info.get("base_url")  # type: ignore[attr-defined]
            proc.ak_key_mode = KEY_MODE_HOLDER  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - fake Popen objects in tests
            pass
    elif key_mode == KEY_MODE_INSECURE:
        try:
            proc.ak_key_mode = KEY_MODE_INSECURE  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - fake Popen objects in tests
            pass
    return proc

def _check_disk(runs_dir: Path) -> None:
    import shutil

    try:
        usage = shutil.disk_usage(runs_dir)
    except OSError as e:
        raise EnvError(f"cannot stat runs dir: {e}") from e
    if usage.free < 1024 * 1024:
        raise EnvError(f"disk full: only {usage.free} bytes free under {runs_dir}")


# Bounded wait for a registered/starting run to confirm its worker spawn.
# The guardian runs immediately before _spawn_worker so this is generous
# for real starts while still guaranteeing a stuck launch terminates.
LAUNCH_TIMEOUT_S = 5.0

LAUNCH_STATE_REGISTERED = "registered"
LAUNCH_STATE_STARTING = "starting"
LAUNCH_STATE_STARTED = "started"


def _run_launch_owner_alive(status: dict | None) -> bool:
    """True when the manager that registered this run is still alive.

    A registered run is only resumed by another process after its creator is
    gone; this prevents a concurrent supervisor from stealing a start_run that
    is still preparing to spawn its worker.
    """
    if not isinstance(status, dict):
        return False
    pid = status.get("launch_owner_pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if not st.pid_alive(pid):
        return False
    recorded = status.get("launch_owner_start_time")
    if isinstance(recorded, int) and not isinstance(recorded, bool):
        current = st.process_start_time(pid)
        if current is not None and current != recorded:
            return False
    return True


def _is_registered_not_started(status: dict | None) -> bool:
    return (
        isinstance(status, dict)
        and status.get("state") == "running"
        and status.get("launch_state") in (LAUNCH_STATE_REGISTERED, LAUNCH_STATE_STARTING)
    )


def _finite_timestamp(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _worker_clock_start(
    status: dict,
    status_path: Path | None = None,
    *,
    run_dir: Path | None = None,
) -> float:
    """Wall-clock origin for a running worker.

    A run directory is registered before its worktree/worker exist.  Its
    initial ``started_at`` may therefore predate actual execution (and can be
    >5s stale when worktree creation is slow).  Once the worker spawns we
    record ``worker_started_at`` and use that as the wall/grace origin.  For an
    explicit launch/spawn marker without that timestamp (e.g. a status written
    by an older recovery path), the status file's own mtime is the best
    available spawn write time; legacy status files with no launch marker keep
    using ``started_at`` so existing wall-limit semantics are unchanged.

    The status mtime fallback is rejected unless the status is single-linked
    and its mtime lies within the manager-owned run bound (M3).
    """
    lower = _manager_run_lower_bound(run_dir) if run_dir is not None else None
    status_untrusted = False
    if status_path is not None:
        info = _lstat(Path(status_path))
        status_untrusted = (
            info is None
            or stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink > 1
        )
    if not status_untrusted:
        spawned = _plausible_start_timestamp(status.get("worker_started_at"))
        if spawned is not None:
            return spawned
    if not status_untrusted and status_path is not None and (
        status.get("launch_state") is not None
        or status.get("worker_started") is not None
    ):
        mtime = _plausible_start_mtime(
            Path(status_path), lower_bound=lower, require_single_link=True
        )
        if mtime is not None:
            return mtime
    if not status_untrusted:
        # Legacy/synthetic single-link status files use their explicit
        # started_at for wall recovery (issue #65); mtime is never trusted
        # below the manager bound, and hardlinked status is not trusted here.
        started = _plausible_start_timestamp(status.get("started_at"))
        if started is not None:
            return started
    if status_untrusted and run_dir is not None and status_path is not None:
        return _best_effort_run_start(run_dir, Path(status_path))
    if lower is not None:
        return lower
    return now()


def _launch_pending(status: dict) -> bool:
    """True while the run is registered but no worker spawn is confirmed."""
    if status.get("worker_started") is True:
        return False
    if _finite_timestamp(status.get("worker_started_at")) is not None:
        return False
    return status.get("launch_state") in (LAUNCH_STATE_REGISTERED, LAUNCH_STATE_STARTING)


def _spawn_marker_set(status: dict) -> bool:
    return status.get("worker_started") is True or status.get("launch_state") == LAUNCH_STATE_STARTED


def _spawn_guardian(store: RunStore, run_id: str, brief: dict) -> subprocess.Popen:
    """Spawn the detached wall-clock guardian with the clean worker env.

    The wall limit and launch clock origin are handed to the guardian in its
    own manager-written argv.  The worker cannot rewrite them, unlike
    status.json fields.
    """
    wall_s = _brief_wall_limit_s(brief if isinstance(brief, dict) else {})
    started_at = now()
    guardian_cmd = st.isolated_python_command(
        "agentkit.runner:runner_cli",
        [
            "--guardian",
            "--runs-dir",
            str(store.runs_dir),
            "--run-id",
            run_id,
            "--guardian-wall-limit-s",
            str(wall_s),
            "--guardian-started-at",
            repr(started_at),
        ],
    )
    guardian_extra = st.worker_extra_env_allowlist(brief, os.environ)
    return _spawn_detached(
        guardian_cmd,
        "/",
        st.worker_env(
            os.environ,
            extra_allow=guardian_extra,
            home_parent=store.run_dir(run_id),
            home_prefix=".guardian-home-",
        ),
        store.run_dir(run_id) / "worker.log",
    )


def _live_worker_pid(store: RunStore, run_id: str, status: dict) -> int | None:
    """Return the live worker pid for *run_id*, or None."""
    if _worker_pid_state(status) == "alive":
        pid = status.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool):
            return pid
    return _find_run_worker_pid(run_id, store.run_dir(run_id))


def _ensure_worker_started(
    store: RunStore,
    run_id: str,
    *,
    api_key: str | None,
    status: dict | None = None,
    insecure_key_in_worker: bool = False,
    key_via_supervisor: bool = False,
) -> dict:
    """Ensure a complete registered run has exactly one live worker.

    The run directory is made visible atomically in a ``registered`` state
    before any process exists.  Two managers (a rerun and a recovery pass) may
    race to resume it; the per-run flock serializes them and every check below
    is repeated under that lock.  Once a worker has been observed or launched,
    ``launch_state`` becomes ``started`` and no second worker is ever spawned.
    """
    run_dir = store.run_dir(run_id)
    with run_lock(run_dir):
        current = _read_status_safe(run_dir, run_id)
        fact = _read_terminal_fact(run_dir, run_id)
        if fact is not None:
            return _terminal_status_from_fact(
                fact, current if isinstance(current, dict) else None
            )
        if not isinstance(current, dict):
            return status or {}
        if current.get("state") != "running":
            return current

        # A previously launched worker may still be alive even if the manager
        # was SIGKILLed between Popen and the pid write.  Adopt it instead of
        # launching a second one.
        live = _live_worker_pid(store, run_id, current)
        if current.get("launch_state") == LAUNCH_STATE_STARTED:
            if live is not None and current.get("pid") is None:
                captured = now()
                current["pid"] = live
                current["pid_start_time"] = st.process_start_time(live)
                if _finite_timestamp(current.get("worker_started_at")) is None:
                    current["worker_started_at"] = captured
                if _finite_timestamp(current.get("started_at")) is None:
                    current["started_at"] = captured
                _write_status_safe(run_dir, current)
            return current
        if live is not None:
            captured = now()
            current["pid"] = live
            current["pid_start_time"] = st.process_start_time(live)
            current["launch_state"] = LAUNCH_STATE_STARTED
            current["worker_started"] = True
            if _finite_timestamp(current.get("worker_started_at")) is None:
                current["worker_started_at"] = captured
            if _finite_timestamp(current.get("started_at")) is None:
                current["started_at"] = captured
            _write_status_safe(run_dir, current)
            return current

        # The manager that registered this run may still be alive and about to
        # spawn its worker.  Never race it.
        if _run_launch_owner_alive(current) and current.get("launch_owner_pid") != os.getpid():
            return current

        brief = read_json(run_dir / "brief.json")
        if not isinstance(brief, dict):
            return current
        # Enforce the key policy before spawning a guardian/worker.  This is
        # defense in depth for recovery paths as well as direct start_run.
        _resolve_key_mode(
            api_key,
            model=brief.get("model") or os.environ.get("AGENTKIT_MODEL") or "",
            stub_transcript=brief.get("stub_transcript"),
            upstream=os.environ.get("AGENTKIT_API_BASE") or "",
            insecure_key_in_worker=insecure_key_in_worker,
        )
        # Repair a key mapping interrupted between the atomic run-dir rename
        # and keys.json write, so a concurrent same-key start adopts this run.
        brief_key = brief.get("key")
        if isinstance(brief_key, str) and brief_key:
            try:
                if store.get_key(brief_key) is None:
                    store.set_key(brief_key, run_id)
            except Exception:
                pass
        current["launch_state"] = LAUNCH_STATE_STARTING
        current["launch_owner_pid"] = os.getpid()
        current["launch_owner_start_time"] = st.process_start_time(os.getpid())
        _write_status_safe(run_dir, current)

        _spawn_guardian(store, run_id, brief)
        try:
            proc = _spawn_worker(
                store,
                run_id,
                api_key=api_key,
                insecure_key_in_worker=insecure_key_in_worker,
                key_via_supervisor=key_via_supervisor,
            )
        except BaseException:
            # Leave the run registered for a later recovery attempt, but clear
            # this (still-live) owner so it is not mistaken for in-flight work.
            failed = _read_status_safe(run_dir, run_id) or current
            failed["launch_owner_pid"] = None
            failed["launch_owner_start_time"] = None
            try:
                _write_status_safe(run_dir, failed)
            except OSError:
                pass
            raise

        cur = _read_status_safe(run_dir, run_id) or current
        if cur.get("state") == "running":
            existing_pid = cur.get("pid")
            worker_pid_hint = getattr(proc, "ak_worker_pid", None) or proc.pid
            if existing_pid is None:
                cur["pid"] = worker_pid_hint
                cur["pid_start_time"] = st.process_start_time(worker_pid_hint)
            elif existing_pid != worker_pid_hint:
                start = cur.get("pid_start_time")
                if not isinstance(start, int) or isinstance(start, bool):
                    cur["pid_start_time"] = st.process_start_time(existing_pid)
            spawned_at = now()
            if _finite_timestamp(cur.get("worker_started_at")) is None:
                cur["worker_started_at"] = spawned_at
                # The worker spawned now; the old registered-at timestamp may
                # predate slow worktree creation (issue #75).
                if cur.get("launch_state") != LAUNCH_STATE_STARTED or not cur.get("worker_started"):
                    cur["started_at"] = spawned_at
            cur["launch_state"] = LAUNCH_STATE_STARTED
            cur["worker_started"] = True
            _write_status_safe(run_dir, cur)
        return cur


def _find_existing_run_for_key(
    store: RunStore, key: str, repo_root: Path, base_sha: str
) -> str | None:
    """Find a run for *key* even if its key mapping write was interrupted.

    This closes the window between the atomic run-directory rename (and a
    possible supervisor recovery that starts the run) and the keys.json write:
    a same-key rerun adopts the complete run instead of creating a second
    (ghost) one.  Identity (repo + base commit) must still match.
    """
    if not isinstance(key, str) or not key or not store.runs_dir.is_dir():
        return None
    ignored = {"worktrees", "queue", "inbox", "groups"}
    for entry in sorted(store.runs_dir.iterdir(), key=lambda p: p.name):
        if (
            not entry.is_dir()
            or entry.is_symlink()
            or entry.name in ignored
            or entry.name.startswith(".")
        ):
            continue
        brief = read_json(entry / "brief.json")
        if not isinstance(brief, dict) or brief.get("key") != key:
            continue
        if not st._brief_identity_matches(brief, repo=str(repo_root), base=base_sha):
            continue
        status = _read_status_safe(entry, entry.name)
        if not isinstance(status, dict):
            continue
        return entry.name
    return None


def resume_registered_runs(
    store: RunStore,
    *,
    api_key: str | None = None,
    insecure_key_in_worker: bool = False,
    key_via_supervisor: bool = False,
) -> list[str]:
    """Resume every complete registered-but-never-started run whose creator died.

    Called by the supervisor at the start of a pass (and by status recovery),
    so a ``kill -9`` between the atomic rename and worker spawn cannot leave a
    ghost run that later turns into a spurious crash/wall_limit card.
    """
    resumed: list[str] = []
    if not store.runs_dir.is_dir():
        return resumed
    ignored = {"worktrees", "queue", "inbox", "groups"}
    for entry in sorted(store.runs_dir.iterdir(), key=lambda p: p.name):
        if (
            not entry.is_dir()
            or entry.is_symlink()
            or entry.name in ignored
            or entry.name.startswith(".")
        ):
            continue
        status = _read_status_safe(entry, entry.name)
        if not _is_registered_not_started(status):
            continue
        if _run_launch_owner_alive(status):
            continue
        try:
            after = _ensure_worker_started(
                store,
                entry.name,
                api_key=api_key,
                status=status,
                insecure_key_in_worker=insecure_key_in_worker,
                key_via_supervisor=key_via_supervisor,
            )
        except Exception:  # noqa: BLE001 - one bad run must not wedge others
            continue
        if after and after.get("launch_state") == LAUNCH_STATE_STARTED:
            resumed.append(entry.name)
    return resumed


def _start_result(
    store: RunStore,
    existing: str,
    *,
    api_key: str | None,
    insecure_key_in_worker: bool = False,
) -> tuple[dict, int]:
    """Idempotent same-key start path, including registered-run recovery."""
    existing_dir = store.run_dir(existing)
    status = _read_status_safe(existing_dir, existing)
    if not status:
        status = recover_status(store, existing, notify=False)
    if status is None:
        # The key index points at an existing run dir but its status is
        # unreadable.  Refuse to spawn a second worker; reap any orphan first.
        _kill_active_command(existing_dir)
        orphan = _find_run_worker_pid(existing, existing_dir)
        if orphan is not None:
            _kill_worker(orphan, st.process_start_time(orphan), run_id=existing, run_dir=existing_dir)
        raise EnvError(
            f"existing run {existing} has no readable status.json; "
            f"inspect or remove {existing_dir}"
        )
    if status.get("state") in ("done", "failed"):
        _kill_active_command(existing_dir)
        pid = status.get("pid")
        _terminate_holder(existing_dir)
        if (
            isinstance(pid, int)
            and not isinstance(pid, bool)
            and (
                st.pid_alive(pid)
                or status.get("reason") == "crash"
            )
        ):
            _kill_worker(pid, _status_pid_start(status), run_id=existing, run_dir=existing_dir)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and st.pid_alive(pid):
                time.sleep(0.01)
    elif _is_registered_not_started(status) and not _run_launch_owner_alive(status):
        status = _ensure_worker_started(
            store,
            existing,
            api_key=api_key,
            status=status,
            insecure_key_in_worker=insecure_key_in_worker,
        ) or status
    state = status.get("state", "running")
    nxt = next_for(store, existing, {"state": state})
    return {"run_id": existing, "state": state, "next": nxt}, 0


def start_run(
    store: RunStore,
    *,
    repo: str,
    task: str,
    key: str | None = None,
    base: str | None = None,
    wall_minutes: float = DEFAULT_WALL_MINUTES,
    model: str | None = None,
    target_files: list[str] | None = None,
    environment: dict | str | None = None,
    docker_image: str | None = None,
    docker_cwd: str | None = None,
    environment_class: str | None = None,
    stub_transcript: str | None = None,
    group: str | None = None,
    sealed_checks: dict | None = None,
    queue_claim: dict | None = None,
    sealed_source_queue: str | None = None,
    insecure_key_in_worker: bool = False,
    strict_isolation: bool = False,
    key_via_supervisor: bool = False,
) -> tuple[dict, int]:
    """Create run + worktree, launch detached worker/guardian; returns (json, exit_code).

    Crash consistency (issue #74): the complete run directory (marker, brief,
    status, started event) is staged in a hidden temp directory and atomically
    renamed into place.  Only then is the idempotency key mapping written, and
    only then is the worker spawned.  A run visible in the runs dir is
    therefore always complete.  If the manager is SIGKILLed before the worker
    exists, the status carries ``launch_state: registered`` so a same-key
    rerun, a status read, or the supervisor resumes it exactly once instead of
    treating it as launched or creating a ghost run.
    """
    if not task or not task.strip():
        raise UsageError("--task must be non-empty")
    if isinstance(wall_minutes, bool):
        raise UsageError("--wall-minutes must be a finite number > 0")
    try:
        wall_value = float(wall_minutes)
    except (TypeError, ValueError, OverflowError) as e:
        raise UsageError("--wall-minutes must be a finite number > 0") from e
    if not math.isfinite(wall_value) or wall_value <= 0:
        raise UsageError("--wall-minutes must be a finite number > 0")
    wall_seconds_float = wall_value * 60.0
    if not math.isfinite(wall_seconds_float):
        raise UsageError("--wall-minutes is too large")
    if group is not None:
        if not isinstance(group, str) or not group.strip():
            raise UsageError("--group must be non-empty")
        group = group.strip()
    # Isolation policy is evaluated before any run/worktree is created.  A
    # strict failure cannot leave a ghost run behind; a ptrace_scope=0 warning
    # is visible on stderr and in status.json.
    ptrace_status = _apply_ptrace_scope_policy(strict_isolation)
    store.ensure()

    with store.exclusive():
        # Janitor runs before start (serialized by the runs-dir lock).
        try:
            store.janitor()
        except OSError as e:
            raise EnvError(f"janitor failed: {e}") from e
        # Resolve the requested identity before consulting the key index: a
        # key may only reuse a run for the same repository and base commit.
        repo_root, _ = resolve_repo(repo)
        base_sha = resolve_base(repo_root, base)
        if key:
            existing = store.get_key(key, repo=repo_root, base=base_sha)
            if existing:
                return _start_result(
                    store,
                    existing,
                    api_key=_resolve_api_key(),
                    insecure_key_in_worker=insecure_key_in_worker,
                )
            # The atomic rename can land before the key mapping write.  Adopt
            # that complete registered run instead of creating a duplicate.
            adopted = _find_existing_run_for_key(store, key, repo_root, base_sha)
            if adopted:
                store.set_key(key, adopted)
                return _start_result(
                    store,
                    adopted,
                    api_key=_resolve_api_key(),
                    insecure_key_in_worker=insecure_key_in_worker,
                )

        # Default key policy: holder-mode or explicit tainted opt-in.  A
        # non-retargetable provider config refuses here, before a run dir or
        # worktree exists, instead of silently putting the key in the worker.
        policy_key = _resolve_api_key()
        key_mode = _resolve_key_mode(
            policy_key,
            model=model or os.environ.get("AGENTKIT_MODEL") or "",
            stub_transcript=stub_transcript or os.environ.get("AGENTKIT_STUB_TRANSCRIPT") or None,
            upstream=os.environ.get("AGENTKIT_API_BASE") or "",
            insecure_key_in_worker=insecure_key_in_worker,
        )
        policy_key = None

        env_spec = _normalize_environment(
            environment,
            docker_image=docker_image,
            docker_cwd=docker_cwd,
            environment_class=environment_class,
        )
        if env_spec:
            exe = _docker_executable_from_spec(env_spec)
            if shutil.which(exe) is None:
                raise EnvError(f"docker executable not found: {exe}", reason="env_error")
        run_id = _new_run_id(store)
        run_dir = store.run_dir(run_id)
        worktree = store.worktree_dir(run_id)
        created_at = now()
        # The wall/grace clock must not run while the worktree is being
        # prepared.  The final spawn clock is recorded when a worker actually
        # starts; this is only the registration timestamp.
        started_at = created_at
        wall_seconds = max(1, int(round(wall_seconds_float)))
        target = [x.strip() for x in (target_files or []) if x.strip()]
        staging_root = store.runs_dir / ".staging"
        staging = staging_root / f"{run_id}-{uuid.uuid4().hex[:8]}"
        committed = False
        created_worktree = False

        def _cleanup_uncommitted() -> None:
            try:
                shutil.rmtree(staging, ignore_errors=True)
                staging_root.rmdir()
            except OSError:
                pass
            if created_worktree:
                try:
                    shutil.rmtree(worktree, ignore_errors=True)
                except OSError:
                    pass
                try:
                    subprocess.run(
                        ["git", "-C", str(repo_root), "worktree", "prune"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                except Exception:
                    pass

        try:
            _check_disk(store.runs_dir)
            # Staging lives under one hidden directory so a SIGKILL mid-start
            # can never look like a run directory to a flat runs-dir scan.
            # Creation is serialized by store.exclusive(), so any existing
            # staging tree is stale from a killed manager.
            shutil.rmtree(staging_root, ignore_errors=True)
            staging.mkdir(parents=True, exist_ok=False)
            store.write_marker(
                staging / st.MARKER,
                {"kind": "run", "run_id": run_id, "created_at": created_at},
            )
            create_worktree(repo_root, worktree, base_sha)
            created_worktree = True
            # Registration happens only after worktree creation completes, so
            # a slow worktree can never make the registered run look >5s old
            # before its worker is even spawned (issue #75).
            started_at = now()
            store.write_marker(
                worktree / st.MARKER,
                {
                    "kind": "worktree",
                    "run_id": run_id,
                    "repo": str(repo_root),
                    "created_at": created_at,
                },
            )
            brief = {
                "run_id": run_id,
                "task": task,
                "repo": str(repo_root),
                "worktree": str(worktree),
                "base_sha": base_sha,
                "base": base or "HEAD",
                "wall_minutes": wall_value,
                "wall_limit_s": wall_seconds,
                "step_limit": DEFAULT_STEP_LIMIT,
                "model": model or os.environ.get("AGENTKIT_MODEL") or "",
                "target_files": target,
                "key": key,
                "created_at": created_at,
                "registered_at": started_at,
                "stub_transcript": stub_transcript or os.environ.get("AGENTKIT_STUB_TRANSCRIPT") or None,
            }
            if group:
                brief["group"] = group
            if isinstance(sealed_checks, dict):
                brief["sealed_checks"] = sealed_checks
            if isinstance(queue_claim, dict):
                brief["queue_claim"] = queue_claim
            if isinstance(sealed_source_queue, str) and sealed_source_queue:
                brief["sealed_source_queue"] = sealed_source_queue
            if env_spec:
                brief["environment"] = env_spec
            status = {
                "run_id": run_id,
                "state": "running",
                "step": 0,
                "elapsed_s": 0,
                "wall_limit_s": wall_seconds,
                "reason": None,
                "pid": None,
                "started_at": started_at,
                "registered_at": started_at,
                "last_step_at": None,
                "launch_state": LAUNCH_STATE_REGISTERED,
                "worker_started": False,
                "launch_owner_pid": os.getpid(),
                "launch_owner_start_time": st.process_start_time(os.getpid()),
            }
            if group:
                status["group"] = group
            if ptrace_status:
                status.update(ptrace_status)
            if key_mode == KEY_MODE_INSECURE:
                status.update(
                    {
                        "key_mode": KEY_MODE_INSECURE,
                        "key_mode_tainted": True,
                        "key_mode_warning": _INSECURE_KEY_WARNING,
                        "warning": _INSECURE_KEY_WARNING,
                    }
                )
            elif key_mode == KEY_MODE_NONE:
                status["key_mode"] = KEY_MODE_NONE
            # Stage every file before making the run directory visible.
            atomic_write_json(staging / "brief.json", brief)
            (staging / "events.jsonl").write_text("", encoding="utf-8")
            atomic_write_json(staging / "status.json", status)
            append_event_raw(staging, "started", None)
            try:
                with open(staging / "events.jsonl", "rb") as f:
                    os.fsync(f.fileno())
            except OSError:
                pass

            # Atomic visibility: either no run dir exists, or a complete one
            # carrying brief/status/started-event does.
            os.replace(staging, run_dir)
            committed = True
            try:
                staging_root.rmdir()
            except OSError:
                pass

            # Registration key mapping is written LAST (after the complete run
            # dir is visible) and before any worker exists.  A same-key rerun
            # that lands in the tiny rename->mapping window adopts the run via
            # ``_find_registered_run_for_key``.
            if key:
                store.set_key(key, run_id)

            # Resolve the key before spawning: live env (user CLI) or the
            # in-memory copy handed to a supervisor via fd.  It is passed to
            # the worker over a private pipe fd, never in its environment.
            api_key = _resolve_api_key()
            if api_key:
                st.set_process_api_key(api_key)
            st.harden_if_credentials()
            _ensure_worker_started(
                store,
                run_id,
                api_key=api_key,
                status=status,
                insecure_key_in_worker=insecure_key_in_worker,
                key_via_supervisor=key_via_supervisor,
            )
        except EnvError:
            if not committed:
                _cleanup_uncommitted()
            raise
        except OSError as e:
            if not committed:
                _cleanup_uncommitted()
            raise EnvError(f"cannot start run: {e}") from e
        except BaseException:
            if not committed:
                _cleanup_uncommitted()
            raise

        # A cancel/recovery may have published a terminal fact while this
        # manager was preparing or spawning the worker.  The start result must
        # never claim "running" when the authoritative on-disk fact is terminal.
        final_fact = _read_terminal_fact(run_dir, run_id)
        if final_fact is not None:
            final_status = _terminal_status_from_fact(
                final_fact, _read_status_safe(run_dir, run_id)
            )
            final_state = final_status.get("state")
            if final_state in TERMINAL_STATES:
                return {
                    "run_id": run_id,
                    "state": final_state,
                    "next": next_for(store, run_id, final_status),
                }, 0
        return {
            "run_id": run_id,
            "state": "running",
            "next": "agentkit run status " + shlex.quote(run_id) + st.runs_dir_flag(store.runs_dir),
        }, 0

def _new_run_id(store: RunStore) -> str:
    import uuid

    for _ in range(100):
        rid = f"r{int(time.time())}-{uuid.uuid4().hex[:8]}"
        if not store.run_dir(rid).exists():
            return rid
    raise EnvError("cannot allocate run id")


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------

def _wait_pid_dead(pid: int | None, timeout: float = 2.0) -> bool:
    """Return True once *pid* is no longer a live (non-zombie) process."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return True
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if not st.pid_alive(pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def _cancel_reap_live_processes(
    run_dir: Path, run_id: str, status: dict | None = None
) -> tuple[int | None, bool]:
    """Kill live worker/command/holder for cancel and verify they are gone.

    Every kill is bound to this exact runs-dir/run identity rather than to pid
    fields in copyable per-run files alone.  A copied status.json or
    active-command.json therefore cannot steer cancel at another directory's
    processes.  The lookup handles remain for legitimate legacy/synthetic
    records with no observable conflicting identity (issues #65/#75).
    """
    run_dir = Path(run_dir)
    guarded_worker = _find_run_worker_pid(run_id, run_dir)

    active = _read_active_command(run_dir)
    active_pid: int | None = None
    active_start: object = None
    if isinstance(active, dict):
        candidate = active.get("pid")
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 1:
            active_pid = candidate
            active_start = active.get("start_time")

    holder_pid: int | None = None
    holder_start: object = None
    meta = _read_holder_meta(run_dir)
    if isinstance(meta, dict):
        candidate = meta.get("pid")
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 1:
            holder_pid = candidate
            holder_start = meta.get("pid_start_time")

    worker_start = (
        st.process_start_time(guarded_worker) if guarded_worker is not None else None
    )
    recorded_pid: int | None = None
    recorded_start: object = None
    if guarded_worker is None and isinstance(status, dict):
        candidate = status.get("pid")
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 1:
            recorded_pid = candidate
            recorded_start = _status_pid_start(status)

    active_owned = bool(
        active_pid is not None
        and st.pid_alive(active_pid)
        and _process_owned_by_run(
            active_pid, run_dir, run_id=run_id, allow_unknown=False
        )
    )
    # Reap the active command session first.  Vendored LocalEnvironment runs
    # each command in its own session, so killing the worker alone can orphan
    # the command and its background children (issue #65).
    _kill_active_command(run_dir)
    if active_owned and active_pid is not None:
        _wait_pid_dead(active_pid, timeout=1.0)

    if guarded_worker is not None:
        _kill_worker(guarded_worker, worker_start, run_id=run_id, run_dir=run_dir)
        if not _wait_pid_dead(guarded_worker):
            _kill_worker(guarded_worker, worker_start, run_id=run_id, run_dir=run_dir)
            _wait_pid_dead(guarded_worker, timeout=1.0)
    elif recorded_pid is not None:
        # A copied status pid is rejected inside _kill_worker unless it is
        # provably this exact run directory's worker (or a legacy synthetic
        # record with no conflicting run identity).
        _kill_worker(recorded_pid, recorded_start, run_id=run_id, run_dir=run_dir)
        if not _wait_pid_dead(recorded_pid):
            _kill_worker(
                recorded_pid, recorded_start, run_id=run_id, run_dir=run_dir
            )
            _wait_pid_dead(recorded_pid, timeout=1.0)

    holder_owned = bool(
        holder_pid is not None
        and _process_owned_by_run(
            holder_pid,
            run_dir,
            run_id=run_id,
            allow_unknown=False,
            follow_ancestors=False,
        )
    )
    _terminate_holder(run_dir)
    if holder_owned and holder_pid is not None:
        if st.pid_alive(holder_pid) and st.pid_start_matches(holder_pid, holder_start):
            _kill_worker(holder_pid, holder_start, run_id=run_id, run_dir=run_dir)
        _wait_pid_dead(holder_pid, timeout=1.0)
    _remove_recorded_container(run_dir)

    all_dead = True
    for pid, owned in (
        (guarded_worker, guarded_worker is not None),
        (active_pid, active_owned),
        (holder_pid, holder_owned),
    ):
        if owned and pid is not None and st.pid_alive(pid):
            all_dead = False
    return guarded_worker, all_dead


def cancel_run(store: RunStore, run_id: str) -> tuple[dict, int]:
    run_dir = store.checked_run_dir(run_id)
    if not run_dir.is_dir():
        raise EnvError(f"unknown run: {run_id}")
    status_path = run_dir / "status.json"
    existing_fact = _read_terminal_fact(run_dir, run_id)
    if existing_fact is not None:
        status = _terminal_status_from_fact(
            existing_fact, _read_status_safe(run_dir, run_id)
        )
        # The authoritative terminal state decides the return value, but it
        # is never proof that a live worker/command/holder is dead.
        _cancel_reap_live_processes(run_dir, run_id, status)
        return status_view(store, run_id, status), 0

    cancelled = False
    loud_rc = 0
    status: dict | None = None
    current: dict = {}

    def _cancel_locked(status: dict, *, detail: str, pid_hint: int | None = None) -> bool:
        if _read_terminal_fact(run_dir, run_id) is not None:
            return False
        t = now()
        lower = _manager_run_lower_bound(run_dir)
        started = _plausible_start_timestamp(status.get("started_at"))
        if (
            started is None
            or started > t
            or (lower is not None and started < lower)
        ):
            started = _best_effort_run_start(run_dir, status_path)
            if lower is not None and started < lower:
                started = lower
            status["started_at"] = started
        status.update(
            run_id=run_id,
            state="failed",
            reason="cancelled",
            finished_at=t,
            elapsed_s=int(max(0.0, t - started)),
            detail=detail,
        )
        if not status.get("wall_limit_s"):
            brief = read_json(run_dir / "brief.json") or {}
            wall = _brief_wall_limit_s(brief)
            if wall:
                status["wall_limit_s"] = wall
        # Refresh the recorded worker identity from the run-dir-guarded lookup,
        # never trusting a worker-written status pid as proof of ownership.
        guarded = (
            pid_hint
            if pid_hint is not None
            else _find_run_worker_pid(run_id, run_dir)
        )
        if guarded is not None:
            status["pid"] = guarded
            status["pid_start_time"] = st.process_start_time(guarded)
        _cancel_reap_live_processes(run_dir, run_id, status)
        # status.json may have been replaced by a directory or symlink while
        # live; publish through the path-repairing helper so cancel returns the
        # correct code instead of an env error after already killing the worker.
        status, published = _publish_terminal_transition(
            store, run_id, status, "cancelled", "cancelled"
        )
        st.scrub_run_files(run_dir)
        return published

    with run_lock(run_dir):
        fact = _read_terminal_fact(run_dir, run_id)
        if fact is not None:
            status = _terminal_status_from_fact(
                fact, _read_status_safe(run_dir, run_id)
            )
            _cancel_reap_live_processes(run_dir, run_id, status)
            return status_view(store, run_id, status), 0

        raw_status = _read_status_safe(run_dir, run_id)
        current = raw_status if isinstance(raw_status, dict) else {}
        state = current.get("state")

        if state == "running":
            if _cancel_locked(current, detail="cancelled by manager"):
                cancelled = True
        elif state in ("done", "failed"):
            guarded = _find_run_worker_pid(run_id, run_dir)
            if guarded is not None:
                # status.json claims terminal while a run-dir-guarded worker is
                # still alive.  That is a forged death certificate: kill it and
                # publish a real cancelled terminal transition.
                base = dict(current)
                if _cancel_locked(
                    base,
                    detail="cancelled by manager (forged terminal status)",
                    pid_hint=guarded,
                ):
                    cancelled = True
            else:
                # No live worker.  Preserve the existing terminal projection and
                # events, but still reap an orphan command session or holder.
                _cancel_reap_live_processes(run_dir, run_id, current)
        else:
            guarded = _find_run_worker_pid(run_id, run_dir)
            if guarded is not None:
                base = dict(current) if current else {"run_id": run_id}
                if _cancel_locked(
                    base,
                    detail="cancelled by manager (recovered corrupt status)",
                    pid_hint=guarded,
                ):
                    cancelled = True
            else:
                # No live worker.  First look for durable evidence that the run
                # was ALREADY terminal (journal / patch).  Cancel must never
                # rewrite such a run to failed/crash (issue #99).
                inferred = _infer_terminal_status(run_dir, run_id)
                if inferred is not None:
                    status = inferred
                    _cancel_reap_live_processes(run_dir, run_id, None)
                else:
                    # No trustworthy terminal evidence and no worker.  Stay
                    # loud, but do not overwrite a corrupt status file: it may
                    # be the only remaining trace of a terminal run.
                    t = now()
                    brief = read_json(run_dir / "brief.json") or {}
                    status = dict(current) if current else {"run_id": run_id}
                    for stale in (
                        "pid",
                        "pid_start_time",
                        "pid_start_ticks",
                        "process_start_time",
                    ):
                        status.pop(stale, None)
                    status.update(
                        run_id=run_id,
                        state="failed",
                        reason="crash",
                        finished_at=t,
                        elapsed_s=0,
                        wall_limit_s=_brief_wall_limit_s(brief),
                        detail=(
                            "cancel requested but status.json was unreadable "
                            "and no live worker was found"
                        ),
                    )
                    _cancel_reap_live_processes(run_dir, run_id, None)
                    loud_rc = 1

    if cancelled:
        # Hook after releasing the per-run lock (issue #59).
        _invoke_supervisor(store)
    elif (
        current.get("state") in ("done", "failed")
        and _read_terminal_fact(run_dir, run_id) is None
    ):
        # Preserve the existing terminal view (and its bounded duty-settle
        # courtesy) for a run that was already terminal and had no live worker.
        status = recover_status(store, run_id) or current

    final_fact = _read_terminal_fact(run_dir, run_id)
    if final_fact is not None:
        status = _terminal_status_from_fact(
            final_fact, _read_status_safe(run_dir, run_id)
        )
        return status_view(store, run_id, status), 0

    final_status = _read_status_safe(run_dir, run_id)
    if not isinstance(final_status, dict) or final_status.get("state") not in (
        "running",
        "done",
        "failed",
    ):
        final_status = status if isinstance(status, dict) else current
    view = status_view(store, run_id, final_status)
    return view, loud_rc

# ---------------------------------------------------------------------------
# entry point used by cli.py
# ---------------------------------------------------------------------------

def runner_cli(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentkit.runner")
    p.add_argument("--worker", action="store_true")
    p.add_argument("--guardian", action="store_true")
    p.add_argument("--guardian-wall-limit-s", type=int, default=None)
    p.add_argument("--guardian-started-at", type=float, default=None)
    p.add_argument("--runs-dir", required=True)
    p.add_argument("--run-id", required=True)
    # Private inherited pipe fds carrying secrets (never env vars/argv values).
    p.add_argument("--api-key-fd", type=int, default=None)
    p.add_argument("--model-proxy-fd", type=int, default=None)
    args = p.parse_args(argv)
    if args.worker:
        return worker_main(
            Path(args.runs_dir),
            args.run_id,
            api_key_fd=args.api_key_fd,
            model_proxy_fd=args.model_proxy_fd,
        )
    if args.guardian:
        return guardian_main(
            Path(args.runs_dir),
            args.run_id,
            trusted_wall_s=args.guardian_wall_limit_s,
            trusted_started_at=args.guardian_started_at,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(runner_cli())
