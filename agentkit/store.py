"""Run directory layout, atomic status.json, events.jsonl, idempotency keys, janitor.

Everything on disk lives under the runs directory (default ~/.agentkit/runs,
override --runs-dir or env AGENTKIT_RUNS_DIR):

    <runs_dir>/
      keys.json                 idempotency key -> run_id index
      .lock                     flock guarding key index + start
      worktrees/<run_id>/       isolated git worktree (+ marker .agentkit-run)
      <run_id>/                 run dir (+ marker .agentkit-run)
        brief.json  status.json  events.jsonl  trajectory.json  patch.diff
        worker.log  supervisor.log
"""

from __future__ import annotations

import base64
import ctypes
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import signal
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlsplit

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_ENV = 3

REASONS = (
    "step_limit",
    "wall_limit",
    "model_error",
    "crash",
    "empty_submission",
    "needs_input",
    "cancelled",
    "env_error",
)

MARKER = ".agentkit-run"

STATUS_FIELDS = (
    "run_id",
    "state",
    "step",
    "elapsed_s",
    "wall_limit_s",
    "reason",
    "next",
)


class EnvError(Exception):
    """Environment problem: missing repo/binary, disk full, permission, ..."""

    def __init__(self, message: str, reason: str = "env_error"):
        super().__init__(message)
        self.reason = reason


class UsageError(Exception):
    """Bad command line / arguments."""


def default_runs_dir(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    env = os.environ.get("AGENTKIT_RUNS_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".agentkit" / "runs").resolve()


def _home_runs_dir() -> Path:
    """The built-in default runs dir, independent of AGENTKIT_RUNS_DIR."""
    return (Path.home() / ".agentkit" / "runs").resolve()


def runs_dir_flag(runs_dir: Path | str | None) -> str:
    """Return a quoted `` --runs-dir D`` suffix when D is not the default.

    Every manager-facing ``next`` command must be directly executable.  When
    the run lives outside the built-in default runs dir (``--runs-dir`` or
    ``AGENTKIT_RUNS_DIR``), a copy-pasted command without the flag would look
    in the wrong place, so include it.
    """
    if runs_dir is None:
        return ""
    try:
        resolved = Path(runs_dir).expanduser().resolve()
    except OSError:
        resolved = Path(runs_dir).expanduser()
    if resolved == _home_runs_dir():
        return ""
    return " --runs-dir " + shlex.quote(str(resolved))


def atomic_write_json(path: Path, obj: dict) -> None:
    """Write JSON atomically: temp file in same dir + fsync + os.replace."""
    path = Path(path)
    data = json.dumps(obj, indent=2, sort_keys=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def append_event(run_dir: Path, kind: str, reason: str | None = None) -> dict:
    """Append one event line {"seq","ts","kind","reason"} to events.jsonl."""
    run_dir = Path(run_dir)
    events = run_dir / "events.jsonl"
    seq = 1
    try:
        with open(events, "r", encoding="utf-8") as f:
            seq = sum(1 for line in f if line.strip()) + 1
    except FileNotFoundError:
        pass
    event = {"seq": seq, "ts": round(time.time(), 3), "kind": kind, "reason": reason}
    event = redact_value(event)
    with open(events, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, separators=(",", ":")) + "\n")
        f.flush()
    return event


_HELD_LOCKS: dict[str, int] = {}


@contextmanager
def file_lock(path: Path):
    """Exclusive flock, re-entrant within one process (e.g. exclusive start -> key index)."""
    path = Path(path)
    key = str(path.resolve())
    depth = _HELD_LOCKS.get(key, 0)
    if depth:
        _HELD_LOCKS[key] = depth + 1
        try:
            yield
        finally:
            _HELD_LOCKS[key] -= 1
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        _HELD_LOCKS[key] = 1
        try:
            yield
        finally:
            _HELD_LOCKS.pop(key, None)
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextmanager
def try_file_lock(path: Path):
    """Best-effort exclusive flock: yields True when held, False when busy.

    Unlike ``file_lock`` this never blocks.  It is for optional critical
    sections (e.g. the supervisor backfilling a run's group, or reconciling a
    terminal event) where a caller may already hold the flock: a status write
    that is atomic does not need the lock, and blocking on a lock held by a
    worker's terminal hook is exactly the issue-#59 deadlock.
    """
    path = Path(path)
    key = str(path.resolve())
    depth = _HELD_LOCKS.get(key, 0)
    if depth:
        # Re-entrant within this process: already exclusively held.
        _HELD_LOCKS[key] = depth + 1
        try:
            yield True
        finally:
            _HELD_LOCKS[key] -= 1
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            yield False
            return
        _HELD_LOCKS[key] = 1
        try:
            yield True
        finally:
            _HELD_LOCKS.pop(key, None)
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        f.close()


append_event_raw = append_event


@contextmanager
def run_lock(run_dir: Path):
    with file_lock(Path(run_dir) / ".lock"):
        yield


@contextmanager
def try_run_lock(run_dir: Path):
    """Non-blocking per-run lock; yields True when acquired, False when busy."""
    with try_file_lock(Path(run_dir) / ".lock") as held:
        yield held


def pid_alive(pid: int | None) -> bool:
    """True if pid exists and is not a zombie."""
    if not pid or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        # state is the field after the last ')'
        state = stat.rsplit(")", 1)[1].split()[0]
        if state == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def process_start_time(pid: int | None) -> int | None:
    """Return the kernel process start time for *pid* (Linux field 22).

    ``/proc/<pid>/stat`` reports starttime in clock ticks since boot.  Together
    with the pid it uniquely identifies a process incarnation, so a stale pid
    reused by an unrelated process is never mistaken for our worker.
    """
    if not pid or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        # Field 2 (comm) may contain spaces/parens; split after the final ')'.
        after_comm = stat.rsplit(")", 1)[1].split()
        # after_comm[0] is field 3 (state); field 22 is index 19.
        if len(after_comm) < 20:
            return None
        return int(after_comm[19])
    except (OSError, IndexError, ValueError):
        return None


def pid_start_matches(pid: int | None, expected_start_time: object) -> bool:
    """True only when *pid* is alive and its start time matches the recorded one.

    A missing/invalid expected start time fails closed: without identity we do
    not SIGKILL a possibly recycled pid.
    """
    if not pid or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if expected_start_time is None or isinstance(expected_start_time, bool):
        return False
    try:
        expected = int(expected_start_time)
    except (TypeError, ValueError, OverflowError):
        return False
    if not pid_alive(pid):
        return False
    current = process_start_time(pid)
    return current is not None and current == expected


def _descendants(root_pid: int) -> list[int]:
    """Collect descendants of root_pid by walking /proc/*/stat ppid."""
    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(ppid, []).append(pid)
    out: list[int] = []
    stack = list(children.get(root_pid, []))
    while stack:
        pid = stack.pop()
        out.append(pid)
        stack.extend(children.get(pid, []))
    return out


def kill_tree(
    pid: int | None,
    grace: float = 0.0,
    *,
    expected_start_time: object = None,
) -> None:
    """SIGKILL a process, its process group and all its descendants.

    When *expected_start_time* is supplied the kill is refused unless the
    live process's kernel start time matches it.  Callers that manage a
    detached worker must pass the start time recorded in status.json so a
    recycled pid can never be killed.
    """
    if not pid or pid <= 0:
        return
    if expected_start_time is not None and not pid_start_matches(pid, expected_start_time):
        return
    targets = set(_descendants(pid))
    targets.add(pid)
    try:
        pgid = os.getpgid(pid)
        if pgid == pid:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
    except OSError:
        pass
    for p in targets:
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass


def _same_repo_path(left: object, right: object) -> bool:
    try:
        return Path(str(left)).expanduser().resolve() == Path(str(right)).expanduser().resolve()
    except (OSError, TypeError, ValueError):
        return False


def _brief_identity_matches(
    brief: object,
    *,
    repo: str | None = None,
    base: str | None = None,
) -> bool:
    """Whether a run brief matches the requested canonical repo/base identity."""
    if not isinstance(brief, dict):
        return False
    if repo is not None:
        if not brief.get("repo") or not _same_repo_path(brief.get("repo"), repo):
            return False
    if base is not None:
        brief_sha = brief.get("base_sha")
        if not brief_sha:
            return False
        want = str(base)
        if str(brief_sha) == want:
            return True
        # The caller may have passed a ref name rather than a commit id;
        # resolve it against the brief's repo before failing.
        brief_repo = brief.get("repo")
        if not brief_repo:
            return False
        try:
            proc = subprocess.run(
                ["git", "-C", str(brief_repo), "rev-parse", "--verify", f"{want}^{{commit}}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0 and proc.stdout.strip() == str(brief_sha)
    return True


def _worktree_sealed_spec(spec: object) -> bool:
    """True for a structurally valid sealed check that needs the worktree."""
    if not isinstance(spec, dict) or spec.get("cwd") != "worktree":
        return False
    cmd = spec.get("cmd")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) and x for x in cmd):
        return False
    timeout = spec.get("timeout_s")
    if isinstance(timeout, bool):
        return False
    if not isinstance(timeout, (int, float)):
        return False
    try:
        return float(timeout) > 0
    except (TypeError, ValueError, OverflowError):
        return False


class RunStore:
    def __init__(self, runs_dir: Path | str | None = None):
        self.runs_dir = default_runs_dir(str(runs_dir) if runs_dir else None)
        self.worktrees_dir = self.runs_dir / "worktrees"
        self.keys_file = self.runs_dir / "keys.json"
        self.lock_file = self.runs_dir / ".lock"

    # --- paths -----------------------------------------------------------
    def ensure(self) -> None:
        try:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise EnvError(f"cannot create runs dir {self.runs_dir}: {e}") from e

    def run_dir(self, run_id: str) -> Path:
        return self.runs_dir / run_id

    def worktree_dir(self, run_id: str) -> Path:
        return self.worktrees_dir / run_id

    # --- idempotency key index -------------------------------------------
    def get_key(
        self,
        key: str,
        *,
        repo: str | None = None,
        base: str | None = None,
    ) -> str | None:
        """Return the run id indexed by *key*, optionally verifying identity.

        A poisoned or stale key index must not make a caller reuse a run from
        another repository or base commit.  When *repo* or *base* is supplied
        the run's brief must match; mismatches are treated as absent.
        """
        with file_lock(self.lock_file):
            data = read_json(self.keys_file) or {}
            rid = data.get(key)
            if not rid or not self.run_dir(rid).is_dir():
                return None
            if repo is not None or base is not None:
                brief = read_json(self.run_dir(rid) / "brief.json")
                if not _brief_identity_matches(brief, repo=repo, base=base):
                    return None
            return rid

    def set_key(self, key: str, run_id: str) -> None:
        with file_lock(self.lock_file):
            data = read_json(self.keys_file) or {}
            data[key] = run_id
            try:
                atomic_write_json(self.keys_file, data)
            except OSError as e:
                raise EnvError(f"cannot write key index: {e}") from e

    @contextmanager
    def exclusive(self):
        """Serialize run creation (key check + dir creation) across processes."""
        self.ensure()
        with file_lock(self.lock_file):
            yield

    # --- events ----------------------------------------------------------
    def append_event(self, run_id: str, kind: str, reason: str | None = None) -> dict:
        return append_event(self.run_dir(run_id), kind, reason)

    # --- status ----------------------------------------------------------
    def read_status(self, run_id: str) -> dict | None:
        return read_json(self.run_dir(run_id) / "status.json")

    def write_status(self, run_id: str, status: dict) -> None:
        path = self.run_dir(run_id) / "status.json"
        try:
            atomic_write_json(path, redact_value(status))
        except OSError as e:
            raise EnvError(f"cannot write status: {e}") from e

    def write_marker(self, path: Path, payload: dict) -> None:
        try:
            Path(path).write_text(json.dumps(payload), encoding="utf-8")
        except OSError as e:
            raise EnvError(f"cannot write marker in {path}: {e}") from e

    # --- janitor ---------------------------------------------------------
    def janitor(self, active_run_ids: set[str] | None = None) -> list[str]:
        """Remove orphaned tool-created worktrees/run dirs, ONLY strictly under runs_dir.

        Rules (whitelist):
          * candidate path must resolve strictly inside runs_dir (no symlink escape),
          * candidate must carry the `.agentkit-run` marker this tool wrote,
          * candidate must not belong to an actively running run.
        A worktree is orphaned when its run dir is gone or terminal.
        A run dir is orphaned when it has a marker but no readable status.json
        (interrupted creation). Killed/crashed runs keep their run dir so the
        manager can read failed/crash + patch.
        """
        active = set(active_run_ids or set())
        removed: list[str] = []
        root = self.runs_dir.resolve()
        if not self.runs_dir.is_dir():
            return removed

        # 1) orphaned worktrees
        if self.worktrees_dir.is_dir():
            for entry in sorted(self.worktrees_dir.iterdir()):
                try:
                    self._maybe_remove_worktree(entry, root, active, removed)
                except OSError:
                    continue

        # 2) orphaned run dirs (marked, no readable status)
        for entry in sorted(self.runs_dir.iterdir()):
            if entry.name in ("worktrees", "keys.json", ".lock") or entry.name.startswith("keys.json."):
                continue
            if not entry.is_dir() or entry.is_symlink():
                continue
            if not _inside(entry, root) or not (entry / MARKER).is_file():
                continue
            if entry.name in active:
                continue
            if read_json(entry / "status.json") is None:
                shutil.rmtree(entry, ignore_errors=True)
                removed.append(str(entry))
        return removed

    def _sealed_check_may_need_worktree(self, run_id: str) -> bool:
        """True when a terminal run still has a real pending worktree check.

        A ``cwd:"worktree"`` sealed check runs from the supervisor after the
        run is terminal.  The worktree must be kept while such a check is
        genuinely pending, but not forever:

          * once the run's duty is acked (``acked_id``), the verdict/intent is
            durable and the worktree is no longer needed — even if a stranded
            queue item still names the run (issue #64);
          * an unacked run with no matching ``cwd:"worktree"`` sealed item (or
            a malformed/stranded one) does not pin its worktree forever;
          * an inherited sealed spec stored on the run's own brief (full queue
            brief or restarted run) is honoured while the run is unacked.
        """
        rd = self.run_dir(run_id)
        state = read_json(rd / "supervisor-state.json")
        if isinstance(state, dict) and state.get("acked_id"):
            return False

        brief = read_json(rd / "brief.json")
        if not isinstance(brief, dict):
            brief = {}

        own_spec = brief.get("sealed_checks")
        if _worktree_sealed_spec(own_spec):
            return True

        qdir = self.runs_dir / "queue"
        try:
            entries = list(qdir.iterdir()) if qdir.is_dir() else []
        except OSError:
            entries = []
        brief_key = brief.get("key")
        for p in entries:
            if not p.is_file() or p.is_symlink() or p.suffix != ".json":
                continue
            data = read_json(p)
            if not isinstance(data, dict):
                continue
            # Full briefs are for future runs, not this terminal run.
            if (
                isinstance(data.get("repo"), str)
                and data.get("repo", "").strip()
                and isinstance(data.get("task"), str)
                and data.get("task", "").strip()
            ):
                continue
            if not _worktree_sealed_spec(data.get("sealed_checks")):
                continue
            if data.get("run_id") == run_id:
                return True
            if (
                data.get("run_id") is None
                and isinstance(data.get("key"), str)
                and isinstance(brief_key, str)
                and data.get("key") == brief_key
            ):
                return True
        return False

    def _maybe_remove_worktree(self, entry: Path, root: Path, active: set[str], removed: list[str]) -> None:
        if not entry.is_dir() or entry.is_symlink():
            return
        if not _inside(entry, root):
            return
        marker = read_json(entry / MARKER)
        if marker is None:
            # marker could be plain text written elsewhere; require the file exists
            if not (entry / MARKER).is_file():
                return
            marker = {}
        run_id = entry.name
        if run_id in active:
            return
        rd = self.run_dir(run_id)
        if rd.is_dir():
            status = read_json(rd / "status.json")
            if status and status.get("state") == "running":
                # Still possibly live (dead pid recovery keeps the run visible).
                return
            if status is None:
                return  # run dir still being created
            if self._sealed_check_may_need_worktree(run_id):
                # Terminal but duty not settled (or a sealed spec is still
                # queued): a cwd:"worktree" sealed check may still run here.
                return
        # remove worktree directory + prune git admin data in its repo
        shutil.rmtree(entry, ignore_errors=True)
        removed.append(str(entry))
        repo = marker.get("repo") if isinstance(marker, dict) else None
        if repo and Path(repo).is_dir():
            _run_quiet(["git", "-C", str(repo), "worktree", "prune"])


def _inside(path: Path, root: Path) -> bool:
    try:
        p = path.resolve(strict=True)
        r = root.resolve(strict=True)
    except OSError:
        return False
    if p == r:
        return False
    try:
        p.relative_to(r)
        return True
    except ValueError:
        return False


def _run_quiet(cmd: list[str]) -> None:
    import subprocess

    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
    except Exception:
        pass


def next_dir_of_package() -> Path:
    """Directory containing the `agentkit` package (repo root in a checkout)."""
    return Path(__file__).resolve().parent.parent


def ensure_vendor_on_path() -> None:
    """Make vendored minisweagent importable regardless of cwd/PYTHONPATH."""
    vendor = next_dir_of_package() / "vendor"
    vs = str(vendor)
    if vendor.is_dir() and vs not in sys.path:
        sys.path.insert(0, vs)


# ---------------------------------------------------------------------------
# secret handling (issues #58 and #63)
#
# The model API key and any credentials embedded in AGENTKIT_API_BASE must
# never be exposed to:
#   * serialized trajectory/template context,
#   * the exec environment of worker/daemon/supervisor/sealed-check processes,
#   * other same-uid processes via /proc/<pid>/environ or /proc/<pid>/mem,
#   * persisted artifacts (trajectory, patch, events, logs, inbox cards).
# The key travels only over a private inherited pipe file descriptor or in
# process memory, never through a child environment.  On Linux every process
# holding a credential sets PR_SET_DUMPABLE=0 (best effort); full sandbox/uid
# separation remains a separate, larger change.
# ---------------------------------------------------------------------------

PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3
REDACTED = "***REDACTED***"

# Env-var names treated as secrets: never forwarded to any child environment.
# This is deliberately broader than the suffix blacklist used in #58: names
# such as AWS_SECRET_ACCESS_KEY, AWS_ACCESS_KEY_ID, LITELLM_MASTER_KEY and
# DB_PASSWORD do not share a single suffix but are all credentials.
SECRET_ENV_SUFFIXES = (
    "_API_KEY",
    "_ACCESS_KEY",
    "_MASTER_KEY",
    "_SECRET_KEY",
    "_PRIVATE_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_PASSWD",
    "_CREDENTIAL",
    "_CREDENTIALS",
)
SECRET_ENV_EXACT = frozenset(
    {
        "API_KEY",
        "TOKEN",
        "SECRET",
        "PASSWORD",
        "CREDENTIAL",
        "CREDENTIALS",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID",
        "LITELLM_MASTER_KEY",
        "DB_PASSWORD",
    }
)
_SECRET_ENV_CONTAINS = (
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "API_KEY",
    "ACCESS_KEY",
    "MASTER_KEY",
    "PRIVATE_KEY",
)

# Minimal whitelist for manager-sealed checks: no AGENTKIT_* and no secrets.
# Only what an arbitrary build/test command legitimately needs to run.
SEALED_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "TMPDIR",
    "TMP",
    "TEMP",
    "TZ",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "PYTHONPATH",
)

# Worker/supervisor/guardian environment: the sealed-check whitelist plus the
# small, non-secret runtime configuration those agentkit processes need.
# Everything else (including arbitrary cloud/DB credentials that do not match
# the old *_API_KEY blacklist) is dropped.
WORKER_ENV_ALLOWLIST = tuple(
    dict.fromkeys(
        (
            *SEALED_ENV_ALLOWLIST,
            "PYTHONPATH",
            "MSWEA_SILENT_STARTUP",
            "MSWEA_COST_TRACKING",
            "MSWEA_DOCKER_EXECUTABLE",
            "AGENTKIT_MODEL",
            "AGENTKIT_MODEL_CLIENT",
            "AGENTKIT_API_BASE",
            "AGENTKIT_CONTEXT_WINDOW",
            "AGENTKIT_STUB_TRANSCRIPT",
            "AGENTKIT_DOCKER_EXECUTABLE",
            "AGENTKIT_DOCKER_IMAGE",
            "AGENTKIT_DOCKER_CWD",
            "AGENTKIT_ENVIRONMENT",
            "AGENTKIT_ENVIRONMENT_CLASS",
        )
    )
)

# In-process API key holder. Set from an inherited pipe fd (or the process's
# own environment for user-invoked CLI commands). Never written to disk and
# never copied into a child's environment.
_PROCESS_API_KEY: str | None = None


def is_secret_env_name(name: object) -> bool:
    """True for env names that look like credentials."""
    upper = str(name).upper()
    if upper in SECRET_ENV_EXACT or upper.endswith(SECRET_ENV_SUFFIXES):
        return True
    return any(token in upper for token in _SECRET_ENV_CONTAINS)


def _linux_prctl(option: int, arg2: int = 0) -> bool:
    """Best-effort Linux prctl(); returns False on non-Linux or any error."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return int(libc.prctl(int(option), int(arg2), 0, 0, 0)) == 0
    except Exception:  # noqa: BLE001 - hardening must never crash the manager
        return False


def disable_dumpable() -> bool:
    """Set PR_SET_DUMPABLE=0 (best effort, Linux only)."""
    return _linux_prctl(PR_SET_DUMPABLE, 0)


def restore_dumpable() -> bool:
    """Restore PR_SET_DUMPABLE=1 after a worker has dropped its credential."""
    return _linux_prctl(PR_SET_DUMPABLE, 1)


def get_dumpable() -> int | None:
    """Return PR_GET_DUMPABLE when supported, else None."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        value = int(libc.prctl(int(PR_GET_DUMPABLE), 0, 0, 0, 0))
        return value if value in (0, 1, 2) else None
    except Exception:  # noqa: BLE001
        return None


def _api_base_has_credentials(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if parts.username or parts.password:
        return True
    for key, _val in parse_qsl(parts.query, keep_blank_values=True):
        if _is_credential_param(key):
            return True
    return False


def env_needs_scrub(base: dict[str, str] | None = None) -> bool:
    """True when *base* carries credentials or vars outside the worker whitelist."""
    src = os.environ if base is None else base
    allowed = set(WORKER_ENV_ALLOWLIST)
    for name, value in src.items():
        if is_secret_env_name(name):
            return True
        if name not in allowed:
            return True
        if name == "AGENTKIT_API_BASE" and _api_base_has_credentials(value):
            return True
    return False


def scrub_secret_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of *base* (default os.environ) without secret env vars."""
    src = os.environ if base is None else base
    return {k: v for k, v in src.items() if not is_secret_env_name(k)}


def minimal_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Minimal whitelist environment for sealed checks (no secrets, no AGENTKIT_*)."""
    src = os.environ if base is None else base
    return {k: v for k, v in src.items() if k in SEALED_ENV_ALLOWLIST}


def set_process_api_key(key: str | None) -> None:
    global _PROCESS_API_KEY
    _PROCESS_API_KEY = key or None
    if _PROCESS_API_KEY:
        disable_dumpable()


def get_process_api_key() -> str | None:
    return _PROCESS_API_KEY


def harden_if_credentials() -> bool:
    """Set dumpable=0 when this process has any credential in env/memory."""
    has = bool(_PROCESS_API_KEY)
    if not has:
        try:
            has = any(
                is_secret_env_name(name) and bool(value)
                for name, value in os.environ.items()
            )
        except Exception:  # noqa: BLE001
            has = False
    if not has:
        try:
            has = _api_base_has_credentials(os.environ.get("AGENTKIT_API_BASE"))
        except Exception:  # noqa: BLE001
            has = False
    if has:
        disable_dumpable()
    return has


def read_secret_fd(fd: int | None) -> str | None:
    """Read a one-shot secret from an inherited pipe fd and close it."""
    if fd is None:
        return None
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(int(fd), 4096)
            if not chunk:
                break
            chunks.append(chunk)
        data = b"".join(chunks).decode("utf-8", errors="replace")
        return data or None
    except OSError:
        return None
    finally:
        try:
            os.close(int(fd))
        except OSError:
            pass


def make_secret_pipe(secret: str | None) -> int | None:
    """Create a pipe pre-loaded with *secret*; return the read fd for pass_fds."""
    if not secret:
        return None
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, str(secret).encode("utf-8"))
    finally:
        os.close(write_fd)
    return read_fd


def worker_extra_env_allowlist(
    brief: object = None, base: dict[str, str] | None = None
) -> set[str]:
    """Extra per-run names that may pass the worker whitelist.

    Only two categories are admitted:
      * explicit, non-secret Docker ``forward_env`` names from the run brief
        (the operator explicitly opted into forwarding them);
      * the FAKE_DOCKER_* fixture variables used by the repository's fake
        docker executable under pytest.  They are namespaced test controls and
        are still filtered by the credential-name predicate.
    """
    src = os.environ if base is None else base
    out: set[str] = set()
    if isinstance(brief, dict):
        spec = brief.get("environment")
        if isinstance(spec, dict):
            forward = spec.get("forward_env")
            if isinstance(forward, (list, tuple)):
                for name in forward:
                    if isinstance(name, str) and name and not is_secret_env_name(name):
                        out.add(name)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        for name in src:
            if name.startswith("FAKE_DOCKER_") and not is_secret_env_name(name):
                out.add(name)
    return out


def worker_env(
    base: dict[str, str] | None = None,
    *,
    extra_allow: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, str]:
    """Environment for supervisor/worker/guardian subprocesses: strict whitelist.

    Only names in ``WORKER_ENV_ALLOWLIST`` (plus an explicit per-run
    ``extra_allow`` set for opted-in Docker forward_env names) are copied.
    Secret-looking names are always dropped even if explicitly listed.  The
    package root and vendor dir are prepended to PYTHONPATH.
    """
    src = os.environ if base is None else base
    allowed = set(WORKER_ENV_ALLOWLIST)
    if extra_allow:
        allowed.update(str(k) for k in extra_allow)
    env = {
        k: v
        for k, v in src.items()
        if k in allowed and not is_secret_env_name(k)
    }
    nxt = str(next_dir_of_package())
    vendor = str(next_dir_of_package() / "vendor")
    parts = [nxt, vendor]
    existing = env.get("PYTHONPATH", "")
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["MSWEA_SILENT_STARTUP"] = "1"
    env.setdefault("MSWEA_COST_TRACKING", "ignore_errors")
    return env


# ---------------------------------------------------------------------------
# redaction helpers (issue #63)
# ---------------------------------------------------------------------------

_SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "api_key_value",
        "authorization",
        "auth",
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "password",
        "passwd",
        "credential",
        "credentials",
    }
)
_CREDENTIAL_QUERY_PARAMS = frozenset(
    {
        "api_key",
        "apikey",
        "key",
        "token",
        "access_token",
        "refresh_token",
        "auth",
        "authorization",
        "secret",
        "password",
        "passwd",
        "credential",
        "credentials",
    }
)
_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^/\s@?#]+)@")
_QUERY_CRED_RE = re.compile(
    r"([?&#](?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"token|secret|password|passwd|key|credential|credentials|authorization)=)"
    r"([^&#\s\"'<>]+)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=\-]{6,})")
_HEADER_CRED_RE = re.compile(
    r"(?i)((?:x-api-key|api-key|authorization)\s*[:=]\s*[\"']?)([^\"'\s,}]+)"
)


def _is_credential_param(name: object) -> bool:
    key = str(name).strip().lower().replace("-", "_")
    return key in _CREDENTIAL_QUERY_PARAMS


def _is_secret_field(name: object) -> bool:
    low = str(name).strip().lower().replace("-", "_")
    return low in _SECRET_FIELD_NAMES or is_secret_env_name(name)


def _url_credential_values(text: str) -> set[str]:
    """Extract userinfo/query credential values embedded in URLs/text."""
    values: set[str] = set()

    def add(raw: object) -> None:
        if not isinstance(raw, str) or not raw:
            return
        values.add(raw)
        decoded = unquote(raw)
        if decoded:
            values.add(decoded)

    if not isinstance(text, str) or not text:
        return values
    for match in _URL_USERINFO_RE.finditer(text):
        info = match.group(2)
        add(info)
        if ":" in info:
            user, password = info.split(":", 1)
            add(user)
            add(password)
    for match in _QUERY_CRED_RE.finditer(text):
        add(match.group(2))
    try:
        parts = urlsplit(text)
        if parts.username:
            add(parts.username)
        if parts.password:
            add(parts.password)
        for key, val in parse_qsl(parts.query, keep_blank_values=True):
            if _is_credential_param(key):
                add(val)
    except (TypeError, ValueError):
        pass
    return values


def _secret_variants(secret: str) -> set[str]:
    """All common textual encodings of a credential that must be redacted."""
    text = str(secret)
    if not text:
        return set()
    out: set[str] = {text}
    if len(text) >= 3:
        out.add(quote(text, safe=""))
        out.add(quote_plus(text))
        escaped = json.dumps(text)[1:-1]
        if escaped:
            out.add(escaped)
    if len(text) >= 4:
        try:
            raw = text.encode("utf-8", "surrogatepass")
        except UnicodeEncodeError:
            return {v for v in out if v}
        b64 = base64.b64encode(raw).decode("ascii")
        b64url = base64.urlsafe_b64encode(raw).decode("ascii")
        for encoded in (b64, b64.rstrip("="), b64url, b64url.rstrip("=")):
            if encoded:
                out.add(encoded)
        hx = raw.hex()
        if hx:
            out.add(hx)
            out.add(hx.upper())
    return {v for v in out if v}


def _collect_redaction_secrets(extra: object = None) -> set[str]:
    values: set[str] = set()
    if _PROCESS_API_KEY:
        values.add(_PROCESS_API_KEY)
    try:
        for name, value in os.environ.items():
            if is_secret_env_name(name) and value:
                values.add(value)
    except Exception:  # noqa: BLE001
        pass
    try:
        api_base = os.environ.get("AGENTKIT_API_BASE")
        if api_base:
            values.update(_url_credential_values(api_base))
    except Exception:  # noqa: BLE001
        pass
    if isinstance(extra, str):
        if extra:
            values.add(extra)
    elif extra:
        try:
            for item in extra:
                if item:
                    values.add(str(item))
        except TypeError:
            if extra:
                values.add(str(extra))
    return values


def _redact_text_with(text: str, secrets: set[str]) -> str:
    out = _URL_USERINFO_RE.sub(lambda m: m.group(1) + REDACTED + "@", text)
    out = _QUERY_CRED_RE.sub(lambda m: m.group(1) + REDACTED, out)
    out = _HEADER_CRED_RE.sub(lambda m: m.group(1) + REDACTED, out)
    out = _BEARER_RE.sub(lambda m: m.group(1) + REDACTED, out)
    variants: set[str] = set()
    for secret in secrets:
        variants.update(_secret_variants(secret))
    for variant in sorted(variants, key=len, reverse=True):
        if variant and variant in out:
            out = out.replace(variant, REDACTED)
    return out


def redact_text(text: str, secrets: object = None) -> str:
    """Redact API-base credentials and all encoded forms of known secrets."""
    if not isinstance(text, str) or not text:
        return text
    return _redact_text_with(text, _collect_redaction_secrets(secrets))


def redact_value(value: object, extra_secrets: object = None) -> object:
    """Deep-copy *value*, redacting credential fields, URLs and encoded keys."""
    secrets = _collect_redaction_secrets(extra_secrets)

    def visit(item: object) -> object:
        if isinstance(item, dict):
            out: dict[object, object] = {}
            for key, val in item.items():
                if _is_secret_field(key):
                    if isinstance(val, (str, int, float)) and str(val):
                        out[key] = REDACTED
                    elif val is None or val == "":
                        out[key] = val
                    else:
                        out[key] = REDACTED
                else:
                    out[key] = visit(val)
            return out
        if isinstance(item, (list, tuple)):
            return [visit(entry) for entry in item]
        if isinstance(item, str):
            return _redact_text_with(item, secrets)
        return item

    return visit(value)


def redact_file(path: Path) -> bool:
    """Rewrite *path* with secrets redacted when any were found."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    redacted = redact_text(text)
    if redacted == text:
        return False
    try:
        fd, tmp = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".redact", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(redacted)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        try:
            path.write_text(redacted, encoding="utf-8")
        except OSError:
            return False
    return True


def scrub_run_files(run_dir: Path) -> None:
    """Best-effort redaction of every persisted run artifact that can hold text."""
    run_dir = Path(run_dir)
    for name in (
        "trajectory.json",
        "patch.diff",
        "events.jsonl",
        "worker.log",
        "supervisor.log",
        "sealed-check.log",
        "status.json",
        "brief.json",
        "extract_error.txt",
    ):
        redact_file(run_dir / name)


def scrub_inbox_dir(inbox_dir: Path) -> None:
    """Best-effort redaction of escalation cards already on disk."""
    inbox_dir = Path(inbox_dir)
    if not inbox_dir.is_dir():
        return
    try:
        paths = list(inbox_dir.iterdir())
    except OSError:
        return
    for path in paths:
        if path.is_file() and not path.is_symlink() and path.suffix == ".json":
            redact_file(path)
