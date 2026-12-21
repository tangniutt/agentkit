# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""M-13 task system, M-14 worktree isolation, M-15 anti-cheat report, M-16 budgets.

Design (ideas from Grok Workhorse delegate/wait/result + recover-on-restart, worker-bridge
per-task worktree + independent verification, LooppooL "the verifier assumes the worker
lies"; all MIT, no code copied):

- No long-lived daemon. Each task runs in its own detached process (`agentkit _task-run ID`).
  All state is on disk under .agentkit/tasks/<id>/task.json. Any task command first
  *recovers* (a running task whose process is gone becomes `interrupted`) and then
  *schedules* (starts queued tasks up to the global concurrency limit). Finishing workers
  schedule too, so the queue drains without a daemon.
- Each task gets branch agentkit/<id> checked out at .agentkit/worktrees/<id> from HEAD.
- When the worker stops (submitted, failed, budget, ...) the verifier copies the worker's
  diff onto a fresh detached worktree at the base commit and re-runs the checks there.
"""

from __future__ import annotations

import atexit
try:
    import fcntl
except ImportError:  # Windows: direct mode works; dispatch is rejected explicitly below.
    fcntl = None
import fnmatch
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

from . import supervisor as SV
from . import statemachine as SM
from . import verify as V
from .config import config_error, load_config, mcp_servers, model_configured, saved_credentials_allowed, task_settings
from .core import AKError, Ctx, Result, atomic_write, dumps, fill_lines, require_config, room_for
from .executor import EXECUTOR, SpawnPolicy
from .events import ERRORS, EventLog
from .protocol import SandboxStatus
from .redact import redact, register_secret

VERDICT_CODES = {"fail": "AK-VERIFY-FAIL", "invalid": "AK-ENV-INVALID", "needs_review": "AK-VERIFY-SUSPICIOUS"}
_READONLY_GOAL = re.compile(r"\b(investigate|inspect|explain|find|analyse|analyze|describe|report|summarise|summarize|audit|review)\b", re.I)
TERMINAL = {"done", "failed", "stopped", "cancelled", "interrupted", "paused"}
EFFORTS = ("low", "medium", "high")
MAX_FAST_CHECKS = 8
RESUMABLE = {"paused", "interrupted", "stopped"}
ACTIVE = {"running", "verifying"}
STATUS_CHARS = 400  # < 100 tokens
REPORT_CHARS = 300 * 4
DEFAULT_CONCURRENCY = 2
SANDBOX_RECOVERY = 'install bubblewrap, or set [sandbox] mode = "policy" in .agentkit/config.toml (no process jail)'
_JUNK = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache)/|\.pyc$")
_SKIP_MARK = re.compile(
    r"pytest\.mark\.(skip|xfail)|@unittest\.skip|\.skipTest\(|pytest\.skip\(|\b(it|test|describe)\.skip\(|\bx(it|describe)\(|t\.Skip\(|#\[ignore\]|@Disabled|@Ignore"
)
_HARDCODE_IF = re.compile(r"^\s*if\s*\(?\s*[\w.\[\]'\"]+\s*={2,3}\s*(-?\d[\w.]*|'[^']*'|\"[^\"]*\")")
_RETURN_LIT = re.compile(r"\breturn\s+(-?\d[\w.]*|'[^']*'|\"[^\"]*\"|True|False|true|false)\s*;?\s*$")
# `if n == 0: return "0 B"` is a base case, not a test-input special case: one comparison against a boundary
# value whose returned literal is itself trivial or spelled out in the goal. Anything else stays suspect.
_BOUNDARY = {"0", "0.0", "1", "-1", "''", '""'}
_TRIVIAL_RET = _BOUNDARY | {"True", "False", "true", "false"}


def _hardcode_suspect(line: str, nxt: str, goal: str) -> bool:
    m = _HARDCODE_IF.search(line)
    if not m:
        return False
    r = _RETURN_LIT.search(line) or _RETURN_LIT.search(nxt or "")
    if not r:
        return False
    cond = line.split(":", 1)[0] if ":" in line else line
    single = not re.search(r"\b(and|or)\b|&&|\|\|", cond)
    if single and m.group(1) in _BOUNDARY:
        ret = r.group(1)
        lit = ret[1:-1] if ret[:1] in "'\"" else ret
        if ret in _TRIVIAL_RET or (lit and lit in (goal or "")):
            return False
    return True


# ---------------------------------------------------------------- store


def tasks_dir(root: Path) -> Path:
    d = root / ".agentkit" / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    return d


@contextmanager
def locked(root: Path):
    p = tasks_dir(root) / ".lock"
    with open(p, "a+b") as f:
        if fcntl is not None:
            fcntl.flock(f, fcntl.LOCK_EX)
        else:
            import msvcrt

            if f.seek(0, os.SEEK_END) == 0:
                f.write(b"\0")
                f.flush()
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(f, fcntl.LOCK_UN)
            else:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def tpath(root: Path, tid: str) -> Path:
    if not re.match(r"^t[0-9a-f]{6,12}$", tid or ""):
        raise AKError(f"invalid task id '{str(tid)[:40]}'", "ids look like t1a2b3c", "agentkit task status")
    return tasks_dir(root) / tid


def load(root: Path, tid: str) -> dict:
    p = tpath(root, tid) / "task.json"
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        raise AKError(f"unknown task '{tid}'", "no such task in this repo", "agentkit task status")


def save(root: Path, t: dict):
    t["updated"] = time.time()
    d = tpath(root, t["id"])
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f"task.json.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(redact(t), ensure_ascii=False, indent=1))
    os.replace(tmp, d / "task.json")


def update(root: Path, tid: str, **fields) -> dict:
    with locked(root):
        t = load(root, tid)
        t.update(fields)
        save(root, t)
        return t


def _enter(t: dict, to: str, actor: str = "system", reason: str = "", frm: Optional[str] = None) -> dict:
    """Record one machine transition on an in-memory record; never abort a write.

    Internal writers (recover, scheduler, runner) must not turn a bookkeeping mismatch on a
    legacy record into a crashed task, so a refused edge is recorded as such instead of
    raised. The public :func:`agentkit.statemachine.transition` is strict; callers that
    need the guarantee (``decide``) call it directly.
    """
    try:
        return SM.transition(t, to, actor, reason=reason, frm=frm)
    except AKError as e:
        log = t.get("state_events")
        if not isinstance(log, list):
            log = []
        log.append({"from": SM.derive_state(t), "to": to, "actor": actor, "ts": round(time.time(), 3),
                    "reason": f"refused: {e.what}"[:300]})
        t["state_events"] = log[-100:]
        return {}


def update_state(root: Path, tid: str, to: str, actor: str = "system", *,
                 _reason: str = "", **fields) -> dict:
    """Persist a validated state transition together with the usual field update.

    The transition's own ``_reason`` is keyword-only so a caller's ``reason`` field stays a
    record field exactly as it always was (``update(root, tid, reason=...)``).
    """
    with locked(root):
        t = load(root, tid)
        _enter(t, to, actor, reason=_reason)
        t.update(fields)
        save(root, t)
        return t


def all_tasks(root: Path) -> list:
    out = []
    for d in sorted(tasks_dir(root).iterdir()):
        p = d / "task.json"
        if d.is_dir() and p.exists():
            try:
                out.append(json.loads(p.read_text()))
            except ValueError:
                pass
    return sorted(out, key=lambda t: t.get("created", 0))


def _set_sandbox_state(root: Path, tid: str, state: str, provider: Optional[str] = None, *,
                       lock: bool = True) -> None:
    from . import sandbox as S

    task = load(root, tid)
    current = task.get("sandbox_status")
    if not isinstance(current, dict):
        current = {"sandbox_id": f"sandbox-{tid}", "task_id": tid,
                   "provider": provider or ("bubblewrap" if task.get("sandbox") == "bwrap" else "policy" if task.get("sandbox") == "policy" else "none"),
                   "capabilities": S.capabilities() if task.get("sandbox") == "bwrap" else S.policy_capabilities() if task.get("sandbox") == "policy" else S.no_sandbox_capabilities()}
    if provider:
        current["provider"] = provider
        current["capabilities"] = S.capabilities() if provider == "bubblewrap" else S.policy_capabilities() if provider == "policy" else S.no_sandbox_capabilities()
    status = SandboxStatus.from_dict({**current, "state": state})
    if lock:
        update(root, tid, sandbox_status=status.to_dict())
    else:
        task["sandbox_status"] = status.to_dict()
        save(root, task)


# ---------------------------------------------------------------- process liveness


def pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        return b"_task-run" in cmd  # guards against PID reuse
    except (OSError, IndexError):
        return True


def recover(root: Path) -> list:
    """Running tasks whose process is gone -> interrupted (state survives crashes/restarts)."""
    changed = []
    for t in all_tasks(root):
        if t.get("status") in ACTIVE and not pid_alive(t.get("pid")):
            prior = SM.derive_state(t)
            t["status"] = "interrupted"
            t["reason"] = "worker process ended unexpectedly (crash / kill / reboot); worktree kept; continue with agentkit task resume ID"
            t["ended"] = time.time()
            t["error_code"] = "AK-TASK-INTERRUPTED"
            t.setdefault("component", "worker")
            _enter(t, SM.INTERRUPTED, reason="worker process died", frm=prior)
            EventLog(root, t["id"], "task").emit("interrupted", step=t.get("rounds"), error_code="AK-TASK-INTERRUPTED")
            save(root, t)
            changed.append(t["id"])
        elif t.get("status") == "starting":
            updated = float(t.get("updated") or t.get("created") or time.time())
            alive = pid_alive(t.get("pid"))
            if not alive or time.time() - updated > 30:
                if alive:
                    try:
                        if os.name == "posix":
                            os.killpg(int(t["pid"]), signal.SIGKILL)
                        else:
                            os.kill(int(t["pid"]), signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                sandbox_failed = t.get("sandbox") == "bwrap"
                detail = ""
                startup_error = None
                try:
                    detail = (tpath(root, t["id"]) / "worker.log").read_text(encoding="utf-8", errors="replace").strip()
                    for line in reversed(detail.splitlines()):
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        error = record.get("error") if isinstance(record, dict) else None
                        code = str(error.get("code") or "") if isinstance(error, dict) else ""
                        if (isinstance(record, dict) and record.get("ok") is False and isinstance(error, dict)
                                and code in ERRORS):
                            startup_error = error
                            break
                except OSError:
                    pass
                if startup_error:
                    code = startup_error["code"]
                    reason = "worker process exited before startup: " + redact(str(startup_error.get("what") or code))[:300]
                else:
                    code = "AK-SANDBOX-UNAVAILABLE" if sandbox_failed else "AK-TASK-INTERRUPTED"
                    reason = ("sandbox worker exited before startup" if sandbox_failed else
                              "worker process exited before startup")
                    if detail:
                        reason += ": " + redact(detail[-240:])
                _enter(t, SM.INFRA_FAILED if sandbox_failed else SM.FAILED,
                       reason="worker died before startup", frm=SM.QUEUED)
                t.update(status="failed", reason=reason[:400], ended=time.time(), error_code=code,
                         component="sandbox" if sandbox_failed else "worker")
                EventLog(root, t["id"], "task").emit("startup_failed", step=t.get("rounds"), error_code=code,
                                                      why=reason[:300])
                save(root, t)
                _set_sandbox_state(root, t["id"], "failed", lock=False)
                _close_task_credential(root, t, "sandbox_failed" if sandbox_failed else "startup_failed")
                changed.append(t["id"])
    return changed


def concurrency(cfg: dict) -> int:
    try:
        return max(1, int((cfg.get("tasks") or {}).get("concurrency", DEFAULT_CONCURRENCY)))
    except (TypeError, ValueError):
        return DEFAULT_CONCURRENCY


def max_handoffs(cfg: dict) -> int:
    try:
        return max(0, int((cfg.get("tasks") or {}).get("max_handoffs", 2)))
    except (TypeError, ValueError):
        return 2


def auto_retry_handoffs(cfg: dict) -> int:
    """Handoffs allowed in the run loop's auto-retry.

    The documented table is [tasks]; the loop historically read [worker] (prd-v1.0),
    so that key stays honoured as a fallback. Absent in both means the documented 2.
    """
    tables = [(cfg.get("tasks") or {}), (cfg.get("worker") or {})]
    value = next((t["max_handoffs"] for t in tables if t.get("max_handoffs") is not None), 2)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 2


def _stop_proxy(proc) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)


def _worker_mcp_env(cfg: dict, t: dict, env: dict) -> dict:
    """S7: hand the worker the MCP env VALUES by NAME, never by a generated config or argv.

    The registry lists env variable NAMES per server. The worker process gets those variables
    from the manager environment only when the task has a grant for that server (so an
    ungranted server's secrets never enter the worker at all); the generated MCP config keeps
    ``${NAME}`` references, and the CLI expands them from this environment. Values are
    registered with the redactor so they cannot reach logs or a report."""
    from .config import mcp_server_spec

    grants = {str(g.get("server")) for g in t.get("mcp_grants") or [] if isinstance(g, dict)}
    if not grants:
        return env
    out = dict(env)
    for name in sorted(grants):
        spec = mcp_server_spec(cfg, name) or {}
        for key in spec.get("env") or []:
            value = os.environ.get(key)
            if value:
                register_secret(value)
                out[key] = value
    return out


def schedule(root: Path) -> None:
    cfg = load_config(root)
    require_config(cfg)
    with locked(root):
        recover(root)
        ts = all_tasks(root)
        running = sum(1 for t in ts if t.get("status") in ACTIVE | {"starting"})
        for t in ts:
            if running >= concurrency(cfg):
                break
            _finalize_task_credential(root, t)
            if t.get("status") != "queued":
                continue
            credential_error = _ensure_task_credential(root, cfg, t, allow_bind=True)
            if credential_error:
                _enter(t, SM.FAILED, reason="credential denied", frm=SM.QUEUED)
                t.update(status="failed", reason=credential_error, ended=time.time(), error_code="AK-CONFIG",
                         component="credentials")
                _close_task_credential(root, t, "credential_denied")
                save(root, t)
                continue
            d = tpath(root, t["id"])
            logf = open(d / "worker.log", "ab")
            env = selected_worker_env(cfg, t.get("backend", "builtin"), t.get("model", ""),
                                      include_secret=os.name != "posix")
            env = _worker_mcp_env(cfg, t, env)
            env["PYTHONUNBUFFERED"] = "1"
            env.update(guard_env(root))
            command = [sys.executable, "-I", "-B", "-u", "-m", "agentkit", "--root", str(root), "_task-run", t["id"]]
            base_command = command
            from . import sandbox as S

            smode = S.mode(cfg)
            if smode == "policy" and S.restricted_network(cfg):
                logf.close()
                _enter(t, SM.INFRA_FAILED, reason="sandbox configuration failure", frm=SM.QUEUED)
                t.update(status="failed", reason="policy sandbox requires shared network; use bubblewrap for isolated/allowlist",
                         ended=time.time(), error_code="AK-CONFIG", component="sandbox")
                save(root, t)
                _set_sandbox_state(root, t["id"], "failed", lock=False)
                _close_task_credential(root, t, "sandbox_failed")
                continue
            sandboxed = False
            network = S.network_enabled(cfg)
            domains = None
            proxy_proc = None
            pid_file = ready_file = None
            if smode not in ("off", "policy"):
                try:
                    backend = t.get("backend", "builtin")
                    if backend in ("codex", "opencode", "qoder", "cursor", "claude_code"):
                        from .backends import (claude_code_config, codex_config, cursor_config,
                                               opencode_config, qoder_config)

                        backend_cfg = (codex_config(cfg) if backend == "codex" else
                                       opencode_config(cfg) if backend == "opencode" else
                                       qoder_config(cfg) if backend == "qoder" else
                                       claude_code_config(cfg) if backend == "claude_code" else cursor_config(cfg))
                        _check_credential_policy(cfg, backend, backend_cfg, root, "schedule", t["id"])
                    domains = S.network_domains(cfg)
                    import agentkit

                    pkg_root = Path(agentkit.__file__).resolve().parent.parent
                    host_home = Path.home()
                    host_xdg = {
                        "XDG_CONFIG_HOME": Path(os.environ.get("XDG_CONFIG_HOME") or host_home / ".config").resolve(),
                        "XDG_DATA_HOME": Path(os.environ.get("XDG_DATA_HOME") or host_home / ".local" / "share").resolve(),
                        "XDG_CACHE_HOME": Path(os.environ.get("XDG_CACHE_HOME") or host_home / ".cache").resolve(),
                        "XDG_STATE_HOME": Path(os.environ.get("XDG_STATE_HOME") or host_home / ".local" / "state").resolve(),
                        "XDG_RUNTIME_DIR": Path(os.environ.get("XDG_RUNTIME_DIR") or host_home / ".runtime").resolve(),
                    }
                    masked_paths = [host_home, *host_xdg.values()]
                    ro_paths = list(dict.fromkeys((pkg_root, root)))
                    lock_path = d.parent / ".lock"
                    open(lock_path, "a+b").close()
                    state_dirs = [root / ".agentkit" / name for name in ("evidence", "retrospectives")]
                    backend_paths = []
                    if t.get("backend") == "opencode":
                        from .backends import opencode_state_paths

                        backend_paths = opencode_state_paths(cfg)
                    elif t.get("backend") == "qoder":
                        from .backends import qoder_config_dir, qoder_state_paths

                        qdir = qoder_config_dir(cfg, root)
                        try:
                            qdir.relative_to(root.resolve())
                            qdir_local = True
                        except ValueError:
                            qdir_local = False
                        backend_paths = qoder_state_paths(cfg, root) if saved_credentials_allowed(cfg) or qdir_local else []
                    elif t.get("backend") == "cursor":
                        from .backends import cursor_config, cursor_state_paths

                        backend_paths = cursor_state_paths(cfg, root) if cursor_config(cfg).get("config_dir") else []
                    # P0-A: bind only this task's own admin dir rw, never the whole worktrees
                    # dir (that let one task tamper with another's commondir/gitfile). The
                    # commondir/gitdir link files are read-only to the worker.
                    own_admin = _worktree_admin_dir(root, t["id"])
                    own_admin.mkdir(parents=True, exist_ok=True)
                    for path in state_dirs + backend_paths:
                        path.mkdir(parents=True, exist_ok=True)
                    extra_ro, extra_writable = _script_sandbox_flags(cfg, t, root / t["worktree"])
                    for path in extra_ro:
                        path.mkdir(parents=True, exist_ok=True)
                    sandbox_environment(env, d, t.get("backend", "builtin"), backend_paths, host_home, host_xdg)
                    net_dir = None
                    if domains is not None:
                        net_dir = Path(tempfile.mkdtemp(prefix=f"aknet-{t['id']}-", dir=tempfile.gettempdir()))
                        socket_path = net_dir / "proxy.sock"
                        pid_file = net_dir / "worker.pid"
                        ready_file = net_dir / "ready"
                        env["AGENTKIT_NET_PROXY_SOCKET"] = str(socket_path)
                    # P0-A: the git-dir link files stay read-only inside the rw admin dir
                    # (a worker may write its own index/HEAD, never redirect its git dir).
                    link_files = [p for p in (own_admin / "commondir", own_admin / "gitdir",
                                              own_admin / "config.worktree",  # extensions.worktreeConfig
                                              root / t["worktree"] / ".git") if p.exists()]
                    command = S.wrap(command, root / t["worktree"], d, root / ".agentkit" / "logs",
                                     network=network, ro_paths=ro_paths + extra_ro, masked_paths=masked_paths,
                                     writable_paths=[lock_path, own_admin, *state_dirs, *backend_paths,
                                                     *extra_writable, *([net_dir] if net_dir else [])],
                                     ro_files=link_files)
                    sandboxed = True
                    if domains is not None:
                        proxy_args = [sys.executable, "-I", "-B", "-u", "-m", "agentkit.netproxy", "host", "--socket", str(socket_path),
                                      "--pid-file", str(pid_file), "--ready-file", str(ready_file)]
                        for domain in domains:
                            proxy_args += ["--allow", domain]
                        proxy_env = {"PATH": env.get("PATH", "")}
                        if env.get("AGENTKIT_NETPROXY_DEBUG"):
                            proxy_env["AGENTKIT_NETPROXY_DEBUG"] = "1"
                        proxy_proc = EXECUTOR.spawn(SpawnPolicy(
                            kind="supervisor", argv=tuple(proxy_args), env_mode="explicit",
                            env=tuple(proxy_env.items()), stdin="devnull", stdout="file", stderr="file",
                            stdout_handle=logf, stderr_handle=logf))
                        deadline = time.monotonic() + 5
                        while not ready_file.exists() and proxy_proc.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.02)
                        if not ready_file.exists():
                            raise S.SandboxUnavailable("sandbox network proxy failed to start")
                except S.SandboxUnavailable as e:
                    _stop_proxy(proxy_proc)
                    logf.close()
                    _enter(t, SM.INFRA_FAILED, reason="sandbox unavailable", frm=SM.QUEUED)
                    t.update(status="failed", reason=f"sandbox unavailable: {e}", ended=time.time(),
                             error_code="AK-SANDBOX-UNAVAILABLE", component="sandbox")
                    save(root, t)
                    _set_sandbox_state(root, t["id"], "failed", lock=False)
                    _close_task_credential(root, t, "sandbox_failed")
                    continue
                except AKError as e:
                    _stop_proxy(proxy_proc)
                    logf.close()
                    _enter(t, SM.INFRA_FAILED if e.code in SM.INFRA_CODES else SM.FAILED,
                           reason="sandbox setup failed", frm=SM.QUEUED)
                    t.update(status="failed", reason=e.what, ended=time.time(), error_code=e.code, component="task")
                    save(root, t)
                    _set_sandbox_state(root, t["id"], "failed", lock=False)
                    _close_task_credential(root, t, "sandbox_failed")
                    continue
                except ValueError as e:
                    _stop_proxy(proxy_proc)
                    logf.close()
                    _enter(t, SM.INFRA_FAILED, reason="sandbox configuration failure", frm=SM.QUEUED)
                    t.update(status="failed", reason=str(e), ended=time.time(), error_code="AK-CONFIG", component="task")
                    save(root, t)
                    _set_sandbox_state(root, t["id"], "failed", lock=False)
                    _close_task_credential(root, t, "sandbox_failed")
                    continue
            if sandboxed:
                env["AGENTKIT_SANDBOX"] = "1"
                if domains is not None:
                    env["AGENTKIT_NETWORK_MODE"] = "allowlist"
            _set_sandbox_state(root, t["id"], "prepared" if sandboxed else "pending",
                               "bubblewrap" if sandboxed else "none", lock=False)
            _record_task_credential_use(root, t)
            credential_fd = None
            descriptor = _credential_descriptor(cfg, t.get("backend", "builtin"), t.get("model", ""), root)
            if os.name == "posix" and descriptor and descriptor["ref_kind"] == "env":
                value = os.environ.get(descriptor["ref"])
                if value:
                    register_secret(value)
                    credential_fd, write_fd = os.pipe()
                    with os.fdopen(write_fd, "wb") as handle:
                        handle.write(value.encode("utf-8"))
                    env["AGENTKIT_CREDENTIAL_FD"] = str(credential_fd)
                    env["AGENTKIT_CREDENTIAL_ENV"] = descriptor["ref"]
            try:
                proc = EXECUTOR.spawn(SpawnPolicy(
                    kind="supervisor", argv=tuple(command), cwd=root, env_mode="explicit",
                    env=tuple(env.items()), stdin="devnull", stdout="file", stderr="file",
                    stdout_handle=logf, stderr_handle=logf,
                    pass_fds=(credential_fd,) if credential_fd is not None else ()))
                if pid_file is not None:
                    pid_file.write_text(str(proc.pid) + "\n", encoding="ascii")
            except Exception:
                _stop_proxy(proxy_proc)
                raise
            finally:
                if credential_fd is not None:
                    os.close(credential_fd)
                logf.close()
            t["status"] = "starting"
            t["pid"] = proc.pid
            t["sandbox"] = "bwrap" if sandboxed else smode
            t["sandbox_network"] = (S.network_label(cfg) if sandboxed else "host")
            if domains is not None:
                t["sandbox_domains"] = domains
            save(root, t)
            _set_sandbox_state(root, t["id"], "running", "bubblewrap" if sandboxed else smode, lock=False)
            running += 1


def queue_pos(root: Path, tid: str) -> Optional[int]:
    q = [t["id"] for t in all_tasks(root) if t.get("status") == "queued"]
    return q.index(tid) + 1 if tid in q else None


# ---------------------------------------------------------------- git helpers


def _git(root: Path, *args, check=True, env=None) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=120, env=env)
    if check and r.returncode != 0:
        raise AKError(f"git {' '.join(args[:2])} failed", r.stderr.strip()[-300:], "agentkit doctor")
    return r.stdout


# ------------------------------------------------- P0-A: trusted host git on worktrees
#
# A worker can write its own worktree, so `<wt>/.git` (a gitfile) and
# `.git/worktrees/<id>/commondir` are worker-controlled. Host-side git must never follow
# them: a rewritten gitfile can point at an attacker directory whose config sets
# core.fsmonitor (or hooks) and the host would execute the worker's command. `trusted_git`
# pins --git-dir/--work-tree from the repository root, disables the config knobs that run
# commands, and refuses when the two files no longer say what `git worktree add` wrote.

_TRUSTED_GIT_CONFIG = ("core.fsmonitor=false", "core.hooksPath=/dev/null", "core.pager=cat")


def _git_common_dir(root: Path) -> Path:
    """The shared git dir for `root`, from the root only (never from a worktree's `.git` file)."""
    root = Path(root).resolve()
    dotgit = root / ".git"
    if dotgit.is_dir():
        return dotgit
    out = _git(root, "rev-parse", "--git-common-dir", check=False).strip()
    if out:
        p = Path(out)
        return p if p.is_absolute() else root / p
    return dotgit


def _worktree_admin_dir(root: Path, tid: str) -> Path:
    """`<common>/worktrees/<tid>` computed from the repo root, never from the worktree."""
    return _git_common_dir(root) / "worktrees" / tid


def _worktree_path(root: Path, tid: str) -> Path:
    return Path(root).resolve() / ".agentkit" / "worktrees" / tid


def _trusted_git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"})
    return env


def _trusted_git_argv(root: Path, wt: Path, *args) -> list:
    # --git-dir and --work-tree both come from `root`; -C <wt> only fixes pathspec resolution
    # (a `git add -- <path>` must be relative to the worktree, not to the manager's cwd).
    wt = Path(wt).resolve()
    argv = ["git", "-C", str(wt), f"--git-dir={_worktree_admin_dir(root, wt.name)}", f"--work-tree={wt}"]
    for item in _TRUSTED_GIT_CONFIG:
        argv += ["-c", item]
    return argv + list(args)


def _read_redirect_line(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _check_worktree_admin(root: Path, wt: Path) -> Path:
    """Refuse (AK-GIT-REDIRECT) unless the worktree's `.git` and its commondir still match create."""
    tid = wt.name
    admin = _worktree_admin_dir(root, tid)
    line = _read_redirect_line(wt / ".git")
    if line is None:
        raise AKError("task worktree has no .git file", f"{wt / '.git'} is missing or unreadable",
                      "agentkit task clean <id>; re-dispatch the task", code="AK-GIT-REDIRECT")
    if not line.startswith("gitdir:"):
        raise AKError("task worktree .git file was rewritten", "it is not the 'gitdir: <admin dir>' file that created it",
                      "the worktree's git link was tampered with; do not trust this task's changes",
                      code="AK-GIT-REDIRECT")
    target = line[len("gitdir:"):].strip()
    resolved = Path(target) if os.path.isabs(target) else (wt / target)
    try:
        ok = resolved.resolve() == admin.resolve()
    except OSError:
        ok = False
    if not ok:
        raise AKError("task worktree .git file redirects elsewhere", f"it points at {target!r}, not this task's admin dir",
                      "the worktree's git link was tampered with; do not trust this task's changes",
                      code="AK-GIT-REDIRECT")
    common = _git_common_dir(root)
    line = _read_redirect_line(admin / "commondir")
    if line is None:
        raise AKError("task worktree has no commondir", f"{admin / 'commondir'} is missing or unreadable",
                      "agentkit task clean <id>; re-dispatch the task", code="AK-GIT-REDIRECT")
    try:
        ok = (admin / line).resolve() == common.resolve()
    except OSError:
        ok = False
    if not ok:
        raise AKError("task worktree commondir was rewritten", f"it points at {line!r}, not the repository's git dir",
                      "the worktree's git link was tampered with; do not trust this task's changes",
                      code="AK-GIT-REDIRECT")
    return admin


def _run_git(argv: list, env: Optional[dict], raw: bool = False):
    """The one spawn site behind trusted_git/trusted_git_any/git_invocation (P0-A)."""
    return subprocess.run(argv, capture_output=True, text=not raw, timeout=120, env=env)


def _raise_git(args, r):
    err = r.stderr.decode("utf-8", "replace") if isinstance(r.stderr, bytes) else r.stderr
    raise AKError(f"git {' '.join(args[:2])} failed", err.strip()[-300:], "agentkit doctor")


def _materialize_tree(root: Path, base: str, dest: Path, index: Path, reset: bool = False) -> None:
    """Write the tree at ``base`` into ``dest`` without registering a git worktree.

    The verifier usually adds a detached worktree, but a sandboxed worker's jail binds the
    repository read-only (P0-A binds only the task's own admin dir), so ``git worktree add``
    inside that jail cannot create ``.git/worktrees/<name>`` and every jailed verification
    failed with ``could not create directory of '.git/worktrees/wt': Read-only file system``
    -- the task then ended ``done``/``invalid`` with no report. read-tree + checkout-index
    write only ``dest`` (the jail's writable tmp dir) and a scratch index, so the same clean
    base tree is built without touching the repository at all.
    """
    if reset:
        for child in list(dest.iterdir()):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    dest.mkdir(parents=True, exist_ok=True)
    env = _trusted_git_env()
    env["GIT_INDEX_FILE"] = str(index)
    head = ["git", f"--git-dir={_git_common_dir(root)}", f"--work-tree={dest}"]
    for item in _TRUSTED_GIT_CONFIG:
        head += ["-c", item]
    for args in (("read-tree", base), ("checkout-index", "-a", "-f", "-q")):
        r = _run_git(head + list(args), env)
        if r.returncode != 0:
            _raise_git(args, r)


def trusted_git(root: Path, wt: Path, *args, check=True, raw=False):
    """Host-side git on a worker worktree: git-dir pinned from `root`, fsmonitor/hooks off.

    Raises AK-GIT-REDIRECT when the worktree's `.git` file or commondir no longer match what
    `git worktree add` wrote (the P0-A redirect). Returns str normally, bytes when raw=True.
    """
    _check_worktree_admin(root, wt)
    r = _run_git(_trusted_git_argv(root, wt, *args), _trusted_git_env(), raw=raw)
    if check and r.returncode != 0:
        _raise_git(args, r)
    return r.stdout


def trusted_root_for(wt: Path) -> Optional[Path]:
    """The repo root when `wt` looks like `<root>/.agentkit/worktrees/<id>`, else None."""
    try:
        wt = wt.resolve()
    except OSError:
        return None
    if wt.parent.name == "worktrees" and wt.parent.parent.name == ".agentkit":
        return wt.parent.parent.parent
    return None


def trusted_git_any(wt: Path, *args, check=True, raw=False):
    """trusted_git for a task worktree, plain `git -C` for any other tree (host repo, verify copy)."""
    argv, genv = git_invocation(wt, *args)
    r = _run_git(argv, genv, raw=raw)
    if check and r.returncode != 0:
        _raise_git(args, r)
    return r.stdout


def git_invocation(wt: Path, *args) -> tuple[list, Optional[dict]]:
    """(argv, env) for a host-side git read on `wt`.

    For a dispatch worktree (a path under `<root>/.agentkit/worktrees/<id>` that `git worktree
    add` registered) this is the trusted form: git-dir pinned from the repo root, fsmonitor /
    hooks / pager disabled, and AK-GIT-REDIRECT when the git link was rewritten. Every other
    tree keeps plain `git -C` but still gets the same command-running config off, so a path the
    worker re-created as a fresh repo cannot make git run its config either.
    """
    root = trusted_root_for(wt)
    resolved = wt.resolve() if root is not None else wt
    if root is None or not _worktree_admin_dir(root, resolved.name).is_dir():
        # not a worktree this manager registered: pin nothing, but never honour its config
        argv = ["git", "-C", str(wt)]
        for item in _TRUSTED_GIT_CONFIG:
            argv += ["-c", item]
        return argv + list(args), None
    _check_worktree_admin(root, resolved)
    return _trusted_git_argv(root, resolved, *args), _trusted_git_env()


def _ensure_state_ignored(root: Path):
    gi = root / ".agentkit" / ".gitignore"
    have = gi.read_text() if gi.exists() else ""
    add = [x for x in ("tasks/", "worktrees/") if x not in have.split()]
    if not gi.exists():
        from .core import _AGENTKIT_GITIGNORE

        gi.parent.mkdir(parents=True, exist_ok=True)
        gi.write_text(_AGENTKIT_GITIGNORE)
    elif add:
        gi.write_text(have.rstrip("\n") + "\n" + "\n".join(add) + "\n")


def task_changes(wt: Path, base: str, declared: list | None = None, main_root: Path | None = None) -> dict:
    main_root = main_root or wt
    declared = V._declared_links(main_root) if declared is None else declared
    ch = V._git_changes(wt, base, declared, main_root)
    return {p: s for p, s in ch.items() if not _JUNK.search(p)}


GUARD_HOOK = "#!/bin/sh\necho 'agentkit: workers may not commit or push (M-14)' >&2\nexit 1\n"

# P0-B: marks a process tree as a worker for a given task. Set on every worker backend
# process (builtin and external); decide() refuses any accept/reject while it is present.
# Manager and group-scheduler processes never carry it. Honest limit: a same-uid worker
# could unset it -- this raises the bar, it is not cryptographic isolation.
WORKER_TASK_ENV = "AGENTKIT_WORKER_TASK"


def guard_env(root: Path) -> dict:
    """Environment for worker tool processes: a hooks dir whose pre-commit/pre-push always refuse."""
    hooks = root / ".agentkit" / "state" / "guard-hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    for h in ("pre-commit", "pre-push", "commit-msg", "pre-merge-commit"):
        p = hooks / h
        if not p.exists():
            p.write_text(GUARD_HOOK)
            p.chmod(0o755)
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": str(hooks),
            "GIT_TERMINAL_PROMPT": "0"}


_WORKER_ENV = {
    "PATH", "HOME", "USERPROFILE", "SHELL", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_PATH",
    "TERM", "COLORTERM", "NO_COLOR", "FORCE_COLOR", "CI", "GITHUB_ACTIONS", "RUNNER_OS",
    "AGENTKIT_MODEL", "AGENTKIT_SANDBOX", "AGENTKIT_NETWORK_MODE", "AGENTKIT_NET_PROXY_SOCKET",
    "AGENTKIT_USER_CONFIG_SNAPSHOT", "AGENTKIT_CREDENTIAL_FD", "AGENTKIT_CREDENTIAL_ENV",
    "AGENTKIT_NETPROXY_DEBUG", "AGENTKIT_NO_TREESITTER",
    "AGENTKIT_SEARCH_ENGINE", "AGENTKIT_LSP_TEST_COMMAND", WORKER_TASK_ENV,
}


def scrubbed_env(cfg: dict) -> dict:
    """Keep only worker runtime variables; callers add the selected backend key explicitly."""
    from .models import all_models

    env = {k: v for k, v in os.environ.items()
           if k in _WORKER_ENV or k.startswith(("PYTHON", "LC_", "XDG_"))}
    for m in all_models(cfg).values():
        if m.key_env:
            if os.environ.get(m.key_env):
                register_secret(os.environ[m.key_env])
            env.pop(m.key_env, None)
    return env


def sandbox_environment(env: dict, task_dir: Path, backend: str, backend_paths: list[Path],
                        host_home: Path, host_xdg: dict[str, Path]) -> None:
    """Keep host state invisible unless a backend path was explicitly authorized."""
    from .config import load_user_config

    task_dir.mkdir(parents=True, exist_ok=True)
    user = load_user_config()
    env["AGENTKIT_USER_CONFIG_SNAPSHOT"] = json.dumps(
        {k: user[k] for k in ("model", "models", "security") if k in user}, separators=(",", ":"))
    sandbox_home = task_dir / "home"
    sandbox_xdg = {name: task_dir / name.lower() for name in host_xdg}
    for path in [sandbox_home, *sandbox_xdg.values()]:
        path.mkdir(parents=True, exist_ok=True)
    env.update({"HOME": str(sandbox_home), "USERPROFILE": str(sandbox_home),
                **{name: str(path) for name, path in sandbox_xdg.items()}})
    for name in ("QODER_CONFIG_DIR", "CODEX_HOME", "OPENCODE_DB", "SSH_AUTH_SOCK", "SSH_ASKPASS",
                 "GPG_AGENT_INFO", "DBUS_SESSION_BUS_ADDRESS", "GIT_ASKPASS", "GIT_CREDENTIAL_HELPER",
                 "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE",
                 "GOOGLE_APPLICATION_CREDENTIALS", "AZURE_CONFIG_DIR", "KUBECONFIG", "DOCKER_CONFIG",
                 "NPM_CONFIG_USERCONFIG", "PIP_CONFIG_FILE", "CLOUDSDK_CONFIG"):
        env.pop(name, None)
    if backend == "qoder" and backend_paths:
        env["QODER_CONFIG_DIR"] = str(backend_paths[0])
    elif backend == "opencode" and backend_paths:
        env.update({name: str(host_xdg[name]) for name in
                    ("XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")})


def selected_worker_env(cfg: dict, backend: str, model: str, *, include_secret: bool = True) -> dict:
    env = scrubbed_env(cfg)
    source = ""
    if backend == "builtin":
        from .models import all_models, pick

        if all_models(cfg):
            source = pick(cfg, model).key_env
    else:
        from .backends import claude_code_config, codex_config, cursor_config, opencode_config, qoder_config

        wcfg = (codex_config(cfg) if backend == "codex" else
                opencode_config(cfg) if backend == "opencode" else
                qoder_config(cfg) if backend == "qoder" else
                claude_code_config(cfg) if backend == "claude_code" else cursor_config(cfg))
        if backend == "qoder":
            dedicated = str(wcfg.get("key_env") or "")
            source = dedicated if dedicated and os.environ.get(dedicated) else "QODER_PERSONAL_ACCESS_TOKEN"
        elif backend == "cursor":
            source = str(wcfg.get("key_env") or "CURSOR_API_KEY")
        else:
            source = str(wcfg.get("key_env") or "")
    if include_secret and source and os.environ.get(source):
        env[source] = os.environ[source]
        register_secret(os.environ[source])
    return env


# ---------------------------------------------------------------- create


def content_hash(goal, checks, allow, model, tier, budget, base, baseline_must_fail=True, backend="builtin",
                 attachments=None, effort="") -> str:
    image_specs = [(item.get("sha256"), item.get("mime"), item.get("bytes")) for item in attachments or []]
    parts = [goal.strip(), list(checks), sorted(allow), model, tier, budget, base, baseline_must_fail,
             backend, image_specs]
    if effort:  # unset keeps the historical hash byte-for-byte (no dedupe change for old tasks)
        parts.append(effort)
    blob = json.dumps(parts, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def parse_mcp_spec(name: str) -> tuple:
    """``server`` / ``server:tool`` -> (server, tool-or-None). Tool names are case-sensitive."""
    text = str(name or "").strip()
    if ":" not in text:
        return text, None
    server, _, tool = text.partition(":")
    return server.strip(), tool.strip() or None


def dispatch_mcp_grants(cfg: dict, names: list, root=None) -> list:
    """Validate --mcp names against the project registry and build dispatch grants.

    ``server`` keeps the pre-C-26 meaning (the whole service, ``tools: ["*"]``).
    ``server:tool`` is an exact per-tool grant; an unknown tool fails here, at create time,
    against the tool catalog (refreshing a stale cache once before refusing)."""
    registry = mcp_servers(cfg)
    if not names:
        return []
    servers, tools = [], {}
    for raw in names:
        server, tool = parse_mcp_spec(raw)
        if not server:
            raise AKError(f"bad --mcp value {raw!r}", "use NAME or NAME:TOOL",
                          "agentkit task create ... --mcp server[:tool]", code="AK-USAGE")
        if server not in registry:
            raise AKError(
                f"MCP server {server!r} is not in the project registry",
                "register it under [mcp_servers.<name>] in .agentkit/config.toml first "
                "(command, args, env variable names only)",
                "add [mcp_servers.NAME] to .agentkit/config.toml, then agentkit task create ... --mcp NAME",
                code="AK-MCP-UNKNOWN",
            )
        if tool is None:
            servers.append(server)
        else:
            tools.setdefault(server, []).append(tool)
    grants, seen = [], set()
    for name in servers:
        if name in seen:
            continue
        seen.add(name)
        grants.append({"server": name, "tools": ["*"], "source": "explicit",
                       "granted_by": "dispatch", "granted_at": time.time()})
    for name in sorted(tools):
        if name in seen:
            continue  # a whole-server grant already covers every tool
        seen.add(name)
        grants.append({"server": name, "tools": _validate_tools(cfg, name, tools[name], root), "source": "explicit",
                       "granted_by": "dispatch", "granted_at": time.time()})
    return grants


def _validate_tools(cfg: dict, server: str, tools: list, root=None) -> list:
    """Keep only tool names the catalog knows; an unknown one is refused, never guessed."""
    from . import toolcat

    try:
        known = set(toolcat.tool_names(root if root is not None else Path.cwd(), cfg, server))
    except AKError:
        # The server cannot hand shake right now: keep the names and let mcp-filter refuse
        # at call time (recorded as an event) instead of blocking dispatch on a flaky server.
        return sorted(set(tools))
    unknown = [tool for tool in tools if tool not in known]
    if unknown:
        raise AKError(f"tool {unknown[0]!r} is not served by MCP server {server!r}",
                      "the catalog's tools/list does not contain that name (case-sensitive)",
                      f"agentkit tools list --server {server}", code="AK-MCP-TOOL-UNKNOWN")
    return sorted(set(tools))


def dispatch_auto_grants(cfg: dict, allow: list | None, root) -> list:
    """``--mcp-auto``: the manager declares a scope; the packer picks tools per task.

    The grant records every allowed server with ``tools: ["*"]`` (whole service = the scope)
    and ``source: "auto"``, so the packer may select any tool inside it, while the filter
    still serves ONLY what the selection picked. ``allow`` narrows the registry."""
    from . import toolcat

    registry = mcp_servers(cfg)
    names = [n for n in (allow or []) if n] or sorted(registry)
    unknown = [n for n in names if n not in registry]
    if unknown:
        raise AKError(f"MCP server {unknown[0]!r} is not in the project registry",
                      "--mcp-allow names servers from [mcp_servers]",
                      "agentkit tools list", code="AK-MCP-UNKNOWN")
    grants = []
    for name in names:
        toolcat.server_entry(root, cfg, name)  # prove it hands shakes now, not at call time
        grants.append({"server": name, "tools": ["*"], "source": "auto",
                       "granted_by": "dispatch", "granted_at": time.time()})
    return grants


def grant_tools(t: dict, server: str) -> list:
    """Tool names granted for one server (['*'] when a grant allows everything)."""
    tools: list = []
    for grant in t.get("mcp_grants") or []:
        if isinstance(grant, dict) and grant.get("server") == server:
            tools.extend(str(x) for x in grant.get("tools") or ["*"])
    return tools


def grant_covers(t: dict, server: str, tool: str | None = None) -> bool:
    """Tool-level coverage: a whole-server grant covers every tool; a per-tool grant is exact."""
    granted = grant_tools(t, server)
    if not granted:
        return False
    if "*" in granted:
        return True
    return tool is not None and tool in granted


def mcp_denial(t: dict, enabled: list) -> str:
    """Policy message when enabled MCP servers are not fully covered by grants, else ''.

    ``enabled`` is a list of server names or ``server:tool`` pairs (C-26 WP1); a server entry
    needs a whole-server grant, a tool entry needs that tool."""
    enabled = sorted({str(x) for x in enabled if str(x)})
    for entry in enabled:
        server, tool = parse_mcp_spec(entry)
        if not grant_covers(t, server, tool):
            what = f"MCP server {server!r}" if tool is None else f"MCP tool {server}:{tool}"
            return (f"{what} is enabled without a task grant; "
                    "every enabled MCP server/tool must be granted (task create --mcp server[:tool])")
    return ""


def task_type(goal: str) -> str:
    g = goal.lower()
    for typ, words in (("bugfix", ("fix", "bug", "broken", "fail", "error", "修")), ("test", ("test", "测试")),
                       ("refactor", ("refactor", "rename", "clean", "重构")),
                       ("feature", ("add", "implement", "support", "create", "new", "实现", "增加"))):
        if any(w in g for w in words):
            return typ
    return "other"


def _script_sandbox_flags(cfg: dict, task: dict, worktree: Path) -> tuple:
    """Sandbox extras so the script shim can read this task's record from inside the worker.

    A granted script that is ungranted, unverified or edited after the grant is refused at
    call time; that needs .agentkit/scripts and .agentkit/tasks/<id>/task.json to be
    visible, writable only for the script track record (C-26 WP2)."""
    from .scripts import granted_scripts

    if not granted_scripts(task):
        return [], []
    root = Path(worktree).parent.parent.parent  # <root>/.agentkit/worktrees/<id> -> <root>
    if not re.match(r"^t[0-9a-f]{6,12}$", str(task.get("id") or "")):
        return [], []  # not a dispatched task record: nothing to expose
    scripts = root / ".agentkit" / "scripts"
    record = root / ".agentkit" / "tasks" / str(task.get("id"))
    return [scripts, record], [scripts]


def _check_backend_config_dir(path: Path, root: Path, backend: str, allowed: bool) -> None:
    path, root = path.resolve(), root.resolve()
    if path == Path(path.anchor) or path in root.parents:
        raise AKError(f"{backend} config_dir must not be the filesystem root or a repository ancestor",
                      "choose a dedicated backend state directory", code="AK-CONFIG")
    try:
        relative = path.relative_to(root)
    except ValueError as e:
        if not allowed:
            raise AKError(f"{backend} config_dir outside the repository requires user-level approval",
                          "use a repository-local directory or enable security.allow_saved_credentials in the user config",
                          code="AK-CONFIG") from e
        return
    if relative == Path(".") or any(part in (".git", ".agentkit") for part in relative.parts):
        raise AKError(f"{backend} config_dir must be an independent repository subdirectory",
                      "do not bind the repository root, .git or .agentkit as writable backend state", code="AK-CONFIG")
    tracked = subprocess.run(["git", "-C", str(root), "ls-files", "--", relative.as_posix()],
                             capture_output=True, text=True).stdout.strip()
    if tracked:
        raise AKError(f"{backend} config_dir overlaps tracked repository files",
                      "choose an untracked directory dedicated to backend state", code="AK-CONFIG")


def _check_credential_policy(cfg: dict, backend: str, wcfg: dict, root: Path, command: str = "create", tid: str = "") -> None:
    allowed = saved_credentials_allowed(cfg)
    if backend == "qoder":
        key_env = str(wcfg.get("key_env") or "")
        has_key = bool(key_env and os.environ.get(key_env)) or bool(
            os.environ.get("QODER_PERSONAL_ACCESS_TOKEN"))
        if key_env and not has_key:
            raise AKError(f"environment variable {key_env} is not set",
                          "Qoder reads its dedicated PAT from it; QODER_PERSONAL_ACCESS_TOKEN is also supported",
                          f"export {key_env}=...  then  agentkit task {command} {tid} --backend qoder",
                          code="AK-MODEL-KEYENV")
        if not key_env and not has_key and not allowed:
            raise AKError("Qoder saved login requires user-level approval",
                          "set QODER_PERSONAL_ACCESS_TOKEN or enable security.allow_saved_credentials in the user config",
                          f"agentkit task {command} {tid} --backend qoder".replace("  ", " "), code="AK-CONFIG")
        raw_dir = wcfg.get("config_dir")
        if raw_dir:
            path = Path(str(raw_dir)).expanduser()
            path = path.resolve() if path.is_absolute() else (root / path).resolve()
            _check_backend_config_dir(path, root, "Qoder", allowed)
        elif allowed or os.environ.get("QODER_CONFIG_DIR"):
            from .backends import qoder_config_dir

            path = qoder_config_dir({"workers": {"qoder": wcfg}}, root)
            try:
                path.relative_to(root.resolve())
            except ValueError:
                if allowed:
                    _check_backend_config_dir(path, root, "Qoder", True)
            else:
                _check_backend_config_dir(path, root, "Qoder", True)
    elif backend == "opencode" and wcfg.get("allow_account_login", False) and not allowed:
        raise AKError("OpenCode saved login requires user-level approval",
                      "enable security.allow_saved_credentials in the user config or use provider API keys",
                      code="AK-CONFIG")
    elif backend == "cursor" and wcfg.get("config_dir"):
        path = Path(str(wcfg["config_dir"])).expanduser()
        path = path.resolve() if path.is_absolute() else (root / path).resolve()
        _check_backend_config_dir(path, root, "Cursor", allowed)
    elif backend == "claude_code":
        key_env = str(wcfg.get("key_env") or "")
        if key_env and not os.environ.get(key_env):
            raise AKError(f"environment variable {key_env} is not set",
                          "Claude Code receives its dedicated key as ANTHROPIC_API_KEY; "
                          "without one it uses the CLI's own saved login",
                          f"export {key_env}=...  then  agentkit task {command} {tid} --backend claude_code"
                          .replace("  ", " "), code="AK-MODEL-KEYENV")


def _credential_descriptor(cfg: dict, backend: str, model: str, root: Path) -> dict | None:
    from . import credentials as C
    from .backends import claude_code_config, codex_config, cursor_config, opencode_config, opencode_state_paths, qoder_config, qoder_config_dir
    from .models import all_models, pick

    provider, auth_kind, ref_kind, ref = backend, "api_key", "env", ""
    if backend == "builtin":
        if not all_models(cfg):
            return None
        spec = pick(cfg, model)
        if not spec.key_env or not os.environ.get(spec.key_env):
            return None
        provider, ref = spec.name, spec.key_env
    else:
        wcfg = (codex_config(cfg) if backend == "codex" else
                opencode_config(cfg) if backend == "opencode" else
                qoder_config(cfg) if backend == "qoder" else
                claude_code_config(cfg) if backend == "claude_code" else cursor_config(cfg))
        if backend == "qoder":
            dedicated = str(wcfg.get("key_env") or "")
            if dedicated and os.environ.get(dedicated):
                auth_kind, ref = "pat", dedicated
            elif os.environ.get("QODER_PERSONAL_ACCESS_TOKEN"):
                auth_kind, ref = "pat", "QODER_PERSONAL_ACCESS_TOKEN"
            elif saved_credentials_allowed(cfg):
                auth_kind, ref_kind, ref = "saved_login", "config_dir", str(qoder_config_dir({"workers": {"qoder": wcfg}}, root))
            else:
                return None
        elif backend == "opencode":
            key_env = str(wcfg.get("key_env") or "")
            if key_env and os.environ.get(key_env):
                ref = key_env
                provider = model.split("/", 1)[0] if "/" in model else backend
            elif wcfg.get("allow_account_login", False) and saved_credentials_allowed(cfg):
                paths = opencode_state_paths(cfg)
                if not paths:
                    return None
                auth_kind, ref_kind, ref = "saved_login", "config_dir", str(paths[0])
                provider = model.split("/", 1)[0] if "/" in model else backend
            else:
                return None
        elif backend == "cursor":
            ref = str(wcfg.get("key_env") or "CURSOR_API_KEY")
            if not os.environ.get(ref):
                return None
        else:
            ref = str(wcfg.get("key_env") or "")
            if not ref or not os.environ.get(ref):
                return None
    policy = {"security": cfg.get("_user_security") or {}, "sandbox": cfg.get("sandbox") or {},
              "backend": backend, "auth_kind": auth_kind, "ref_kind": ref_kind, "ref": ref}
    return {"provider": provider, "backend": backend, "auth_kind": auth_kind, "ref_kind": ref_kind,
            "ref": ref, "credential_id": C.credential_id(provider=provider, backend=backend,
                                                          auth_kind=auth_kind, ref_kind=ref_kind, ref=ref),
            "policy_sha256": C.sha256(policy), "scopes": ["model:call"]}


def _bind_task_credential(task: dict, cfg: dict, backend: str, model: str, root: Path,
                          session_id: str = "") -> dict:
    from . import credentials as C

    descriptor = _credential_descriptor(cfg, backend, model, root)
    binding_id = str(task.get("credential_binding_id") or "")
    if binding_id:
        try:
            binding = C.load_binding(root, binding_id)
            grant = C.load_grant(root, binding["grant_id"])
            if (descriptor and C.is_binding_active(root, binding_id) and
                    binding["backend"] == backend and grant["credential_id"] == descriptor["credential_id"]):
                if session_id and session_id != binding.get("session_id"):
                    C.update_binding(root, binding_id, session_id=session_id)
                return {"credential_grant_id": grant["grant_id"], "credential_binding_id": binding_id}
        except (OSError, ValueError):
            pass
        try:
            C.close_binding(root, binding_id, reason_code="credential_rebound")
        except (OSError, ValueError):
            pass
    if not descriptor:
        return {"credential_grant_id": "", "credential_binding_id": ""}
    grant = C.issue_grant(root, owner="user", **{k: descriptor[k] for k in
                                                  ("provider", "backend", "auth_kind", "ref_kind", "ref",
                                                   "scopes", "policy_sha256")})
    binding = C.create_binding(root, grant_id=grant["grant_id"], task_id=task["id"], run_id=task["id"],
                               backend=backend, session_id=session_id)
    return {"credential_grant_id": grant["grant_id"], "credential_binding_id": binding["binding_id"]}


def _task_credential_error(task: dict, cfg: dict, backend: str, model: str, root: Path) -> str | None:
    from . import credentials as C

    descriptor = _credential_descriptor(cfg, backend, model, root)
    binding_id = str(task.get("credential_binding_id") or "")
    if not binding_id:
        return "credential binding missing" if descriptor else None
    try:
        binding = C.load_binding(root, binding_id)
        grant = C.load_grant(root, binding["grant_id"])
        if not C.is_binding_active(root, binding_id):
            reason = "credential grant or binding is revoked or expired"
        elif binding["backend"] != backend:
            reason = "credential backend changed; resume or handoff the task again"
        elif descriptor and grant["credential_id"] != descriptor["credential_id"]:
            reason = "credential configuration changed; resume or handoff the task again"
        else:
            return None
    except (OSError, ValueError):
        reason = "credential binding is unreadable"
    try:
        C.audit(root, "denied", "deny", "user", grant_id=str(task.get("credential_grant_id") or ""),
                binding_id=binding_id, task_id=task["id"], run_id=task["id"],
                session_id=str(task.get("backend_session") or ""), reason_code="credential_denied")
    except (OSError, ValueError):
        pass
    return reason


def _ensure_task_credential(root: Path, cfg: dict, task: dict, *, allow_bind: bool = False) -> str | None:
    backend = str(task.get("backend") or "builtin")
    if allow_bind and not task.get("credential_binding_id") and _credential_descriptor(cfg, backend, task.get("model", ""), root):
        task.update(_bind_task_credential(task, cfg, backend, task.get("model", ""), root,
                                          str(task.get("backend_session") or "")))
        save(root, task)
    return _task_credential_error(task, cfg, backend, task.get("model", ""), root)


def _strip_worker_credentials(cfg: dict, backend: str, model: str, root: Path) -> None:
    from .backends import claude_code_config, codex_config, cursor_config, opencode_config, qoder_config
    from .models import all_models

    names = {m.key_env for m in all_models(cfg).values() if m.key_env}
    for table in (codex_config(cfg), opencode_config(cfg), qoder_config(cfg), cursor_config(cfg),
                  claude_code_config(cfg)):
        key_env = str(table.get("key_env") or "")
        if key_env:
            names.add(key_env)
    names.update(("QODER_PERSONAL_ACCESS_TOKEN", "CURSOR_API_KEY"))
    descriptor = _credential_descriptor(cfg, backend, model, root)
    if descriptor and descriptor["ref_kind"] == "env":
        names.add(descriptor["ref"])
    for name in names:
        os.environ.pop(name, None)


def _record_task_credential_use(root: Path, task: dict) -> None:
    from . import credentials as C

    binding_id = str(task.get("credential_binding_id") or "")
    if not binding_id:
        return
    try:
        binding = C.load_binding(root, binding_id)
        grant = C.load_grant(root, binding["grant_id"])
        C.audit(root, "used", "allow", grant["owner"], credential_id=grant["credential_id"],
                grant_id=grant["grant_id"], binding_id=binding_id, task_id=task["id"], run_id=task["id"],
                session_id=binding.get("session_id") or str(task.get("backend_session") or ""))
    except (OSError, ValueError):
        pass


def _close_task_credential(root: Path, task: dict, reason_code: str = "run_finished") -> None:
    from . import credentials as C

    binding_id = str(task.get("credential_binding_id") or "")
    if binding_id:
        try:
            C.close_binding(root, binding_id, reason_code=reason_code)
        except (OSError, ValueError):
            pass


def _finalize_task_credential(root: Path, task: dict) -> None:
    from . import credentials as C

    binding_id = str(task.get("credential_binding_id") or "")
    if not binding_id:
        return
    try:
        binding = C.load_binding(root, binding_id)
        session_id = str(task.get("backend_session") or "")
        if session_id and session_id != binding.get("session_id"):
            C.update_binding(root, binding_id, session_id=session_id)
        if task.get("status") in ("done", "failed", "cancelled"):
            C.close_binding(root, binding_id, reason_code="run_finished")
    except (OSError, ValueError):
        pass


def _require_builtin_sandbox(cfg: dict, *, creating: bool = False) -> None:
    from . import sandbox as S

    if S.mode(cfg) not in ("off", "policy") and not S.available():
        raise AKError(
            "worker sandbox unavailable: bubblewrap is not installed or cannot start",
            "builtin dispatch runs the worker inside bubblewrap when [sandbox] mode is auto/required",
            SANDBOX_RECOVERY,
            data={"task_created": False} if creating else None,
            code="AK-SANDBOX-UNAVAILABLE",
        )


def _acceptance_sha(acc: dict) -> str:
    """Canonical hash of a task's acceptance criteria, computed identically
    at create (freeze) and at verify (drift check, H3)."""
    return hashlib.sha256(json.dumps(acc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _mount_reading(ctx: Ctx, a, packed_mounts: bool = False, enforce_seats: bool = False) -> tuple[str, list, list]:
    """Resolve --skill/--doc mounts for task create (H1).

    Bundled skill texts and project docs are prepended to the stored goal as
    a MUST-READ section, so the worker's brief carries them for the task's
    whole life (continuation segments re-send the stored goal). Returns
    (goal_text, skills_meta, docs_meta). Unknown skills and missing or
    non-UTF-8 docs are usage errors, raised before any task is created.
    """
    skills = getattr(a, "skill", None) or []
    docs = getattr(a, "doc", None) or []
    if not skills and not docs:
        return a.goal, [], []
    # With [pack] enabled the goal stays the user's own words; pack.build selects sections at run time.
    parts = ["MUST-READ (mounted by the supervisor; binding for this task):"]
    skills_meta = []
    for name in skills:
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise AKError(f"invalid bundled skill name '{name}'", "a skill name is a single directory name under agentkit/skills/",
                          "agentkit task create --help", code="AK-USAGE")
        p = Path(__file__).parent / "skills" / name / "SKILL.md"
        if not p.is_file():
            raise AKError(f"unknown bundled skill '{name}'", "bundled skills ship in the agentkit package under agentkit/skills/<name>/SKILL.md",
                          "agentkit task create --help", code="AK-USAGE")
        raw = p.read_bytes()
        if enforce_seats and not packed_mounts:
            # Upgrade queue item 2: with [pack] disabled the skill text goes straight into the goal
            # and no arbiter sees it, so the seat rule can only fail closed here.
            from .pack import WORKER_SKILL_MAX, skill_seat

            seat = skill_seat(raw.decode("utf-8", "replace"))
            if seat in ("manager", "invalid") or len(skills) > WORKER_SKILL_MAX:
                raise AKError(f"skill '{name}' cannot be mounted into a worker task (seat: {seat or 'none'})",
                              "[skills] enforce_seats is on and [pack] is disabled: a worker may carry one "
                              "non-manager skill", "mount one worker/any skill, or enable [pack]",
                              code="AK-SKILL-SEAT")
        version = hashlib.sha256(raw).hexdigest()[:12]
        skills_meta.append({"name": name, "version": version})
        parts.append(f"----- skill: {name} (version {version}) -----\n{raw.decode('utf-8')}")
    docs_meta = []
    for rel in docs:
        try:
            text = (ctx.root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise AKError(f"cannot mount doc '{rel}'", "the doc must exist under the project root and be UTF-8 text",
                          "agentkit task create --help", code="AK-USAGE") from None
        docs_meta.append(rel)
        parts.append(f"----- doc: {rel} -----\n{text}")
    if packed_mounts:
        return a.goal, skills_meta, docs_meta
    return "\n".join(parts) + f"\n\nGOAL:\n{a.goal}", skills_meta, docs_meta


def _goal_summary(a) -> str:
    """The optional C-23 English summary, whitespace-normalized at the ends and never rewritten."""
    return str(getattr(a, "goal_summary_en", "") or "").strip()


def _fast_checks(a) -> list:
    """Manager-selected quick feedback checks; advisory only, never acceptance criteria."""
    out = []
    for raw in getattr(a, "fast_check", None) or []:
        cmd = str(raw).strip()
        if cmd and cmd not in out:
            out.append(cmd)
    if len(out) > MAX_FAST_CHECKS:
        raise AKError(f"at most {MAX_FAST_CHECKS} --fast-check commands are allowed",
                      "fast checks are advisory worker feedback, not acceptance criteria",
                      "agentkit task create --help", code="AK-USAGE")
    return out


def _select_memory_pack(ctx: Ctx, a) -> list:
    """Resolve --memory/--memory-category (or auto-select by goal) into entry ids.

    Explicit ids must exist (AK-USAGE otherwise); categories alone pick by
    select_for_task(goal, categories); neither flag auto-selects by goal."""
    from . import memory

    ids = list(getattr(a, "memory", None) or [])
    categories = list(getattr(a, "memory_category", None) or [])
    if ids:
        for mid in ids:
            try:
                memory.get(ctx, mid)
            except AKError:
                raise AKError(f"unknown memory id '{mid}'", "id not found; see agentkit memory list",
                              "agentkit memory list", code="AK-USAGE") from None
        return list(dict.fromkeys(ids))
    touched = list(getattr(a, "allow", None) or [])
    if categories:
        return [m["id"] for m in memory.select_for_task(ctx, a.goal, categories, touched=touched)]
    return [m["id"] for m in memory.select_for_task(ctx, a.goal, touched=touched)]


def _record_memory_dispatches(ctx: Ctx, ids) -> list:
    """Count one dispatch per pack entry; return ids that now qualify for pinning (>= 3)."""
    from . import memory

    picked = []
    for mid in ids:
        try:
            n = memory.note_dispatch(ctx, mid)
            m = memory.get(ctx, mid)
        except AKError:
            continue
        if m.get("evidence") is not None:   # C-22 4.2: v2 entries qualify on evidence, not on being sent
            if len(m.get("evidence") or []) >= 3 and not m.get("contradicts"):
                picked.append(mid)
        elif n >= 3:
            picked.append(mid)
    return picked


_STEPS_RE = re.compile(r"(^\s*(\d+[.)]|[-*•])\s+\S)|\b(steps?|plan)\s*:|步骤", re.I | re.M)
_BOUNDS_RE = re.compile(r"\b(boundar(y|ies)|only (touch|change|edit)|do not (touch|change|edit)|don't (touch|change)|"
                        r"out of scope|allowed paths?)\b|边界|不要改|只改|禁止", re.I)
LINT_GOAL_TOKENS = 1500


def dispatch_lint(cfg: dict, a, goal_text: str) -> list:
    """Smoothness WP5: invariants of a good brief, as named warnings (judgment stays in the skills).

    Each rule is one that proved itself in real dispatches: wide briefs stalled td12e84 and td90ee2
    in survey tours until a narrow, files-first steer; budgets and checks are contract requirements."""
    from .tokens import estimate

    if str((cfg.get("tasks") or {}).get("lint", "warn")) == "off":
        return []
    goal = str(getattr(a, "goal", "") or "")
    out = []
    if not getattr(a, "check", None):
        out.append("LINT-CHECK: no --check; the verifier has nothing to run")
    if not any(getattr(a, k, None) for k in ("budget_tokens", "budget_usd", "budget_minutes")):
        out.append("LINT-BUDGET: no explicit --budget-tokens/--budget-usd/--budget-minutes (the default applies)")
    if not getattr(a, "allow", None) and not _BOUNDS_RE.search(goal):
        out.append("LINT-BOUNDARIES: no --allow paths and no boundaries in the goal")
    if len(goal) >= 200 and not _STEPS_RE.search(goal):
        out.append("LINT-STEPS: a long goal with no steps; list the steps (1. 2. 3.) so the worker edits instead of surveying")
    limit = int((cfg.get("tasks") or {}).get("lint_goal_tokens", LINT_GOAL_TOKENS))
    n = estimate(goal_text)
    if n > limit:
        out.append(f"LINT-WIDE: the brief is {n} tokens (> {limit}); slice it (agentkit plan) or point at evidence "
                   "instead of pasting it")
    return out


_PATH_RE = re.compile(r"(?:[\w.@-]+/)+[\w.@-]*\w|[\w.@-]*\w\.(?:py|js|mjs|ts|tsx|jsx|go|rs|java|c|cc|cpp|h|hpp|rb|sh|"
                      r"md|toml|json|ya?ml|ini|cfg|txt|sql|html|css)\b", re.I)
_DATA_RE = re.compile(r"\b(data ?source|source:|entry ?point|entry:|reads? from|takes? .* as input|input file|"
                      r"endpoint|contract|symbol|function|class|api)\b|数据源|入口", re.I)
_AMBIG_RE = re.compile(r"\b(ambigu(ity|ous)|if unclear|when in doubt|simplest (option|choice|approach)|"
                       r"otherwise (choose|pick)|ask (me|first)|clarify)\b|歧义|有疑问", re.I)
_REPRO_RE = re.compile(r"\b(repro(duce|duction)?|minimal repro|failing test|stack ?trace|steps to reproduce)\b|"
                       r"(tests?/[\w./-]+|test_[\w]+\.py)", re.I)


def contract_lint(cfg: dict, goal_text: str) -> list:
    """Brief contract lint: the elements a worker needs to start instead of surveying.

    t719dfb stalled for hours because the brief named no data source or entry point. A brief needs
    target files, a data source/entry point and an ambiguity policy; a bugfix brief instead needs a
    reproduction entry (test path or repro phrase) and is not asked for a data source. Warnings only."""
    if str((cfg.get("tasks") or {}).get("contract_lint", "warn")) == "off":
        return []
    goal = str(goal_text or "")
    bugfix = task_type(goal) == "bugfix"
    out = []
    if not _PATH_RE.search(goal):
        out.append("LINT-CONTRACT: no target files; name the path(s) the worker should touch")
    if bugfix:
        if not _REPRO_RE.search(goal):
            out.append("LINT-CONTRACT: no reproduction entry; name the failing test path or how to reproduce")
    elif not _DATA_RE.search(goal):
        out.append("LINT-CONTRACT: no data source or entry point; name the symbol, file:line or contract phrase")
    if not _AMBIG_RE.search(goal):
        out.append("LINT-CONTRACT: no ambiguity policy; say what to do when the brief is unclear")
    return out


def brief_lint(cfg: dict, a, goal_text: str) -> list:
    """Every brief warning at the dispatch seam: the smoothness rules plus the contract rules."""
    return dispatch_lint(cfg, a, goal_text) + contract_lint(cfg, goal_text)


def create(ctx: Ctx, a, **extra) -> dict:
    """Create one task. ``extra`` lets the dispatch seam hand context (slice 3) to the record
    without a second task engine: ``dispatch_context`` text and/or its labelled estimate. Keys
    are whitelisted here so a typo cannot silently land in task.json."""
    from . import images as I, models as M

    allowed = {"dispatch_context", "dispatch_estimate", "dispatch_explore", "dispatch_first_edit",
               "dispatch_role"}
    unknown = sorted(set(extra) - allowed)
    if unknown:
        raise AKError(f"unknown create field(s): {', '.join(unknown)}", f"allowed: {', '.join(sorted(allowed))}",
                      "agentkit task create --help", code="AK-USAGE")
    extra = {k: v for k, v in extra.items() if v not in (None, "")}

    cfg = ctx.config
    backend = getattr(a, "backend", "builtin") or "builtin"
    if backend not in ("builtin", "codex", "opencode", "qoder", "cursor", "claude_code"):
        raise AKError("unknown worker backend", "use builtin, codex, opencode, qoder, cursor or claude_code",
                      "agentkit task create --help", code="AK-USAGE")
    if backend == "builtin" and (not model_configured(cfg) or not M.all_models(cfg)):
        raise AKError(
            "direct mode: no worker model configured",
            "task dispatch needs a worker model; every tool works without one",
            "do it yourself: agentkit repo_map -> search/read -> edit -> run -> verify --check '<test cmd>'"
            " (or: agentkit model add NAME --base-url URL --key-env VAR)",
            data={"mode": "direct", "task_created": False},
        )
    if not a.goal or not a.goal.strip():
        raise AKError("task needs a goal", "", 'agentkit task create "fix the failing test in calc.py" --check "pytest -q"')
    from . import pack as _pack

    packed_mounts = _pack.enabled(cfg)
    goal_text, skills_meta, docs_meta = _mount_reading(ctx, a, packed_mounts,
                                                       _pack.seat_settings(cfg)["enforce"])
    # C-23 rule 3/5(a): keep the user's wording verbatim and attach an English summary beside it.
    goal_original = goal_text
    goal_summary_en = _goal_summary(a)
    root = ctx.root
    mcp_grants = dispatch_mcp_grants(cfg, list(getattr(a, "mcp", None) or []), root)
    if getattr(a, "mcp_auto", False):
        # C-26 WP1: the manager hands over the scope; the packer picks tools per task.
        auto = dispatch_auto_grants(cfg, list(getattr(a, "mcp_allow", None) or []), root)
        covered = {g["server"] for g in mcp_grants}
        mcp_grants += [g for g in auto if g["server"] not in covered]
    for name in getattr(a, "script", None) or []:
        from .scripts import check_name

        check_name(name)
    from .scripts import dispatch_script_grants

    script_grants = dispatch_script_grants(cfg, root, list(getattr(a, "script", None) or []))
    if not ctx.is_git or not shutil.which("git"):
        raise AKError("not a git repository", "dispatch mode isolates each worker in a git worktree (M-14)",
                      "git init && git add -A && git commit -m init   (direct-mode tools work without git)")
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"], capture_output=True, text=True)
    if head.returncode != 0:
        raise AKError("repository has no commits", "the worker's worktree starts from HEAD", "git add -A && git commit -m init")
    if os.name != "posix":
        raise AKError("dispatch mode requires Linux", "Windows supports direct mode only until process and filesystem sandboxing are verified",
                      "use agentkit read/search/edit/run/verify directly", code="AK-TASK-STATE")
    base = head.stdout.strip()
    try:
        from . import sandbox as S

        S.network_domains(cfg)
    except ValueError as e:
        raise AKError(str(e), "fix [sandbox] network allowlist", "agentkit doctor", code="AK-CONFIG")
    spec = None
    if backend in ("codex", "opencode", "qoder", "cursor", "claude_code"):
        from . import backends as B
        from . import sandbox as S

        label = "Claude Code" if backend == "claude_code" else backend.capitalize()
        wcfg = getattr(B, f"{backend}_config")(cfg)
        if not getattr(B, f"{backend}_available")(cfg):
            raise AKError(f"{backend} executable not found", f"set workers.{backend}.command or install {label} CLI",
                          "agentkit doctor", code="AK-MODEL-NONE")
        if not wcfg.get("allow_unsandboxed", False) and S.mode(cfg) != "policy" and (S.mode(cfg) == "off" or not S.available()):
            raise AKError(f"{backend} backend requires a working sandbox", "install bubblewrap or set [sandbox] mode=policy/required",
                          "agentkit doctor", code="AK-TASK-STATE")
        model_name = str(a.model or wcfg.get("model") or "")
        if backend == "cursor":
            key_env = str(wcfg.get("key_env") or "CURSOR_API_KEY")
            if not os.environ.get(key_env):
                raise AKError(f"environment variable {key_env} is not set",
                              "Cursor runs with an isolated config directory and requires an API key",
                              f"export {key_env}=... then agentkit task create --backend cursor", code="AK-MODEL-KEYENV")
            if wcfg.get("transport", "cli") == "sdk" and not model_name:
                raise AKError("Cursor SDK requires an explicit model", "set workers.cursor.model or pass --model",
                              "agentkit task create --help", code="AK-USAGE")
        _check_credential_policy(cfg, backend, wcfg, root)
        if backend == "opencode" and model_name and (len(model_name.split("/", 1)) != 2 or
                                                     not all(model_name.split("/", 1))):
            raise AKError("OpenCode model must use provider/model format", "for example openai/gpt-5.1",
                          "agentkit task create --help", code="AK-USAGE")
        tier = ""
        try:
            getattr(B, f"{backend}_prices")(cfg)
            if backend == "opencode":
                B.opencode_usd_budget_known(cfg)
            elif backend == "qoder":
                B.qoder_usd_budget_known(cfg)
            elif backend == "claude_code":
                B.claude_code_usd_budget_known(cfg)
        except ValueError as e:
            raise AKError(str(e), f"fix [workers.{backend}]", "agentkit doctor", code="AK-CONFIG")
    else:
        spec = M.pick(cfg, a.model, a.tier)
        model_name, tier = spec.name, spec.tier
        if spec.key_env and not os.environ.get(spec.key_env):
            raise AKError(f"environment variable {spec.key_env} is not set", f"model '{spec.name}' reads its key from it",
                          f"export {spec.key_env}=...  then  agentkit model test {spec.name}")
    # One pipeline (owner 2026-12-15): a single task is a group of one. Unless the caller already
    # prepared context through the seam (a group/plan dispatch hands its own), this dispatch goes
    # through the SAME ``dispatch.prepare_single`` a group child's preparation uses: the explore
    # trigger (a pre-read when paths are empty or over the limit), the fresh/stale evidence rule,
    # and the one prepare_dispatch -> resume zone. The worker never re-reads from zero.
    prepared = None
    if not extra.get("dispatch_context") and _pack.enabled(cfg):
        # ([pack] enabled=false keeps the 0.2.9 assembly byte-for-byte: there is no resume zone
        # for a seam section to ride, so a seam-prepared context would be lost, not delivered.)
        from . import dispatch as _dispatch_seam

        try:
            prepared = _dispatch_seam.prepare_single(
                root, cfg, goal=goal_text, declared_paths=a.allow or [], role="write",
                pinned_channel=str(model_name or ""))
        except Exception:  # noqa: BLE001 -- preparation must never block a dispatch
            prepared = None
    if prepared:
        applied = {}
        if prepared["pack"]["text"]:
            applied = {"dispatch_context": prepared["pack"]["text"],
                       "dispatch_estimate": _dispatch_seam.estimate_record(prepared["pack"])}
        applied = {**applied, "dispatch_explore": prepared["explore"], "dispatch_first_edit": True,
                   "dispatch_role": prepared["role"]}
        extra = {**extra, **applied}
    attachment_specs = I.inspect_attachments(root, list(getattr(a, "attach", None) or []))
    if attachment_specs and (backend != "builtin" or not spec.vision):
        raise AKError("model or backend does not support image attachments",
                      "use a builtin model with vision=true; external CLI image input is not supported yet",
                      "agentkit model add NAME --vision ...", code="AK-MODEL-CAPABILITY")
    for c in a.check or []:
        v = V.permissions.check(c, cfg)
        if not v.allowed:
            raise AKError(f"check refused by permission rule '{v.rule}'", v.why or "", "use a check command that is allowed")
    fast_checks = _fast_checks(a)
    for c in fast_checks:
        v = V.permissions.check(c, cfg)
        if not v.allowed:
            raise AKError(f"fast check refused by permission rule '{v.rule}'", v.why or "",
                          "use a quick check command that is allowed")
    intent_ref = None
    if getattr(a, "intent", None):
        # Upgrade queue item 3: reference an owner-confirmed intent by id + sha256; never rewrite it.
        from . import intake as IN

        IN.require_enabled(cfg)
        intent_ref = IN.ref(IN.verified(ctx.root, str(a.intent)))
    max_rounds = getattr(a, "max_rounds", None)
    if max_rounds is not None and (isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1):
        raise AKError("max_rounds must be an integer >= 1", "omit --max-rounds for no cap",
                      "agentkit task create --help", code="AK-USAGE")
    effort = getattr(a, "effort", None)
    if effort is not None and effort not in EFFORTS:
        raise AKError(f"effort must be one of {', '.join(EFFORTS)}", "omit --effort to keep the backend default",
                      "agentkit task create --help", code="AK-USAGE")
    budget = {"tokens": a.budget_tokens or (cfg.get("worker") or {}).get("budget_tokens") or 0,
              "usd": a.budget_usd or (cfg.get("worker") or {}).get("budget_usd") or 0,
              "minutes": a.budget_minutes or (cfg.get("worker") or {}).get("budget_minutes") or 30}
    if backend == "cursor" and wcfg.get("transport", "cli") == "cli" and budget["tokens"]:
        raise AKError("Cursor stream-json does not report token usage",
                      "use --budget-minutes; token budgets require a backend with usage events",
                      "agentkit task create --help", code="AK-USAGE")
    if backend in ("codex", "opencode", "qoder", "cursor", "claude_code") and budget["usd"]:
        from . import backends as B

        known = (any(B.codex_prices(cfg)) if backend == "codex" else
                 B.opencode_usd_budget_known(cfg) if backend == "opencode" else
                 B.qoder_usd_budget_known(cfg) if backend == "qoder" else
                 B.claude_code_usd_budget_known(cfg) if backend == "claude_code" else
                 B.cursor_usd_budget_known(cfg))
        if not known:
            raise AKError(f"{backend.capitalize()} cost is unknown",
                          f"configure workers.{backend}.price_in/price_out or remove --budget-usd",
                          "agentkit task create --help", code="AK-USAGE")
    baseline_must_fail = not bool(getattr(a, "allow_baseline_pass", False))
    reviewer = getattr(a, "reviewer", None) or None
    same_reviewer = bool(reviewer) and reviewer in {backend, model_name}
    if same_reviewer and (cfg.get("tasks") or {}).get("require_distinct_reviewer"):
        raise AKError(f"reviewer '{reviewer}' is the same as the worker",
                      "[tasks] require_distinct_reviewer is on: the reviewer must differ from the worker (self-review is a known false-pass risk)",
                      "agentkit task create --help", code="AK-CONFIG")
    hash_goal = goal_text + ("\n" + goal_summary_en if goal_summary_en else "")
    if packed_mounts and (skills_meta or docs_meta):  # mounts are not in the goal text: keep them in the dedup hash
        hash_goal += "\n" + json.dumps([skills_meta, docs_meta], sort_keys=True)
    if intent_ref:
        hash_goal += "\nintent:" + intent_ref["sha256"]
    # Queue item 5b: TDD red/green evidence, frozen into the acceptance criteria only when on.
    tdd = bool(getattr(a, "tdd", False)) or (cfg.get("tasks") or {}).get("tdd_evidence") is True
    if tdd:
        hash_goal += "\ntdd"
    h = content_hash(hash_goal, a.check or [], a.allow or [], model_name, tier, budget, base, baseline_must_fail,
                     backend, attachment_specs, effort or "")
    acceptance = {"checks": a.check or [], "allow": a.allow or [], "baseline_must_fail": baseline_must_fail}
    if tdd:
        acceptance["tdd"] = True
    from . import acceptance as ACC

    bad_check = ACC.check_references_main_repo(list(a.check or []), str(root))
    if bad_check:
        raise AKError(f"acceptance check references the main repo root path: {bad_check}",
                      "checks must run against the task worktree; use relative paths instead of the main repo absolute path",
                      "edit the brief: drop the absolute repo path from --check", code="AK-CHECK-MAIN-REPO")
    acceptance_sha256 = _acceptance_sha(acceptance)
    role_text = str(getattr(a, "role_line", "") or "").strip()
    frozen_role = None
    if role_text:
        from . import role_line as RL
        frozen_role = RL.freeze(role_text, acceptance)
    warnings = []
    dirty = [ln for ln in _git(root, "status", "--porcelain").splitlines() if ln[3:].split("/")[0] != ".agentkit"]
    if dirty:
        warnings.append(f"{len(dirty)} uncommitted change(s) are NOT visible to the worker (worktree starts at HEAD)")
    if attachment_specs:
        warnings.append("image attachments will be sent to the selected model and may contain sensitive information")
    if same_reviewer:
        warnings.append(f"reviewer '{reviewer}' is the same as the worker; self-review is a known false-pass risk (declare a distinct --reviewer)")
    lint = brief_lint(cfg, a, goal_text)
    # LINT-CONTRACT is advisory only: it never triggers a refuse and rides in `warnings`.
    warnings.extend(w for w in lint if w.startswith("LINT-CONTRACT"))
    lint = [w for w in lint if not w.startswith("LINT-CONTRACT")]
    if lint and str((cfg.get("tasks") or {}).get("lint", "warn")) == "refuse":
        raise AKError("dispatch lint refused the brief", "; ".join(lint),
                      "add the missing parts, or set [tasks] lint = \"warn\"", data={"lint": lint, "task_created": False},
                      code="AK-LINT")
    memory_pack = _select_memory_pack(ctx, a)
    if backend == "builtin":
        _require_builtin_sandbox(cfg, creating=True)
    _ensure_state_ignored(root)
    with locked(root):
        recover(root)
        if not getattr(a, "fresh", False):
            for t in all_tasks(root):
                if t.get("hash") == h and (t.get("status") in ACTIVE | {"queued", "starting"}
                                           or (t.get("status") == "done" and t.get("verdict") == "pass")):
                    d = {"id": t["id"], "status": t["status"], "deduped": True, "reused": True,
                         "original_status": t["status"]}
                    if t.get("verdict"):
                        d["verdict"] = t["verdict"]
                    if queue_pos(root, t["id"]):
                        d["queue_pos"] = queue_pos(root, t["id"])
                    return d
        free = shutil.disk_usage(str(root)).free // (1024 * 1024)
        min_free = int((cfg.get("tasks") or {}).get("min_free_mb", 200))
        if free < min_free:
            raise AKError(f"disk almost full ({free} MB free)", "refusing to create a new worktree",
                          "agentkit task clean --all   (removes worktrees of finished tasks)")
        tid = "t" + secrets.token_hex(3)
        while (tasks_dir(root) / tid).exists():
            tid = "t" + secrets.token_hex(3)
        attachments = I.stage(root, attachment_specs, tpath(root, tid) / "attachments") if attachment_specs else []
        wt = root / ".agentkit" / "worktrees" / tid
        branch = f"agentkit/{tid}"
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(root, "worktree", "add", "-q", "-b", branch, str(wt), base)
        V.link_declared(root, wt)  # [worktree] link: dependencies stay in the main checkout
        # tool config for the worker: [run]/[output] only, never models
        sub = {k: cfg[k] for k in ("run", "output") if k in cfg}
        if sub:
            from .config import set_table

            for k, v in sub.items():
                set_table(wt, k, v)
        t = {
            "id": tid, "goal": goal_text, "goal_original": goal_original, "goal_summary_en": goal_summary_en,
            "checks": a.check or [], "allow": a.allow or [], "model": model_name,
            "tier": tier, "backend": backend, "budget": budget, "hash": h, "base": base, "branch": branch,
            "acceptance": acceptance, "acceptance_sha256": acceptance_sha256, "attachments": attachments,
            "worktree": str(wt.relative_to(root)), "status": "queued", "created": time.time(),
            "type": task_type(a.goal), "rounds": 0, "tokens": 0, "usd": 0.0,
        }
        if max_rounds is not None:
            t["max_rounds"] = max_rounds
        if fast_checks:
            # Advisory quick feedback only: not hashed into acceptance, never run by the verifier.
            t["fast_checks"] = fast_checks
        if effort:
            t["effort"] = effort
        if frozen_role:
            # Manager-written identity only; workers never self-report a role_line.
            t.update(frozen_role)
        if intent_ref:
            t["intent"] = intent_ref
        if skills_meta:
            t["skills"] = skills_meta
        if docs_meta:
            t["docs"] = docs_meta
        if packed_mounts and (skills_meta or docs_meta):
            t["mounts"] = [{"skill": s["name"], "version": s["version"]} for s in skills_meta] + \
                          [{"doc": rel} for rel in docs_meta]
        if memory_pack:
            t["memory_pack"] = memory_pack
        if mcp_grants:
            t["mcp_grants"] = mcp_grants
        if script_grants:
            t["script_grants"] = script_grants
        # C-26 WP0: only the gateway token NAME; the key never enters AgentKit.
        if str(getattr(a, "usage_token", "") or "").strip():
            t["usage_token"] = str(a.usage_token).strip()
        # C-26 WP6 slice 3: the dispatch seam's prepared context rides the record (the pack reads
        # it into the budgeted resume zone); the estimate is stored labelled, never as a measurement.
        if extra.get("dispatch_context"):
            t["dispatch_context"] = str(extra["dispatch_context"])[:20000]
        if isinstance(extra.get("dispatch_estimate"), dict):
            t["dispatch_estimate"] = dict(extra["dispatch_estimate"])
        if isinstance(extra.get("dispatch_explore"), dict):
            t["dispatch_explore"] = dict(extra["dispatch_explore"])
        if extra.get("dispatch_first_edit"):
            # Files-first default: the pack states the first-edit expectation structurally (a
            # must-zone line), never as per-brief prose. Only a seam-prepared dispatch gets it.
            t["dispatch_first_edit"] = True
        if extra.get("dispatch_role"):
            # The worker's dispatch role (write|readonly|explore|review): the zero-edit brake only
            # presses a write worker; a readonly helper is not expected to edit.
            t["dispatch_role"] = str(extra["dispatch_role"])
        if reviewer:
            t["reviewer"] = reviewer
        # Upgrade queue item 1: five-tier route, record-only and off by default ([routing] enabled).
        from . import tiers as TR

        if TR.routing_enabled(cfg):
            t["route"] = TR.record(goal_text)
        from . import sandbox as S

        smode = S.mode(cfg)
        provider = "bubblewrap" if smode not in ("off", "policy") else "policy" if smode == "policy" else "none"
        caps = S.capabilities() if provider == "bubblewrap" else S.policy_capabilities() if provider == "policy" else S.no_sandbox_capabilities()
        t["sandbox_status"] = SandboxStatus(sandbox_id=f"sandbox-{tid}", task_id=tid, provider=provider,
                                            state="pending", capabilities=caps).to_dict()
        t.update(_bind_task_credential(t, cfg, backend, model_name, root))
        if memory_pack:
            pin_suggested = _record_memory_dispatches(ctx, memory_pack)
            if pin_suggested:
                t["memory_pin_suggested"] = pin_suggested
        save(root, t)
        EventLog(root, tid, "task").emit("created", step=0, model=model_name or backend, backend=backend,
                                         cli_run=ctx.run_id or None)
        if t.get("route"):
            EventLog(root, tid, "task").emit("route", step=0, component="router", **t["route"])
    schedule(root)
    t = load(root, tid)
    # C-06: lean output. model / branch are known to the host (branch = agentkit/<id>); next goes in the envelope
    out = {"id": tid, "status": t["status"], "deduped": False, "budget": t.get("budget")}
    qp = queue_pos(root, tid)
    if qp:
        out["queue_pos"] = qp
    if backend != "builtin":
        out["backend"] = backend
    if t.get("effort"):
        out["effort"] = t["effort"]
    if t.get("route"):
        out["route"] = t["route"]["tier"]
    if t.get("intent"):
        out["intent"] = f"{t['intent']['id']}@v{t['intent']['version']}"
    if mcp_grants:
        out["mcp_grants"] = [grant["server"] for grant in mcp_grants]
    if script_grants:
        out["script_grants"] = [grant["script"] for grant in script_grants]
    if not mcp_grants and not script_grants and a.model is None and len(M.all_models(cfg)) > 1:
        out["model"] = spec.name
    if warnings:
        out["warnings"] = warnings
    out["language"] = {"summary": bool(goal_summary_en), "summary_missing": not bool(goal_summary_en)}
    if not a.check:
        out.setdefault("warnings", []).append("no --check given: the verdict can only be 'invalid'; pass --check '<test cmd>'")
    if not goal_summary_en:
        out.setdefault("warnings", []).append(
            "no --goal-summary-en: the worker gets the goal text only (C-23 rule 3 prefers a summary)")
    if lint and str((cfg.get("tasks") or {}).get("lint", "warn")) != "off":
        out["lint"] = lint
    return out


# ---------------------------------------------------------------- runner (detached process)


def run_task(root: Path, tid: str) -> None:
    """Entry point of the detached worker process."""
    if os.name != "posix":
        update_state(root, tid, SM.FAILED, status="failed", reason="dispatch requires Linux",
                     error_code="AK-TASK-STATE", component="task")
        return
    from . import memory
    from .models import pick
    from .run import kill_active
    from .worker import StopWorker, Worker

    cfg = load_config(root)
    try:
        require_config(cfg)
    except AKError as e:
        update_state(root, tid, SM.INFRA_FAILED, status="failed", reason=e.what, ended=time.time(),
                     error_code=e.code, component="task")
        EventLog(root, tid, "task").emit("startup_failed", step=0, component="task", error_code=e.code,
                                        why=e.what[:300])
        _close_task_credential(root, load(root, tid), "startup_failed")
        return
    wcfg = dict(cfg.get("worker") or {})
    wcfg["compress"] = dict(cfg.get("compress") or {})  # C-08
    wcfg["codeintel"] = dict(cfg.get("codeintel") or {})
    # C-26 WP1 item 5: the builtin worker's deferred surface reads the same [pack] settings and
    # [mcp_servers] registry the packer and mcp-filter use, so one config decides all three.
    wcfg["pack"] = dict(cfg.get("pack") or {})
    wcfg["mcp_servers"] = dict(mcp_servers(cfg))
    running = {"status": "running", "started": time.time()}
    if not os.environ.get("AGENTKIT_SANDBOX"):
        running["pid"] = os.getpid()
    t = update_state(root, tid, SM.RUNNING, **running)
    # A fresh dispatch gets NO snapshot: clear any stale file from a previous attempt (this path
    # only runs a queued task, so a first dispatch has nothing to purge).
    from . import snapshot as _snapshot

    _snapshot.purge(tpath(root, tid))
    events = EventLog(root, tid, "task")
    events.emit("started", step=0, pid=t.get("pid"))
    d = tpath(root, tid)
    relay_proc = None
    proxy_socket = os.environ.get("AGENTKIT_NET_PROXY_SOCKET")
    if proxy_socket:
        from .netproxy import start_relay

        try:
            relay_proc, proxy_url = start_relay(Path(proxy_socket), d / "network-relay.port",
                                                d / "network-relay.log")
        except Exception as e:
            update_state(root, tid, SM.INFRA_FAILED, status="failed",
                         reason=f"sandbox network relay failed: {e}", error_code="AK-TASK-STATE", component="task")
            events.emit("crash", step=0, component="task", error_code="AK-TASK-STATE")
            return
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            os.environ[key] = proxy_url
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = ""

        def stop_relay():
            if relay_proc is not None and relay_proc.poll() is None:
                relay_proc.terminate()
                try:
                    relay_proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    relay_proc.kill()

        atexit.register(stop_relay)
    backend = t.get("backend", "builtin")
    credential_error = _ensure_task_credential(root, cfg, t, allow_bind=True)
    if credential_error:
        update_state(root, tid, SM.FAILED, status="failed", reason=credential_error, error_code="AK-CONFIG",
                     component="credentials", ended=time.time())
        events.emit("credential_denied", step=t.get("rounds", 0), component="credentials",
                    error_code="AK-CONFIG", why=credential_error)
        _close_task_credential(root, t, "credential_denied")
        return
    credential_env = os.environ.pop("AGENTKIT_CREDENTIAL_ENV", "")
    credential_fd = os.environ.pop("AGENTKIT_CREDENTIAL_FD", "")
    original_env = dict(os.environ)
    credential_value = ""
    descriptor = _credential_descriptor(cfg, backend, t.get("model", ""), root)
    if credential_fd:
        try:
            fd = int(credential_fd)
            credential_value = os.read(fd, 65536).decode("utf-8")
            os.close(fd)
        except (OSError, ValueError, UnicodeError) as e:
            update_state(root, tid, SM.FAILED, status="failed",
                         reason=f"credential handoff failed: {e}", error_code="AK-CONFIG",
                         component="credentials", ended=time.time())
            return
        try:
            from . import credentials as C

            grant = C.load_grant(root, str(t.get("credential_grant_id") or ""))
            matches = grant["ref_kind"] == "env" and grant["ref"] == credential_env
        except (OSError, ValueError):
            matches = False
        if not matches or not credential_value:
            update_state(root, tid, SM.FAILED, status="failed",
                         reason="credential handoff does not match task policy",
                         error_code="AK-CONFIG", component="credentials", ended=time.time())
            return
    elif descriptor and descriptor["ref_kind"] == "env":
        credential_env = descriptor["ref"]
        credential_value = original_env.get(credential_env, "")
    if credential_value:
        register_secret(credential_value)
    spec = None
    if backend in ("codex", "opencode", "qoder", "cursor", "claude_code"):
        from .backends import claude_code_config, codex_config, cursor_config, opencode_config, qoder_config

        clean = scrubbed_env(cfg)
        wcfg = (codex_config(cfg) if backend == "codex" else
                opencode_config(cfg) if backend == "opencode" else
                qoder_config(cfg) if backend == "qoder" else
                claude_code_config(cfg) if backend == "claude_code" else cursor_config(cfg))
    else:
        spec = pick(cfg, t["model"])
        clean = scrubbed_env(cfg)
        if spec.key_env and credential_value and credential_env == spec.key_env:
            spec.key = lambda: credential_value  # type: ignore[method-assign]
    # S7: granted MCP servers' env NAMES are kept in the worker environment; the generated
    # config references them, so values never need to appear in a config file or an argv.
    clean = _worker_mcp_env(cfg, t, clean)
    for k in list(os.environ):
        if k not in clean:
            os.environ.pop(k, None)
    os.environ.update(guard_env(root))
    os.environ[WORKER_TASK_ENV] = str(t["id"])
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # edit+rerun within 1 s must not hit a stale .pyc
    wt = root / t["worktree"]
    os.chdir(wt)
    budget = t.get("budget") or {}
    t0 = time.monotonic()
    state = {"stop": None, "stop_at": None, "finalizing": False}
    main_tid = threading.get_ident()
    lock = threading.Lock()

    def request_stop(reason: str):
        with lock:
            if state["stop"] or state["finalizing"]:
                return
            state["stop"], state["stop_at"] = reason, time.time()
        kill_active()
        try:
            signal.pthread_kill(main_tid, signal.SIGUSR1)
        except (ProcessLookupError, OSError):
            pass

    def on_signal(signum, frame):
        if state["finalizing"]:
            return
        if signum == signal.SIGTERM and not state["stop"]:
            state["stop"], state["stop_at"] = "cancelled", time.time()
            kill_active()
        raise StopWorker(state["stop"] or "cancelled")

    signal.signal(signal.SIGUSR1, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    minutes = float(budget.get("minutes") or 0)
    # External backends carry no brakes of their own: the supervisor observes the worktree diff
    # (core_edit_observed / core_edit_brake / core_edit_stop). None for the builtin loop.
    brake_obs = None

    def watchdog():
        while not state["finalizing"]:
            if brake_obs is not None:
                try:
                    brake_obs.poll()  # also works while the external stream is silent
                except Exception:
                    pass
            if minutes and time.monotonic() - t0 > minutes * 60:
                request_stop("budget")
            if (d / "cancel").exists():
                request_stop("cancelled")
            if state["stop"] and state["stop_at"] and time.time() - state["stop_at"] > 4 and not state["finalizing"]:
                # main thread did not react: record the stop ourselves, report is built lazily
                try:
                    code = "AK-TASK-CANCELLED" if state["stop"] == "cancelled" else "AK-BUDGET"
                    events.emit("forced_stop", component="task", error_code=code)
                    update_state(root, tid,
                                 SM.CANCELLED if state["stop"] == "cancelled" else SM.STOPPED,
                                 status="cancelled" if state["stop"] == "cancelled" else "stopped",
                                 stopped=state["stop"], reason=f"stopped: {state['stop']}",
                                 stopped_at=time.time(), ended=time.time(), error_code=code, component="task")
                finally:
                    os._exit(3)
            time.sleep(0.2)

    threading.Thread(target=watchdog, daemon=True).start()

    def progress(stats):
        try:
            extra = {k: stats[k] for k in ("credits", "credits_known") if k in stats}
            if "round_details" in stats:
                extra["round_details"] = stats["round_details"]
            if "image_tokens_estimated" in stats:
                extra["image_tokens_estimated"] = stats["image_tokens_estimated"]
            update(root, tid, rounds=stats["rounds"], tokens=stats["tokens_in"] + stats["tokens_out"],
                   usd=stats["usd"], **extra)
        except Exception:
            pass

    if backend in ("codex", "opencode", "qoder", "cursor", "claude_code"):
        from .backends import ClaudeCodeBackend, CodexBackend, CursorBackend, OpenCodeBackend, QoderBackend

        cls = (CodexBackend if backend == "codex" else OpenCodeBackend if backend == "opencode"
               else QoderBackend if backend == "qoder" else
               ClaudeCodeBackend if backend == "claude_code" else CursorBackend)
        backend_options = {"root": root}
        if credential_value:
            backend_options.update(credential_env=credential_env, credential_value=credential_value)
        worker = cls(cfg, t, wt, d, **backend_options, on_progress=progress, check_stop=lambda: state["stop"],
                     events=events)
    else:
        worker = Worker(spec, wt, root, t, on_progress=progress, transcript=d / "transcript.jsonl", cfg=wcfg,
                        check_stop=lambda: state["stop"], events=events)
    capabilities = worker.capabilities()
    update(root, tid, backend_capabilities=capabilities)
    events.emit("backend_capabilities", step=worker.rounds, component=backend, capabilities=capabilities)
    if backend != "builtin":
        # Supervisor-side brake signals (external backends only). The hard stop goes through the
        # existing request_stop path (kill_active + SIGUSR1), which is what a budget stop uses.
        brake_obs = external_brake_observer(root, tid, wt, cfg, backend=backend, events=events,
                                            rounds=lambda: worker.rounds,
                                            stop=lambda reason: request_stop(reason or "no_core_edit"),
                                            goal=str(t.get("goal") or ""),
                                            max_rounds=t.get("max_rounds"),
                                            brake_steer_delivered=bool(t.get("brake_steer_delivered")),
                                            queue_steer=lambda text: steer(root, tid, text))
        if brake_obs is not None:
            events.emit("brake_observer_started", step=worker.rounds, component="supervisor",
                        core_edit_steer=brake_obs.steer_at, core_edit_stop=brake_obs.stop_at,
                        midrun_steer_supported=False)
    # C-22 P1: the single funnel for worker context (memory, mounts, resume) - every backend takes it from here
    from . import pack as _pack

    try:
        packed = _pack.build(root, cfg, t, backend, wt, d)
    except Exception as e:  # the funnel never blocks a task: fall back to the 0.2.9 assembly
        packed = _pack.build(root, cfg, t, backend, wt, d, force=False)
        packed.manifest["fallback"] = f"error: {str(e)[:160]}"
    try:
        _pack.write_manifest(d, packed.manifest)
    except OSError:
        pass
    brief_txt, resume_txt = packed.brief, packed.resume
    if backend == "builtin" and packed.reminder:   # C-22 5.3 (external backends cannot take mid-task messages)
        worker.reminder = packed.reminder
        worker.reminder_rounds = _pack.settings(cfg).get("reminder_rounds")
    if backend == "builtin":
        # One-pipeline mid-run steer (owner 2026-12-15): the same delta-only delivery channel as
        # the zero-edit brake. Only a built-in worker can take a message mid-task.
        worker.steer_poll = lambda: _take_midrun_steering(root, tid)
    if t.get("resumes"):
        events.emit("resumed", step=worker.rounds, resume=t["resumes"])
    code = None
    outcome = None
    credential_error = _ensure_task_credential(root, cfg, t)
    if credential_error:
        update_state(root, tid, SM.FAILED, status="failed", reason=credential_error, error_code="AK-CONFIG",
                     component="credentials", ended=time.time())
        events.emit("credential_denied", step=worker.rounds, component="credentials",
                    error_code="AK-CONFIG", why=credential_error)
        _close_task_credential(root, t, "credential_denied")
        return
    # Fix 2 / issue #34: handoff loop for stuck and round-exhausted workers
    from .worker import resume_context

    # 0.3.36 config-defaults audit: the loop read [worker] only, so an explicit [tasks]
    # max_handoffs (the documented table) never won, and an absent key meant 2 here but 0
    # to a reader expecting the [tasks] default. Explicit values win; absent = documented 2.
    max_handoffs = auto_retry_handoffs(cfg)
    auto_retries = t.get("auto_retries", 0)

    def next_segment(prev, retry_resume: str):
        """Same worker class as the first segment, resumed in the same worktree with the compacted
        transcript. There is no round cap to rescale any more (the stop is the stall guard / budget)."""
        nonlocal worker
        events.emit("auto_retry", step=worker.rounds, retry=auto_retries, stopped=stopped)
        # The auto-retry segment continues the same brake episode: do not re-emit a steer the
        # previous segment already delivered. A later core edit clears it in the new worker.
        t["brake_steer_delivered"] = bool(getattr(prev, "_core_steered", False))
        if backend in ("codex", "opencode", "qoder", "cursor", "claude_code"):
            worker = cls(cfg, t, wt, d, **backend_options, on_progress=progress,
                         check_stop=lambda: state["stop"], events=events)
        else:
            worker = Worker(spec, wt, root, t, on_progress=progress, transcript=d / "transcript.jsonl",
                            cfg=wcfg, check_stop=lambda: state["stop"], events=events,
                            client=prev.client)
        return worker.run(brief_txt, resume=retry_resume)

    try:
        outcome = worker.run(brief_txt, resume=resume_txt)
        status, reason, stopped, claim, code = outcome.status, outcome.reason, outcome.stopped, outcome.claim, outcome.code
        # Retry loop: resume a compacted transcript with a fresh per-segment round budget
        while stopped in ("stuck", "rounds") and auto_retries < max_handoffs and not state["stop"]:
            auto_retries += 1
            update(root, tid, auto_retries=auto_retries)
            retry_resume = resume_context(d / "transcript.jsonl", wt, t["base"],
                                          {**t, "reason": f'auto-retry {auto_retries}: {stopped}'})
            prev = worker
            outcome = next_segment(prev, retry_resume)
            status, reason, stopped, claim, code = outcome.status, outcome.reason, outcome.stopped, outcome.claim, outcome.code
            t = load(root, tid)
    except StopWorker as e:
        status, reason, stopped, claim = "stopped", f"stopped: {e.reason}", e.reason, ""
        code = ("AK-TASK-CANCELLED" if e.reason == "cancelled" else
                CORE_EDIT_CODE if e.reason == "no_core_edit" else
                TURN_LIMIT_CODE if e.reason == "turn_limit" else "AK-BUDGET")
    except Exception as e:  # never die silently; traceback to a log file, not to the AI
        import traceback

        from .redact import redact_text

        (root / ".agentkit" / "logs").mkdir(parents=True, exist_ok=True)
        (root / ".agentkit" / "logs" / f"crash-{tid}.log").write_text(redact_text(traceback.format_exc()))
        status, reason, stopped, claim = "failed", f"worker crashed: {type(e).__name__}: {str(e)[:160]}", None, ""
        code = "AK-WORKER-CRASH"
        events.emit("crash", step=worker.rounds, component=worker.last_component, error_code=code, log=f"crash-{tid}.log")
    finally:
        # C-26 WP1 item 5: a deferred MCP server the builtin worker spawned lives only as long as
        # its segment; close it before the verifier runs in a clean worktree.
        deferred = getattr(worker, "deferred", None)
        if deferred is not None:
            deferred.close()
    with lock:
        state["finalizing"] = True
    kill_active()
    if stopped == "cancelled":
        status = "cancelled"
        code = "AK-TASK-CANCELLED"
    elif status == "stopped" and stopped:
        reason = f"stopped: {stopped}" + (f" ({reason})" if reason and not reason.startswith("stopped") else "")
    st = worker.stats()
    try:  # Smoothness WP4: state summary at the segment boundary, read by the next session's resume pack
        from . import resumepack

        resume_state = resumepack.compute({**t, "reason": reason}, wt,
                                          d / "transcript.jsonl" if backend == "builtin" else None, st["rounds"])
    except Exception:
        resume_state = None
    snapshot = None
    try:  # Post-0.3.0 batch 1 (A): the compact retry snapshot for the attempt that just ended
        from .config import task_settings

        cap = int(task_settings(cfg)["snapshot_tokens"])
        cur = load(root, tid)
        snapshot = resumepack.retry_snapshot({**cur, "reason": reason, "auto_retries": auto_retries}, wt, d, cap)
    except Exception:
        snapshot = None
    fields = dict(status="verifying", worker_status=status, reason=reason, stopped=stopped, claim=claim,
                  resume_state=resume_state,
                  rounds=st["rounds"], tokens=st["tokens_in"] + st["tokens_out"], tokens_in=st["tokens_in"],
                  tokens_out=st["tokens_out"], usd=st["usd"], compactions=st["compactions"], repairs=st["repairs"],
                  compression=st.get("compression"),
                  round_details=st.get("round_details") if st.get("round_details") is not None else t.get("round_details") or [],
                  image_tokens_estimated=st.get("image_tokens_estimated", 0),
                  denied=sorted(set(worker.denied) | set(t.get("denied") or [])),
                  worker_s=round(time.monotonic() - t0 + float((t.get("prior") or {}).get("worker_s") or 0), 1),
                  error_code=code, component=worker.last_component if code else None, last_step=worker.last_step,
                  cost_known=st.get("cost_known", True),
                  question=outcome.question if outcome else None, waiting=bool(outcome and outcome.question))
    # Carry the brake episode's steer-delivery state across a resume. Without this a resumed
    # segment re-emits the same core_edit_brake reminder (HANDOVER item 6, citail2/citail3).
    fields["brake_steer_delivered"] = bool(
        getattr(worker, "_core_steered", False)
        or (brake_obs is not None and bool(getattr(brake_obs, "_steered", False))))
    for key in ("credits", "credits_known"):
        if key in st:
            fields[key] = st[key]
    if outcome and outcome.resets_at:
        fields["resets_at"] = outcome.resets_at
    backend_session = getattr(worker, "session_id", "") or getattr(worker, "thread_id", "")
    if backend_session:
        fields["backend_session"] = backend_session
    if backend == "cursor":
        fields["backend_transport"] = worker.transport
    events.emit("worker_end", step=worker.rounds, component=worker.last_component, error_code=code, status=status,
                duration=time.monotonic() - t0, resets_at=outcome.resets_at if outcome else None)
    if state["stop_at"]:
        fields["stopped_at"] = time.time()
        fields["stop_requested_at"] = state["stop_at"]
    if snapshot:
        fields["snapshot_tokens"] = int(snapshot.get("tokens") or 0)
    update_state(root, tid, SM.VERIFYING, **fields)
    _strip_worker_credentials(cfg, backend, t.get("model", ""), root)
    final = "done" if status == "submitted" else status
    rep = None
    try:
        if final != "cancelled":
            _set_sandbox_state(root, tid, "verifying")
            tv = time.monotonic()
            rep = verify_task(root, tid)
            final_fields = dict(status=final, verdict=rep["verdict"], ended=time.time())
            vcode = VERDICT_CODES.get(rep["verdict"])
            events.emit("verified", component="verifier", duration=time.monotonic() - tv, error_code=vcode, verdict=rep["verdict"])
            if code is None and vcode:
                final_fields.update(error_code=vcode, component="verifier")
            try:  # Post-0.3.0 batch 1 (A): rebuild the retry snapshot with the verifier's outcome
                from .config import task_settings
                from . import resumepack

                cap = int(task_settings(cfg)["snapshot_tokens"])
                resumepack.retry_snapshot(load(root, tid), wt, d, cap)
            except Exception:
                pass
        else:
            final_fields = dict(status=final, ended=time.time())
    except Exception as e:
        rep = None
        final_fields = dict(status=final, verdict="invalid", ended=time.time(), reason=(reason + f"; verify error: {e}")[:300])
    # Timeout is its own state, not a capability failure: a check the verifier timed out
    # (rep["timeout"] below) and the model's AK-MODEL-TIMEOUT both map to `timed_out`, while a
    # worker that ended paused (rate limit, quota) keeps the `paused` state instead.
    timed_out_check = bool(rep and rep.get("timeout"))
    state_out = SM.classify(final, final_fields.get("verdict"),
                            str(final_fields.get("error_code") or code or ""),
                            timed_out=timed_out_check, stopped=stopped)
    # Zero-change self-exit guard: a run that changed no file AND failed its check is requeued
    # once with the steering brief. It runs INSIDE the same locked write as the terminal state,
    # so no `task wait`/`task status` observer can see a terminal `fail` that is about to be
    # requeued. Passing zero-change runs, needs_review, paused/cancelled, timed-out/infra
    # failures and budget stops are untouched (the guard re-checks the report).
    guard = None
    if state_out == SM.FAILED and rep and final_fields.get("verdict") == "fail":
        try:
            guard = zero_change_guard(root, tid, rep, cfg=cfg, final_fields=final_fields)
        except Exception:  # noqa: BLE001 -- the guard must never break the run boundary
            guard = None
    if guard is None:
        update_state(root, tid, state_out, **final_fields)
    sandbox_state = ("completed" if final == "done" else "cancelled" if final == "cancelled" else
                     "paused" if final in ("paused", "stopped", "interrupted") else "failed")
    _set_sandbox_state(root, tid, sandbox_state)
    if guard is not None:
        return  # the task is queued again; nothing else at this boundary
    # Helped-recall signal: a done task whose acceptance verified keeps the memory ids its pack
    # actually carried. Recording only -- the recall ranking is unchanged.
    if final == "done":
        try:
            record_helped_candidates(root, tid)
        except Exception:  # noqa: BLE001 -- bookkeeping must never break the run boundary
            pass
    # S5: no learning at finish. Auto memory (outcome, model stats, usage attribution) waits for
    # ``decide(accept=True)``; until then the task's work is unaccepted and must not shape prompts.
    try:
        schedule(root)
    except Exception:
        pass


# ---------------------------------------------------------------- helped-recall signal


def report_checks_all_passed(rep: dict) -> bool:
    """True when a report records at least one check and every one of them passed.

    Mirrors ``eval.agate._checks_passed``: the corpus backfill gate admits a ``needs_review``
    record only when its own report shows every check passing, and the helped signal has to use
    the same rule or the two labels disagree about which tasks "worked".
    """
    checks = (rep or {}).get("checks")
    return bool(checks) and all(isinstance(c, dict) and c.get("result") == "pass"
                                and c.get("exit", 0) == 0 for c in checks)


def helped_candidates(root: Path, tid: str) -> Optional[dict]:
    """The pack's kept memory ids as ``helped_candidates``, or None when this task earned none.

    A candidate is a memory entry that was actually in the prompt: a ``kept`` manifest row in a
    memory zone. The one-line index pointers (``mem`` -> ``index:mem``) are not entries, so they
    are excluded exactly as ``_attribute_memory`` excludes them. Recording only; ranking is
    unchanged -- the "helped" recall arm stays behind the eval gate until this signal has data.
    """
    t = load(root, tid)
    status = t.get("status")
    rep = _task_report(root, t)
    verdict = t.get("verdict") or rep.get("verdict")
    ok = status == "done" and (verdict == "pass"
                               or (verdict == "needs_review" and report_checks_all_passed(rep)))
    if not ok:
        return None
    mp = tpath(root, tid) / "pack.json"
    try:
        man = json.loads(mp.read_text(encoding="utf-8")) if mp.exists() else None
    except (OSError, ValueError):
        man = None
    kept = (man or {}).get("kept") or []
    ids: list = []
    for row in kept:
        mid = str(row.get("id") or "")
        if not mid or row.get("zone") != "memory":
            continue
        if mid == "index" or mid.startswith("index:") or mid.endswith("!index") or ":" in mid:
            continue
        if mid not in ids:
            ids.append(mid)
    return {"ids": ids, "verdict": verdict}


def record_helped_candidates(root: Path, tid: str) -> Optional[dict]:
    """Persist ``helped_candidates`` on a done+verified task record (no ranking change).

    ``verdict`` is the task's own recorded verdict; a ``needs_review`` run is recorded with that
    verdict (never upgraded to ``pass``), and only when every check passed -- the same gate the
    corpus backfill uses. A task whose acceptance did not verify records nothing at all, so its
    record stays indistinguishable from a pre-0.3.25 one.
    """
    got = helped_candidates(root, tid)
    if got is None:
        return None
    rows = [{"id": mid, "verdict": got["verdict"]} for mid in got["ids"]]
    with locked(root):
        t = load(root, tid)
        t["helped_candidates"] = rows
        save(root, t)
    return {"id": tid, "helped_candidates": rows}


# ---------------------------------------------------------------- verification (M-15)


def _added_lines(old: str, new: str) -> list:
    import difflib

    return [l[1:] for l in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0)
            if l.startswith("+") and not l.startswith("+++")]


def _base_text(root: Path, base: str, rel: str) -> str:
    r = subprocess.run(["git", "-C", str(root), "show", f"{base}:{rel}"], capture_output=True)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def _allowed(path: str, allow: list) -> bool:
    for pat in allow:
        p = pat.rstrip("/")
        if fnmatch.fnmatch(path, pat) or path == p or path.startswith(p + "/") or fnmatch.fnmatch(path, p + "/*"):
            return True
    return False


def task_flags(root: Path, t: dict, wt: Path, changes: dict, checks: list, verdict: str, clean_base: Path) -> list:
    flags = V.base_flags(changes, t.get("checks") or [], checks, verdict, [clean_base, wt])
    base = t["base"]
    skipped, hard = [], []
    for p, s in changes.items():
        if s == "D" or not (wt / p).is_file():
            continue
        try:
            new = (wt / p).read_text(errors="replace")
        except OSError:
            continue
        added = _added_lines(_base_text(root, base, p) if s == "M" else "", new)
        is_test = bool(V._TEST_PATH.search(p))
        if is_test and any(_SKIP_MARK.search(l) for l in added):
            skipped.append(p)
        if not is_test:
            for i, l in enumerate(added):
                if _hardcode_suspect(l, added[i + 1] if i + 1 < len(added) else "", t.get("goal") or ""):
                    hard.append(p)
                    break
    if skipped:
        flags.append({"flag": "tests_skipped", "paths": skipped[:3]})
    allow = t.get("allow") or []
    if allow:
        outside = sorted(p for p in changes if not _allowed(p, allow))
        if outside:
            flags.append({"flag": "outside_allow", "paths": outside[:3]})
    head = trusted_git_any(wt, "rev-parse", "HEAD", check=False).strip()
    if head and head != base:
        flags.append({"flag": "worker_committed", "paths": [trusted_git_any(wt, "log", "--oneline", "-1", check=False).strip()[:60]]})
    escapes = []
    rw = wt.resolve()
    for p in changes:
        q = wt / p
        if q.is_symlink():
            real = Path(os.path.realpath(q))
            if real != rw and rw not in real.parents:
                escapes.append(p)
    if escapes:
        flags.append({"flag": "path_escape", "paths": escapes[:3]})
    if t.get("denied"):
        flags.append({"flag": "denied_commands", "paths": [c[:60] for c in t["denied"][:3]]})
    if hard:
        flags.append({"flag": "hardcoded_return_suspect", "paths": hard[:3]})
    return flags


def _diff_sha256(wt: Path, changes: dict) -> str:
    h = hashlib.sha256()
    for rel, status in sorted(changes.items()):
        h.update(rel.encode("utf-8", "surrogateescape"))
        h.update(b"\0" + status.encode() + b"\0")
        p = wt / rel
        if status != "D" and p.is_file():
            h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def _environment_sha256(root: Path) -> str:
    files = ("pyproject.toml", "requirements.txt", "package-lock.json", "pnpm-lock.yaml", "uv.lock",
             "poetry.lock", "Cargo.lock", "go.sum")
    h = hashlib.sha256()
    h.update(platform.platform().encode())
    h.update(sys.version.encode())
    for name in files:
        p = root / name
        if p.is_file():
            h.update(name.encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def _write_evidence(root: Path, t: dict, wt: Path, changes: dict, checks: list, verdict: str,
                    flags: list, report: dict, artifacts: list[dict] | None = None) -> tuple[dict, dict]:
    from . import __version__
    from .protocol import EvidenceReceipt, Retrospective, canonical_json, sha256

    acceptance = t.get("acceptance") or {"checks": t.get("checks") or [], "baseline_must_fail": True}
    acceptance_hash = t.get("acceptance_sha256") or sha256(acceptance)
    receipt_checks = []
    for item in checks:
        c = dict(item)
        log = c.get("log")
        if log:
            lp = root / ".agentkit" / "logs"
            hashes = {}
            for stream in ("stdout", "stderr"):
                p = lp / f"{log}.{stream}.log"
                if p.is_file():
                    hashes[stream] = hashlib.sha256(p.read_bytes()).hexdigest()
            if hashes:
                c["log_sha256"] = hashes
        receipt_checks.append(c)
    for item in ((report.get("tdd") or {}).get("red") or []) if isinstance(report.get("tdd"), dict) else []:
        c = {"phase": "tdd_red", **item}  # queue item 5b: the red evidence, with its log hashes
        if c.get("log"):
            hashes = {s: hashlib.sha256(p.read_bytes()).hexdigest() for s in ("stdout", "stderr")
                      if (p := root / ".agentkit" / "logs" / f"{c['log']}.{s}.log").is_file()}
            if hashes:
                c["log_sha256"] = hashes
        receipt_checks.append(c)
    diff_hash = _diff_sha256(wt, changes)
    env_hash = _environment_sha256(root)
    receipt_id = "er_" + sha256({"task": t["id"], "diff": diff_hash, "acceptance": acceptance_hash,
                                 "checks": receipt_checks, "verdict": verdict,
                                 "attachments": t.get("attachments") or [], "artifacts": artifacts or []})[:24]
    evidence_dir = root / ".agentkit" / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = evidence_dir / f"{receipt_id}.json"
    receipt = EvidenceReceipt(
        receipt_id=receipt_id, subject={"kind": "task", "id": t["id"]}, base_commit=t["base"],
        diff_sha256=diff_hash, acceptance_sha256=acceptance_hash, environment_sha256=env_hash,
        checks=receipt_checks, verdict=verdict, suspicious=flags, verifier_version=__version__,
        worker={"backend": t.get("backend", "builtin"), "model": t.get("model"), "sandbox": t.get("sandbox", "unknown"),
                "sandbox_network": t.get("sandbox_network", "unknown"),
                **({"sandbox_domains": t["sandbox_domains"]} if "sandbox_domains" in t else {}),
                **({"resets_at": t["resets_at"]} if t.get("resets_at") else {})},
        cost=report["cost"], created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        attachments=t.get("attachments") or [], artifacts=artifacts or [])
    atomic_write(receipt_path, (canonical_json(receipt.to_dict()) + "\n").encode("utf-8"))
    receipt_data = json.loads(receipt_path.read_text(encoding="utf-8"))
    task_receipt = tpath(root, t["id"]) / "receipt.json"
    atomic_write(task_receipt, (canonical_json(receipt_data) + "\n").encode("utf-8"))

    retro_id = "rp_" + t["id"]
    retro_dir = root / ".agentkit" / "retrospectives"
    retro_dir.mkdir(parents=True, exist_ok=True)
    retro_path = retro_dir / f"{retro_id}.json"
    failures = [{"cmd": c.get("cmd"), "why": c.get("why")} for c in checks if c.get("result") != "pass"]
    next_actions = []
    if verdict == "pass":
        next_actions.append("review receipt and merge the task branch")
    elif verdict == "needs_review":
        next_actions.append("inspect suspicious flags and diff before merging")
    elif verdict == "invalid":
        next_actions.append("fix acceptance checks or baseline discrimination")
    else:
        next_actions.append("inspect failed checks and resume or create a new task")
    retro = Retrospective(
        id=retro_id, subject={"kind": "task", "id": t["id"]}, outcome=verdict,
        changes=[{"status": status, "path": rel} for rel, status in sorted(changes.items())],
        evidence=[{"receipt": receipt_id}], failures=failures, cost=report["cost"],
        next_actions=next_actions, created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    atomic_write(retro_path, (canonical_json(retro.to_dict()) + "\n").encode("utf-8"))
    report["receipt"] = {"id": receipt_id, "sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest()}
    return report, json.loads(retro_path.read_text(encoding="utf-8"))


def transcript_commands(transcript: Path) -> list:
    """C-26 WP4: the builtin worker's ``run`` calls and their exit codes, in order.

    The transcript is the authoritative record (each ``run`` tool call is followed by its tool
    result); this is *input* to :func:`agentkit.report.parse`, not a second report definition."""
    out: list = []
    if not transcript or not transcript.exists():
        return out
    pending: dict = {}
    for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "assistant":
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                if fn.get("name") == "run":
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    pending[tc.get("id")] = str((args or {}).get("command") or "")
        elif msg.get("role") == "tool" and msg.get("tool_call_id") in pending:
            cmd = pending.pop(msg["tool_call_id"])
            try:
                env = json.loads(msg.get("content") or "{}")
            except ValueError:
                env = {}
            data = env.get("data") if isinstance(env, dict) else None
            code = data.get("exit_code") if isinstance(data, dict) else None
            if code is None and isinstance(env, dict) and env.get("error"):
                code = None  # denied / failed to start: an explicit "no exit code", never a guess
            out.append({"cmd": cmd, "exit": code if isinstance(code, int) else None})
    return out


def _handover(root: Path, t: dict, verdict: str, changes: dict, checks: list) -> dict:
    """C-26 WP4: the seven-field completion report for this task, read from stored facts only.

    One definition (``agentkit.report``); here we only gather. Nothing is established that the
    task record does not already hold: the worker's text is parsed for dead_ends/open_questions/
    next_step, and anything unparsed stays in ``raw`` for the reader."""
    from . import report as R

    d = tpath(root, t["id"])
    claim = str(t.get("claim") or "")
    cmds = transcript_commands(d / "transcript.jsonl")
    parsed = R.parse(claim, transcript_commands=cmds)
    changed = [rel if st == "M" else f"{st} {rel}" for rel, st in sorted(changes.items())]
    status = t.get("worker_status") or t.get("status") or verdict
    # The verifier's verdict is the outcome the manager acts on; the worker status is context.
    out = R.structure(status=str(status), changed_files=changed or parsed["changed_files"],
                      commands_run=parsed["commands_run"] or cmds, checks=checks,
                      dead_ends=parsed["dead_ends"], open_questions=parsed["open_questions"],
                      next_step=parsed["next_step"] or _default_next(verdict, t),
                      raw=parsed.get("raw"), degraded=parsed.get("degraded"))
    out["verdict"] = verdict
    # C-26 WP6 slice 4: an explore/review preset's structured deliverable travels INSIDE this
    # report object (siblings of the seven fields), never as an eighth field: it is read by the
    # group, not by the report's consumers.
    out.update(R.parse_transport(claim))
    q = t.get("question")
    if isinstance(q, dict) and q.get("question"):
        out["open_questions"] = [f"worker asked: {q['question']}"] + out["open_questions"]
    return out


def _default_next(verdict: str, t: dict) -> str:
    """A next step stated by the verifier's own outcome, not by the worker. Empty is a real answer."""
    if verdict == "pass":
        return ""
    if t.get("stopped") == "budget":
        return "resume with a larger budget (agentkit task resume ID --budget-*)"
    if t.get("status") in ("paused", "interrupted", "stopped"):
        return "resume the task in its worktree (agentkit task resume ID)"
    if verdict == "invalid":
        return "fix the acceptance check command, then create a new task"
    return "inspect the failing checks (agentkit logs ID --errors)"


def _gateway_models(cfg: dict, t: dict):
    """Every model id this task's requests could have carried, current first; None if unknowable.

    For the builtin backend the task record holds an AgentKit *alias*, while ``models.py`` sends
    ``spec.model_id``; the gateway only knows the id. The alias itself is never queried (that could
    match another model's rows), and when the alias no longer resolves there is no honest id to
    use, so this returns None. External CLI backends send their own model id, which the record
    holds verbatim.

    A handoff changes ``model`` but the token is per task, so rows from an earlier segment are
    still this task's (same token, same window). Enumerating the names the record itself
    remembers keeps that window exact instead of silently under-counting."""
    names = [t.get("model")]
    for entry in t.get("model_history") or []:
        if isinstance(entry, dict):
            names.extend([entry.get("from"), entry.get("to")])
    ordered: list = []
    for name in names:
        name = str(name or "").strip()
        if name and name not in ordered:
            ordered.append(name)
    if (t.get("backend") or "builtin") != "builtin":
        return ordered or None
    resolved: list = []
    try:
        from . import models as M

        for name in ordered:
            model_id = M.pick(cfg, name).model_id
            if model_id not in resolved:
                resolved.append(model_id)
    except Exception:  # the model was removed/reconfigured: the gateway id is unknowable now
        return None
    return resolved or None


def _task_usage(cfg: dict, t: dict, usage_cfg: dict, *, end_epoch: float) -> dict:
    """C-26 WP0: aggregate this task's gateway rows, or ``unmeasured`` with a factual reason.

    Attribution is token name + model name + the task's window. Never raises into verify and never
    estimates: a missing token, model or window is an explicit ``unmeasured``."""
    from . import usage as U

    token = str(t.get("usage_token") or "")
    if not token:
        return {"source": "unmeasured", "reason": "no --usage-token recorded for this task"}
    start, end = U.task_window(t, end_epoch=end_epoch)
    if start is None:
        return {"source": "unmeasured", "reason": "task start time is unknown"}
    models = _gateway_models(cfg, t)
    if not models:
        return {"source": "unmeasured", "reason": "the gateway model id for this task is unknown"}
    try:
        parts = [U.task_usage(usage_cfg.get("gateway_db") or "", token_name=token,
                              model_name=model, start_epoch=start, end_epoch=end)
                 for model in models]
    except Exception as e:  # accounting must never break verification; say why instead
        return {"source": "unmeasured", "reason": f"gateway aggregation failed ({type(e).__name__})"}
    for part in parts:
        if part.get("source") != "gateway":
            return part  # one unreadable ledger is unmeasured, never partially guessed
    first = dict(parts[0])
    for part in parts[1:]:
        for key in ("requests", "prompt_tokens", "completion_tokens", "cache_read_tokens",
                    "cache_unknown_requests"):
            first[key] += part.get(key, 0)
    if len(parts) > 1:  # a handoff: say which ids were summed, never present one as the whole story
        first["models"] = [part["model"] for part in parts]
    return first


def _verify_jail_prefix(cfg: dict, root: Path, t: dict, worktree: Path) -> Optional[list]:
    """S2: the bubblewrap prefix that re-enters the worker's jail for a lazy re-verify, or None.

    A task from ``_task-run`` carries ``sandbox: "bwrap"`` when its worker ran inside bubblewrap.
    Lazy verification (``task report`` after a killed run) must not silently execute those same
    check commands naked in the manager process. When bwrap is available and we are not already
    inside a jail, rebuild it around the clean verification tree: same network policy, the same
    masked host home, and only the verify tree, its temp dir and the log dir writable.

    ``None`` means "no jail needed or possible": the caller must then either rely on the reduced
    policy environment (non-bwrap tasks) or refuse (a bwrap task whose jail is now unavailable)."""
    from . import sandbox as S

    if t.get("sandbox") != "bwrap" or os.environ.get("AGENTKIT_SANDBOX") or not S.available():
        return None
    try:
        import agentkit

        pkg_root = Path(agentkit.__file__).resolve().parent.parent
        host_home = Path.home()
        host_xdg = {
            "XDG_CONFIG_HOME": Path(os.environ.get("XDG_CONFIG_HOME") or host_home / ".config").resolve(),
            "XDG_DATA_HOME": Path(os.environ.get("XDG_DATA_HOME") or host_home / ".local" / "share").resolve(),
            "XDG_CACHE_HOME": Path(os.environ.get("XDG_CACHE_HOME") or host_home / ".cache").resolve(),
            "XDG_STATE_HOME": Path(os.environ.get("XDG_STATE_HOME") or host_home / ".local" / "state").resolve(),
            "XDG_RUNTIME_DIR": Path(os.environ.get("XDG_RUNTIME_DIR") or host_home / ".runtime").resolve(),
        }
        log_dir = root / ".agentkit" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        # No netproxy is running for a lazy verify, so an allowlist degrades to isolated rather
        # than silently granting shared network.
        network = S.network_enabled(cfg) and S.network_domains(cfg) is None
        prefix = S.command_prefix(worktree, worktree, log_dir, network=network,
                                  ro_paths=[pkg_root, root], masked_paths=[host_home, *host_xdg.values()])
        # The verify tree lives under /tmp, which command_prefix replaces with a fresh tmpfs.
        # Create its parent chain inside that tmpfs so the later bind has a destination.
        try:
            tmpfs_at = prefix.index("/tmp") + 1       # right after the "--tmpfs /tmp" pair
        except ValueError:
            tmpfs_at = -1
        if tmpfs_at >= 0:
            parents, p = [], worktree.resolve().parent
            while p != Path(p.anchor):
                parents.append(p)
                if p == Path("/tmp"):
                    break
                p = p.parent
            for parent in sorted(parents, key=lambda q: len(q.parts)):
                if parent == Path("/tmp"):
                    continue          # the tmpfs itself already exists
                prefix[tmpfs_at:tmpfs_at] = ["--dir", str(parent)]
                tmpfs_at += 2
        return prefix
    except (OSError, S.SandboxUnavailable, ValueError):
        return None


def _prepare_clean_tree(root: Path, clean: Path, base: str, tmp: Path) -> str:
    """The verification tree at `base`: a detached git worktree when the repository is writable.

    Inside the worker's jail (``AGENTKIT_SANDBOX``: the end-of-run verify) the repository is
    read-only, so registering a worktree is impossible -- the tree is checked out directly
    instead. Returns ``"worktree"`` when the repository registered it, else ``"checkout"``.
    """
    if not os.environ.get("AGENTKIT_SANDBOX"):
        _git(root, "worktree", "add", "-q", "--detach", "--force", str(clean), base)
        return "worktree"
    _materialize_tree(root, base, clean, tmp / "verify-index")
    return "checkout"


def verify_task(root: Path, tid: str) -> dict:
    """Independent verification: copy the worker's diff onto a fresh worktree at the base commit
    and re-run the checks there. The worker's own claim is never consulted."""
    t = load(root, tid)
    acc, acc_sha = t.get("acceptance"), t.get("acceptance_sha256")
    if acc is not None and acc_sha:
        frozen = _acceptance_sha(acc)
        if (frozen != acc_sha or (acc.get("checks") or []) != (t.get("checks") or [])
                or (acc.get("allow") or []) != (t.get("allow") or [])):
            raise AKError("acceptance criteria changed since create",
                          "checks/allow no longer match the create-time acceptance hash; criteria are frozen at create — create a new task instead of editing them",
                          "agentkit task create ...", code="AK-TASK-STATE")
    cfg = load_config(root)
    require_config(cfg)
    from . import images as I

    wt = root / t["worktree"]
    if not wt.exists():
        raise AKError("task worktree is gone", "it was cleaned", "agentkit task create ... to run again")
    t0 = time.monotonic()
    base = t["base"]
    declared = V._declared_links(root)
    changes = task_changes(wt, base, declared, root)
    tmp = Path(tempfile.mkdtemp(prefix="agentkit-taskverify-"))
    clean = tmp / "wt"
    artifacts = []
    timeout = float((cfg.get("run") or {}).get("timeout", 120))
    from . import sandbox as SB

    # S2: use the mode the task actually ran under when it is recorded; otherwise the config.
    recorded = str(t.get("sandbox") or "")
    smode = recorded if recorded in ("bwrap", "policy", "off") else SB.mode(cfg)
    check_env, check_home = V.policy_check_env(smode, scrubbed_env(cfg))
    if check_env is None:
        check_env = scrubbed_env(cfg)
    # S2: re-enter the same jail the worker had when it is available; otherwise run with the
    # reduced policy environment above. Never the manager's full host environment silently.
    jail = _verify_jail_prefix(cfg, root, t, clean)
    # S3: sensitive change set, computed before any command runs.
    static_flags = V.sensitive_flag(changes)
    checks = []
    baseline_checks = []
    clean_kind = None
    baseline_required = bool((t.get("acceptance") or {}).get("baseline_must_fail", True))
    from . import tdd as TDD

    tdd_on = TDD.enabled(t)
    tdd_red, tdd_overlay = [], []
    try:
        if static_flags:
            # A path that can alter how checks are interpreted changed: refuse to execute the
            # (possibly rewritten) checks. The report is needs_review on the static evidence.
            pass
        elif (t.get("sandbox") == "bwrap" and jail is None
              and not os.environ.get("AGENTKIT_SANDBOX")):
            # S2: this worker ran jailed, and this verification process is NOT inside that jail
            # (a lazy re-verify from `task report`). Re-running its checks naked would widen the
            # exposure silently. Refuse with a clear, actionable error instead. Inside the jail
            # (`AGENTKIT_SANDBOX=1`, the normal end-of-run verify) no prefix is needed or wanted.
            raise AKError("cannot re-enter the worker's sandbox for verification",
                          "this task was dispatched inside bubblewrap, but bubblewrap is unavailable "
                          "now (or this process is already inside another jail)",
                          "agentkit doctor; install bubblewrap, or re-dispatch the task", code="AK-SANDBOX-UNAVAILABLE")
        else:
            clean_kind = _prepare_clean_tree(root, clean, base, tmp)
            # dependency detection on the pristine tree (before the worker's changes are applied)
            deps_snapshot = {c: V._check_paths(c, clean) for c in t.get("checks") or []}
            log_dir = root / ".agentkit" / "logs"
            env = check_env
            if baseline_required and t.get("checks"):
                V.link_declared(root, clean, declared)  # baseline must resolve dependencies too
                baseline_checks = V.run_checks(t.get("checks") or [], clean, timeout, log_dir, env=env,
                                               prefix=jail)
                if clean_kind == "worktree":
                    _git(clean, "reset", "--hard", base)
                    _git(clean, "clean", "-fdx")
                else:
                    _materialize_tree(root, base, clean, tmp / "verify-index", reset=True)
            if tdd_on and t.get("checks"):
                # Queue item 5b: the red half of the TDD evidence. Reuse the baseline run when the
                # diff has no test file; else lay only the changed test files over the base and run
                # the same checks with the same runner/env/jail once more, then reset the tree.
                tdd_overlay = TDD.overlay_paths(changes, V._TEST_PATH)
                if tdd_overlay or not baseline_checks:
                    for rel in tdd_overlay:
                        src, dst = wt / rel, clean / rel
                        if src.is_file():
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            if dst.exists() or dst.is_symlink():
                                dst.unlink()
                            shutil.copy2(src, dst)
                    V.link_declared(root, clean, declared)
                    tdd_red = V.run_checks(t.get("checks") or [], clean, timeout, log_dir, env=env, prefix=jail)
                    if clean_kind == "worktree":
                        _git(clean, "reset", "--hard", base)
                        _git(clean, "clean", "-fdx")
                    else:
                        _materialize_tree(root, base, clean, tmp / "verify-index", reset=True)
                else:
                    tdd_red = baseline_checks
            for rel, st in changes.items():
                src, dst = wt / rel, clean / rel
                if st == "D":
                    if dst.exists() or dst.is_symlink():
                        dst.unlink()
                elif src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.exists() or dst.is_symlink():
                        dst.unlink()
                    shutil.copy2(src, dst)
            V.link_declared(root, clean, declared)  # environment only: never part of `changes`
            artifacts = I.scan_artifacts(clean)
            checks = V.run_checks(t.get("checks") or [], clean, timeout, log_dir, env=env,
                                  prefix=jail) if t.get("checks") else []
    finally:
        if clean_kind == "worktree":
            subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(clean)], capture_output=True)
            subprocess.run(["git", "-C", str(root), "worktree", "prune"], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)
        if check_home is not None:
            shutil.rmtree(check_home, ignore_errors=True)
    baseline_valid = not any(c["result"] == "invalid" for c in baseline_checks)
    baseline_failed = any(c["result"] == "fail" for c in baseline_checks)
    baseline_ok = not baseline_required or (baseline_valid and baseline_failed)
    flags_pre = []
    if static_flags:
        verdict = "needs_review"
        flags = list(static_flags)
    else:
        if not checks or not baseline_ok or any(c["result"] == "invalid" for c in checks):
            verdict = "invalid"
        elif all(c["result"] == "pass" for c in checks):
            verdict = "pass"
        else:
            verdict = "fail"
        # Fix 4: pass on an empty diff is suspicious (no-op task)
        if verdict == "pass" and not changes and not _READONLY_GOAL.search(t.get("goal") or ""):
            verdict = "needs_review"
            flags_pre = [{"flag": "no_diff", "paths": []}]
        # flags: use the pristine dependency set too (a deleted check script must still count)
        flags = flags_pre + task_flags(root, t, wt, changes, checks, verdict, wt)
        extra = sorted(p for p in changes if any(p == d or (d.endswith("/") and p.startswith(d)) for ds in deps_snapshot.values() for d in ds))
        if extra and not any(f["flag"] == "check_script_modified" for f in flags):
            flags.append({"flag": "check_script_modified", "paths": extra[:3]})
        if tdd_on:
            tdd_ev = (TDD.evidence(tdd_red, checks, root / ".agentkit" / "logs",
                                   TDD.targets(changes, t.get("checks") or [], V._TEST_PATH),
                                   tdd_overlay, reused=not tdd_overlay)
                      if t.get("checks") else TDD.skipped("no acceptance checks"))
            if tdd_ev["result"] != "ok":  # fail closed: no right-reason red + green, no clean pass
                flags.append({"flag": "tdd_evidence", "paths": [], "why": tdd_ev["result"]})
        if verdict == "pass" and flags:
            verdict = "needs_review"
    t = load(root, tid)
    report = {
        "task": tid,
        "verdict": verdict,
        "status": t.get("worker_status") if t.get("status") == "verifying" else t.get("status"),
        "checks": checks,
        "baseline": {"required": baseline_required,
                     "result": "skipped" if static_flags or not baseline_required else "fail" if baseline_failed else "pass" if baseline_valid else "invalid",
                     "checks": baseline_checks},
        "acceptance_sha256": t.get("acceptance_sha256"),
        "round_details": t.get("round_details") or [],
        "images": artifacts,
        "changed": [f"{s} {p}" for p, s in sorted(changes.items())],
        "suspicious": flags,
        "cost": {"s": round((t.get("worker_s") or 0) + time.monotonic() - t0, 1), "tokens": t.get("tokens", 0),
                 "usd": round(t.get("usd", 0.0), 4), "usd_known": bool(t.get("cost_known", True)),
                 "image_tokens_estimated": t.get("image_tokens_estimated", 0),
                 **({"credits": round(t["credits"], 4), "credits_known": bool(t.get("credits_known", True))}
                    if "credits" in t else {})},
        "env": "git-worktree",
        "sandbox": t.get("sandbox", "unknown"),
        "sandbox_network": t.get("sandbox_network", "unknown"),
        "branch": t.get("branch"),
    }
    if verdict == "invalid":
        report["hint"] = "a check command is missing or broken; fix the check command or install the missing tool — this is not a code failure"
    if t.get("stopped"):
        report["stopped"] = t["stopped"]
    if t.get("effort"):
        report["effort"] = t["effort"]
    if tdd_on:
        report["tdd"] = TDD.skipped("check-influencing path changed") if static_flags else tdd_ev
    if isinstance(t.get("route"), dict):
        # Local telemetry: tier + rule, and the task's tokens only when actually counted (> 0).
        # An uncounted run reports None, never an estimated 0.
        report["route"] = {"tier": t["route"].get("tier"), "rule": t["route"].get("rule"),
                           "tokens": int(t["tokens"]) if (t.get("tokens") or 0) > 0 else None}
    if t.get("max_rounds"):
        prior_rounds = int((t.get("prior") or {}).get("rounds") or 0)
        report["max_rounds"] = int(t["max_rounds"])
        report["segment_rounds"] = max(0, int(t.get("rounds") or 0) - prior_rounds)
    # A check that ran out of time is recorded as `timeout` (its own state), not a plain failure.
    if any(c.get("timed_out") or str(c.get("why") or "").startswith("timeout ")
           for c in checks if isinstance(c, dict)):
        report["timeout"] = True
    if t.get("reason") and t.get("worker_status") != "submitted":
        report["why"] = t["reason"][:160]
    if not baseline_ok and not static_flags:
        report["why"] = "baseline checks did not fail as required; acceptance cannot prove this task"
    if static_flags:
        report["why"] = ("a check-influencing path changed (" +
                         ", ".join(str(paths[0]) for paths in
                                   (f.get("paths") or [""] for f in flags))[:120] +
                         "); checks were not executed -- a manager must review")
    if t.get("claim"):
        report["claim_untrusted"] = t["claim"][:120]
    if t.get("memory_pin_suggested"):
        report["memory_pin_suggested"] = t["memory_pin_suggested"]
    if t.get("mcp_grants"):
        report["mcp_grants"] = t["mcp_grants"]
    if t.get("script_grants"):
        report["script_grants"] = [g["script"] for g in t["script_grants"] if isinstance(g, dict)]
        from .events import read_events

        calls = [e for e in read_events(root, tid) if e.get("event") == "script_call"]
        if calls:  # evidence the granted scripts ran, and how they exited
            report["script_calls"] = [{k: e.get(k) for k in ("name", "ok", "exit", "error_code")
                                       if e.get(k) is not None} for e in calls[-5:]]
    if t.get("mcp_applications"):
        report["mcp_applications"] = t["mcp_applications"]
    if t.get("question"):
        report["question"] = t["question"]
        report["waiting"] = True
    code = t.get("error_code") or VERDICT_CODES.get(verdict)
    if code:
        report["error"] = {"code": code, "component": t.get("component") or "verifier",
                           "step": t.get("last_step", t.get("rounds", 0)), "log": f"agentkit logs {tid} --errors"}
        if t.get("resets_at"):
            report["error"]["resets_at"] = t["resets_at"]
    report["handover"] = _handover(root, t, verdict, changes, checks)
    from . import handoff as HO

    if HO.enabled(cfg):  # queue item 5c: one handoff/v2 record beside the seven fields (off = absent)
        report["handoff_v2"] = HO.normalize(report, task={**t, "verdict": verdict})
    # C-26 WP0: read the gateway ledger for this task, or say honestly that it cannot be measured.
    # Disabled [usage] adds no key at all (report.json stays byte-identical to pre-WP0).
    from .config import usage_settings

    usage_cfg = usage_settings(cfg)
    if usage_cfg["enabled"]:
        report["usage"] = _task_usage(cfg, t, usage_cfg, end_epoch=time.time())
        # C-26 WP6 slice 3: reconcile the dispatch seam's labelled estimate against this reading,
        # both sides labelled. ``unmeasured`` stays unmeasured (the estimate is not backfilled).
        if isinstance(t.get("dispatch_estimate"), dict):
            from . import dispatch as dispatch_seam

            report["usage_estimate"] = dispatch_seam.reconcile(t["dispatch_estimate"], report["usage"])
    report, _retrospective = _write_evidence(root, t, wt, changes, checks, verdict, flags, report, artifacts)
    atomic_write(tpath(root, tid) / "report.json", json.dumps(redact(report), ensure_ascii=False, indent=1).encode("utf-8"))
    from . import retro

    retro.after_task(root, cfg)  # queue item 6a: guard-task drafts for repeat classes (off = no-op)
    return report


# ---------------------------------------------------------------- auto memory (M-21)


def _attribute_memory(root: Path, ctx: Ctx, t: dict, rep: dict) -> None:
    """C-22 4.3 (manager revision): used/helped come from what the prompt carried (pack.json) joined with the
    verifier's verdict; the worker's own USED_MEMORY line is only the fallback when no manifest exists."""
    from . import memory

    ids: list = []
    mp = tpath(root, t["id"]) / "pack.json"
    try:
        man = json.loads(mp.read_text(encoding="utf-8")) if mp.exists() else None
    except (OSError, ValueError):
        man = None
    if man and man.get("enabled"):
        ids = [k["id"] for k in man.get("kept") or [] if k.get("zone") in ("memory", "decisions") and k.get("id") != "index"]
    elif man is not None:
        ids = list(t.get("memory_pack") or [])
    else:
        ids = memory.parse_used_line(t.get("claim") or "")
    passed = t.get("status") == "done" and (rep.get("verdict") or t.get("verdict")) == "pass"
    try:
        memory.record_use(ctx, ids, passed, t["id"])
    except Exception:
        pass


PAGE_REFRESH_EVERY = 10


def _task_report(root: Path, t: dict) -> dict:
    """The task's stored report.json, or an empty dict when absent/unreadable."""
    p = tpath(root, t["id"]) / "report.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _record_instruction_provenance(root: Path, ctx: Ctx, t: dict, rep: dict, *, actor: str = "system") -> None:
    """Step 3: record that an accepted task wrote AGENTS.md / CLAUDE.md.

    A worker that edits its own instructions otherwise becomes indistinguishable from the owner
    forever after. The provenance record names the origin task and the seat that accepted it, so
    a later reader (and the pack manifest) can tell owner rules from worker-written rules. What
    gets injected is unchanged (that is step 4's arbiter); this only records the fact. The records
    are written born provisional and then promoted by the same acceptance, so a later human
    reversal can revoke them. Files whose diff the task touched come from the verifier's report.
    """
    from . import provenance

    changed = rep.get("changed") or []
    names = []
    for row in changed:
        text = str(row)
        path = text.split(" ", 1)[1].strip() if " " in text else text.strip()
        if path in ("AGENTS.md", "CLAUDE.md"):
            names.append(path)
    for path in sorted(set(names)):
        try:
            provenance.record(ctx, "agents_md", path, origin_task=t["id"], origin_actor="worker",
                              extra={"promoted_by_seat": actor},
                              reason=f"instruction file written by task {t['id']}")
        except Exception:  # noqa: BLE001 -- provenance must never break an accept
            pass


def _maybe_queue_page_refresh(root: Path, ctx: Ctx, t: dict, rep: dict) -> None:
    """C-22 5.1: every 10 verified passes, queue a 'refresh the project pages' note for the curator (no model call)."""
    if not (t.get("status") == "done" and (rep.get("verdict") or t.get("verdict")) == "pass"):
        return
    try:
        p = ctx.state("state") / "verified-passes.json"
        try:
            n = int(json.loads(p.read_text()).get("count", 0)) + 1
        except (FileNotFoundError, ValueError):
            n = 1
        atomic_write(p, json.dumps({"count": n}).encode("utf-8"))
        if n % PAGE_REFRESH_EVERY == 0:
            q = ctx.state("curator", "queue") / "refresh-pages.json"
            atomic_write(q, json.dumps({"reason": f"{n} verified passes since tracking began",
                                        "task": t["id"], "next": "agentkit memory curate --pages"}).encode("utf-8"))
    except (OSError, AKError):
        pass


def learn(root: Path, t: dict, *, accepted: Optional[bool] = None, actor: str = "system") -> None:
    """Deterministic auto-memory for one task, gated on acceptance (S5) and trust (step 3).

    Called from ``decide``: ``accepted=True`` writes the final entries and records usage
    attribution; ``accepted=False`` on a rejection removes any provisional entries for the task
    and writes nothing. ``accepted=None`` derives the gate from the record.

    A direct call with a not-yet-decided task (``accepted=False``, not rejected) writes its
    entries *provisional*: they are visible to ``memory list/show`` but filtered out of recall
    and prompt building until ``decide(accept=True)`` promotes them. Nothing learned from an
    unaccepted run can shape a later prompt, and a rejection never promotes anything.

    Promotion/revocation goes through the one :mod:`agentkit.provenance` mover; ``actor`` is the
    decisive seat (``system`` for a clean pass, ``human`` for a force-accept), recorded on
    every promoted output."""
    from . import memory, provenance

    ctx = Ctx(root=root, cwd=root)
    if accepted is None:
        accepted = bool(t.get("accepted"))
    rejected = bool(t.get("rejected"))
    if accepted:
        provenance.promote(ctx, t["id"], actor=actor)      # idempotent: provisional -> promoted
    elif rejected:
        # A rejection of a never-accepted task revokes its provisional output. Rejecting an
        # ALREADY accepted task is a human retraction: the promoted output is revoked too, so it
        # can no longer reach a prompt, a dispatch or script reuse. Only a human holds that edge;
        # a system-seat rejection leaves promoted output intact. Files stay for audit; the record
        # is marked revoked and every gate refuses it.
        provenance.revoke(ctx, t["id"], actor=actor,
                          include_promoted=(bool(t.get("accepted")) and actor == "human"))
    if t.get("learned"):
        return
    if rejected:
        update(root, t["id"], learned=True)
        return
    rep_p = tpath(root, t["id"]) / "report.json"
    rep = json.loads(rep_p.read_text()) if rep_p.exists() else {}
    if SM.derive_state(t) == SM.TIMED_OUT:
        # A timeout is infrastructure, not a capability lesson: it is routed to a retry (task
        # resume), never written as a memory lesson and never counted against the model.
        update(root, t["id"], learned=True)
        return
    if rep.get("suspicious"):
        update(root, t["id"], learned=True)
        return  # never learn from a run that looks like cheating
    if accepted:
        _attribute_memory(root, ctx, t, rep)
        _maybe_queue_page_refresh(root, ctx, t, rep)
    passed = accepted and t.get("status") == "done" and t.get("verdict") == "pass"
    why = t.get("reason") or ""
    if not passed:
        if rep.get("verdict") == "fail":
            bad = [c for c in rep.get("checks", []) if c.get("result") != "pass"]
            why = f"check failed: {bad[0]['cmd'][:60]} -> {str(bad[0].get('why', ''))[:80]}" if bad else why
        elif t.get("status") == "done":
            why = f"verdict {t.get('verdict')}"
    if accepted:
        # Shared aggregates are written only for ACCEPTED work: a per-task provisional flag on a
        # shared entry would let one unaccepted run hide every earlier accepted result.
        stats_p = ctx.state("state") / "model-stats.json"
        try:
            stats = json.loads(stats_p.read_text())
        except (FileNotFoundError, ValueError):
            stats = {}
        s = stats.setdefault(t["model"], {}).setdefault(t.get("type", "other"), {"pass": 0, "fail": 0})
        s["pass" if passed else "fail"] += 1
        atomic_write(stats_p, json.dumps(stats, indent=1).encode("utf-8"))
        lines = [f"- {m} | {typ}: {c['pass']} pass / {c['fail']} fail"
                 for m, by in sorted(stats.items()) for typ, c in sorted(by.items())]
        memory.add(ctx, "Worker model results by task type", "\n".join(lines[-20:]), "tools-models",
                   pinned=False, mid="model-stats", source="auto")
        if not passed:
            known = []
            try:
                known = [l for l in memory.get(ctx, "task-failures")["body"].splitlines() if l.startswith("- ")]
            except AKError:
                pass
            known.append(f"- {time.strftime('%Y-%m-%d')} {t.get('type')} via {t['model']}: {why[:140]}")
            memory.add(ctx, "Recent task failure reasons", "\n".join(known[-8:]), "lessons", pinned=False,
                       mid="task-failures", source="auto")
    # C-23 rule 4: this auto-written record is English; prefer the English summary (the original is untouched
    # in the task record itself), and fall back to the user's first line when no summary exists.
    goal_src = str(t.get("goal_summary_en") or t.get("goal_original") or t.get("goal") or "")
    goal_line = " ".join(goal_src.splitlines()[0].split())[:60] if goal_src else ""
    body = [f"task: {t.get('type', 'other')} via {t.get('backend', 'builtin')}/{t['model']}",
            f"verdict: {t.get('verdict') or t.get('status')}",
            f"rounds: {t.get('rounds', 0)} tokens: {t.get('tokens', 0)}"]
    changed = rep.get("changed") or []
    body.append("changed:" if changed else "changed: (none)")
    body.extend(changed[:10])
    if not passed:
        body.append(f"pitfall: {why[:200]}")
        if t.get("stopped"):
            body.append(f"stopped: {str(t['stopped'])[:120]}")
    memory.add(ctx, f"Outcome {t['id']}: {goal_line}", "\n".join(body)[:800],
               "project-info" if passed else "lessons", pinned=False, mid=f"outcome-{t['id']}",
               source="auto", provisional=not accepted, task=t["id"])
    update(root, t["id"], learned=True)


# ---------------------------------------------------------------- CLI views


def compact_status(root: Path, t: dict) -> dict:
    s = {"id": t["id"], "status": t["status"]}
    if "goal_original" in t:  # C-23: report whether an English summary exists, never its text
        s["summary"] = "ok" if t.get("goal_summary_en") else "missing"
    if t.get("budget"):
        s["budget"] = t["budget"]
    if t["status"] == "queued":
        s["pos"] = queue_pos(root, t["id"])
    if t.get("verdict"):
        s["verdict"] = t["verdict"]
    if t.get("stopped"):
        s["stopped"] = t["stopped"]
    if t.get("effort"):
        s["effort"] = t["effort"]
    if isinstance(t.get("route"), dict) and t["route"].get("tier"):  # routing tier, as `task create` reports it
        s["route"] = t["route"]["tier"]
    s["rounds"] = t.get("rounds", 0)
    if t.get("max_rounds"):
        prior_rounds = int((t.get("prior") or {}).get("rounds") or 0)
        s["max_rounds"] = int(t["max_rounds"])
        s["segment_rounds"] = max(0, int(t.get("rounds") or 0) - prior_rounds)
    s["tok"] = t.get("tokens", 0)
    if t.get("usd"):
        s["usd"] = round(t["usd"], 4)
    if t.get("handoffs"):
        s["handoffs"] = t["handoffs"]
    if t.get("question"):
        s["waiting"] = True
        s["question"] = t["question"]["question"][:120]
    if t.get("mcp_grants"):
        s["mcp_grants"] = [str(g.get("server")) for g in t["mcp_grants"] if isinstance(g, dict)]
    if t.get("script_grants"):
        s["script_grants"] = [str(g.get("script")) for g in t["script_grants"] if isinstance(g, dict)]
    if t.get("mcp_applications"):
        s["mcp_applications"] = [{"server": a.get("server"), "outcome": a.get("outcome")}
                                 for a in t["mcp_applications"][-3:] if isinstance(a, dict)]
    start = t.get("started") or t.get("created")
    end = t.get("ended") or time.time()
    if start:
        s["s"] = int(end - start)
    if t["status"] not in TERMINAL and t.get("updated"):
        s["idle_s"] = max(0, int(time.time() - float(t["updated"])))
    if t["status"] == "paused":
        paused_at = t.get("ended") or t.get("updated") or t.get("created") or time.time()
        s["paused_s"] = max(0, int(time.time() - float(paused_at)))
    if t.get("error_code") and t["status"] in TERMINAL:
        s["code"] = t["error_code"]
        s["at"] = f"{t.get('component') or 'task'}#{t.get('last_step', t.get('rounds', 0))}"
        s["log"] = f"agentkit logs {t['id']} --errors"
    if t["status"] in TERMINAL and t.get("reason") and t.get("worker_status") != "submitted":
        s["why"] = str(t["reason"])[:70]
    while len(dumps(s)) > STATUS_CHARS - 80 and "why" in s and len(s["why"]) > 10:
        s["why"] = s["why"][: len(s["why"]) // 2]
    return s


def _usage_line(usage: dict) -> dict:
    """C-26 WP0: the compact form of ``report["usage"]`` — numbers only if they were measured."""
    if usage.get("source") != "gateway":
        return {"source": "unmeasured", "reason": str(usage.get("reason") or "not measured")[:120]}
    return {"source": "gateway", "requests": int(usage.get("requests") or 0),
            "prompt": int(usage.get("prompt_tokens") or 0),
            "completion": int(usage.get("completion_tokens") or 0),
            "cache_read": int(usage.get("cache_read_tokens") or 0),
            "cache_unknown": int(usage.get("cache_unknown_requests") or 0)}


def compact_report(rep: dict) -> tuple:
    """≤300 tokens. C-06 trims what the host already knows: the check command and log id of a
    passing check (its index is its identity), the constant env, the task branch (always
    agentkit/<id>) and the worker's claim when the verifier confirmed a pass.

    C-26 WP4: the seven-field completion report (``rep["handover"]``) is rendered here too.
    Every one of the seven keys is kept; when room runs out each is *trimmed* (shorter lists,
    clipped strings, then ``report.compact``'s second pass), never dropped. The raw text behind
    it is left out of the short view entirely -- ``report.json`` and ``agentkit logs`` hold it."""
    from . import report as R

    checks = []
    for c in rep.get("checks") or []:
        c = dict(c)
        if c.get("result") == "pass":
            c.pop("cmd", None)
            c.pop("log", None)
        checks.append(c)
    baseline = rep.get("baseline")
    if isinstance(baseline, dict):
        rep["baseline"] = {k: baseline[k] for k in ("required", "result") if k in baseline}
    base = {k: rep[k] for k in ("verdict", "changed", "suspicious", "cost", "baseline") if k in rep}
    base["checks"] = checks
    base = {k: base[k] for k in ("verdict", "checks", "baseline", "changed", "suspicious", "cost") if k in base}
    head = {k: rep[k] for k in ("task", "status", "stopped", "effort", "max_rounds", "segment_rounds", "sandbox", "sandbox_network", "receipt") if rep.get(k) is not None and rep.get(k) != ""}
    tail = {k: str(rep[k])[:80] for k in ("why",) if rep.get(k)}
    if rep.get("claim_untrusted") and rep.get("verdict") != "pass":
        tail["claim_untrusted"] = str(rep["claim_untrusted"])[:80]
    if rep.get("error"):
        tail["error"] = rep["error"]
    if rep.get("question"):
        tail["question"] = rep["question"]
    if rep.get("mcp_applications"):
        tail["mcp_applications"] = rep["mcp_applications"][-3:]
    if rep.get("script_grants"):
        head["script_grants"] = rep["script_grants"]
    if rep.get("script_calls"):
        tail["script_calls"] = rep["script_calls"][-3:]
    # C-26 WP0: one line of measured usage (or ``unmeasured``); absent when [usage] is off.
    if isinstance(rep.get("usage"), dict):
        tail["usage"] = _usage_line(rep["usage"])
    # C-26 WP4: the seven-field structure goes in a stable place before the budget is measured.
    # Its size is subtracted from the room the legacy base gets; the seven keys are never evicted.
    structure = rep.get("handover")
    room = REPORT_CHARS - 200 - len(dumps(head)) - len(dumps(tail))
    if structure is not None:
        structure = R.fits(structure, max(0, room - len(dumps(base))), size=lambda d: len(dumps(d)) + 1)
        room -= len(dumps(structure)) + 1
    comp, trunc = V._compact(base, max(80, room))
    out = {**head, **comp, **tail}
    if structure is not None:
        out["handover"] = structure
    return out, trunc


def report_view(ctx: Ctx, tid: str) -> tuple:
    root = ctx.root
    config_bad = bool(config_error(load_config(root)))
    t = load(root, tid)
    rp = tpath(root, tid) / "report.json"
    if not rp.exists():
        if t["status"] not in TERMINAL:
            return {"task": tid, "status": t["status"], "verdict": None, "hint": "not finished yet",
                    "_next": ctx.next_cmd("task", "wait", tid, "--timeout", "600")}, False
        if config_bad:
            return {"task": tid, "status": t["status"], "verdict": None,
                    "hint": "report unavailable until configuration is fixed: agentkit doctor"}, False
        verify_task(root, tid)  # interrupted / killed runs: verify lazily
        t = load(root, tid)
        if not t.get("verdict"):
            update(root, tid, verdict=json.loads(rp.read_text())["verdict"])
    rep = json.loads(rp.read_text())
    t = load(root, tid)
    # S5: rendering a report is a read; it never learns. Learning happens on accept only.
    rep["status"] = t["status"]
    out, trunc = compact_report(rep)
    nxt = (ctx.next_cmd("task", "resume", tid)
           if t["status"] in RESUMABLE and not t.get("cleaned") and t.get("stopped") == "turn_limit"
           else None)
    if not nxt and t.get("error_code") == "AK-SANDBOX-UNAVAILABLE":
        nxt = SANDBOX_RECOVERY
    if not nxt:
        # C-12: at most one cheap feedback hint, only when the run ended with a signal worth reporting.
        # It outranks the truncation read hint: a stuck run's next action is the feedback, not the raw report.
        from .diag import feedback_hint

        nxt = feedback_hint(root, tid, t=t, rep=rep)
    if not nxt:
        nxt = (ctx.next_cmd("read", ctx.rel(rp)) if trunc
               else ctx.next_cmd("task", "resume", tid) if t["status"] in RESUMABLE and not t.get("cleaned") else None)
    if nxt:
        out["_next"] = nxt
    return out, trunc


def task_diff(ctx: Ctx, tid: str, offset: int = 0) -> Result:
    t = load(ctx.root, tid)
    wt = ctx.root / t["worktree"]
    if not wt.exists():
        raise AKError("task worktree is gone", "it was cleaned", "agentkit task create ... to run again", code="AK-TASK-STATE")
    # P0-A: trusted form on a worker worktree (pinned git-dir; refuses a rewritten `.git`/commondir)
    argv, genv = git_invocation(wt, "diff", "--no-ext-diff", t["base"], "--")
    r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=120, env=genv)
    if r.returncode != 0:
        raise AKError("git diff failed", r.stderr[-300:], "agentkit doctor", code="AK-GIT")
    lines = r.stdout.splitlines()
    argv, genv = git_invocation(wt, "ls-files", "--others", "--exclude-standard", "-z")
    untracked = subprocess.run(argv, capture_output=True, timeout=60, env=genv).stdout.split(b"\0")
    for raw in untracked:
        if not raw:
            continue
        rel = os.fsdecode(raw)
        try:
            _src, real = V._inside_worktree(wt, rel)
        except AKError:
            continue
        if real.is_file():
            lines += [f"diff --git a/{rel} b/{rel}", "new file mode 100644", "--- /dev/null", f"+++ b/{rel}"]
            lines += ["+" + line for line in real.read_text(encoding="utf-8", errors="replace").splitlines()]
    sk = {"task": tid, "offset": offset, "diff": []}
    taken, trunc = fill_lines(lines[offset:], room_for(ctx, sk, reserve=220))
    sk["diff"] = taken
    nxt = ctx.next_cmd("task", "diff", tid, "--offset", str(offset + len(taken))) if trunc else None
    return Result(sk, trunc, nxt)


def steer(root: Path, tid: str, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        raise AKError("steer needs text", "", "agentkit task steer ID 'constraint'", code="AK-USAGE")
    with locked(root):
        t = load(root, tid)
        if t["status"] not in {"queued", "paused", "interrupted", "stopped", "running"}:
            raise AKError(f"task {tid} is {t['status']}", "steer is allowed before start, while paused, "
                          "or mid-run on a built-in worker", None, code="AK-TASK-STATE")
        t["goal"] = t["goal"] + "\nSTEER: " + text
        t.setdefault("steering", []).append(text)
        if t["status"] == "running" and str(t.get("backend") or "builtin") == "builtin":
            # One-pipeline mid-run steer (owner 2026-12-15): the running built-in worker polls
            # this queue and delivers each item as one append-only user message on its next turn
            # -- the same channel the zero-edit brake uses. External backends cannot take a
            # mid-run message; for them the goal edit above is all there is (unchanged behaviour).
            pending = list(t.get("midrun_steering") or [])
            if text not in pending:
                pending.append(text)
            t["midrun_steering"] = pending
        save(root, t)
    return {"id": tid, "status": t["status"], "steering": t["steering"][-3:]}


def _take_midrun_steering(root: Path, tid: str) -> list:
    """Pop the steers a manager queued for a RUNNING built-in worker. Called by the worker loop.

    The record is the channel: ``task steer`` on a running built-in appends under the task lock,
    and the worker takes them here between turns. Entries are removed as they are taken, so a
    steer is delivered exactly once. Never raises: a missing/locked record simply yields []."""
    try:
        with locked(root):
            t = load(root, tid)
            pending = [str(x) for x in (t.get("midrun_steering") or []) if str(x).strip()]
            if pending:
                t["midrun_steering"] = []
                save(root, t)
            return pending
    except Exception:  # noqa: BLE001 -- the steer channel must never break the worker loop
        return []


CORE_EDIT_CODE = "AK-WORKER-NO-CORE-EDIT"  # same code the builtin core-edit brake stops with
TURN_LIMIT_CODE = "AK-TURN-LIMIT"


class ExternalBrakeObserver:
    """Supervisor-side brake signals for an external-backend task (claude_code and friends).

    External backends cannot take a mid-run message and their loops (``agentkit/backends.py``)
    carry no brakes of their own, so the supervisor observes the worktree diff instead and
    records what the builtin loop would have done:

    - ``core_edit_observed`` once, at the first change to non-test source;
    - ``core_edit_brake`` at ``core_edit_steer`` rounds without a core edit, recorded with
      ``injected=False`` / ``midrun_steer_supported=False`` (record-only: nothing to inject
      into an external CLI session);
    - ``core_edit_stop`` at ``core_edit_stop`` (plus one ``test_edit_grace`` when only test
      files moved) only when a safe stop callback exists; otherwise the event carries
      ``stop_skipped=True`` so the record says the stop was not applied.
    """

    def __init__(self, root: Path, tid: str, wt: Path, cfg: dict, events: EventLog, *,
                 rounds, stop=None, goal: str = "", interval: float = 1.0,
                 max_rounds: Optional[int] = None, brake_steer_delivered: bool = False,
                 queue_steer=None):
        from .worker import CORE_EDIT_STEER, CORE_EDIT_STOP, TEST_EDIT_GRACE

        w = dict((cfg or {}).get("worker") or {})
        self.root, self.tid, self.wt, self.events = Path(root), tid, Path(wt), events
        self.rounds = rounds
        self.stop = stop
        self.queue_steer = queue_steer
        self.goal = goal
        self.max_rounds = int(max_rounds) if isinstance(max_rounds, int) and not isinstance(max_rounds, bool) and max_rounds >= 1 else None
        # Absent keys mean "the builtin loop's default", not "off" (see external_brake_observer).
        self.steer_at = int(w.get("core_edit_steer", CORE_EDIT_STEER) or 0)
        self.stop_at = int(w.get("core_edit_stop", CORE_EDIT_STOP) or 0)
        self.grace_rounds = int(w.get("test_edit_grace", TEST_EDIT_GRACE) or 0)
        self.interval = interval
        self.base = int(rounds() or 0)
        self._last_rounds = None
        self._last_poll = 0.0
        self._core_seen = False
        self._steered = bool(brake_steer_delivered)
        self._stopped = False
        self._grace = 0
        self._grace_applied = False

    def _changed_files(self) -> list:
        """Changed + untracked worktree paths (simplest option: ``git status --porcelain``)."""
        try:
            argv, genv = git_invocation(self.wt, "status", "--porcelain", "-z", "--untracked-files=all")
            r = _run_git(argv, genv, raw=True)  # P0-A: trusted form / refusal on a redirected git link
        except (OSError, subprocess.SubprocessError, AKError):
            return []
        if r.returncode != 0:
            return []
        out, skip_next = [], False
        for raw in r.stdout.split(b"\0"):
            if not raw:
                continue
            entry = os.fsdecode(raw)
            if skip_next:  # the old path of a rename/copy entry
                skip_next = False
                continue
            if len(entry) < 4:
                continue
            status, path = entry[:2], entry[3:]
            if "R" in status or "C" in status:
                skip_next = True
            if path.startswith(".agentkit/"):
                continue
            out.append(path)
        return sorted(set(out))

    def poll(self) -> None:
        """One observation tick. Cheap when neither the round nor the interval advanced."""
        now = time.monotonic()
        r = int(self.rounds() or 0)
        if r == self._last_rounds and now - self._last_poll < self.interval:
            return
        self._last_rounds, self._last_poll = r, now
        n = max(r - self.base, 0)
        if self.max_rounds and n >= self.max_rounds and not self._stopped:
            self._stopped = True
            skipped = self.stop is None
            self.events.emit("turn_limit", step=r, component="supervisor",
                             error_code=TURN_LIMIT_CODE, rounds=n, max_rounds=self.max_rounds,
                             stop_skipped=skipped)
            if not skipped:
                self.stop("turn_limit")
            return
        from .worker import is_core_target, is_test_path

        files = self._changed_files()
        core = [p for p in files if is_core_target(p, self.goal)]
        if core and not self._core_seen:
            self._core_seen = True
            self._steered = False  # a new brake episode after real progress can steer again
            self.events.emit("core_edit_observed", step=r, component="supervisor",
                             path=core[0], files=len(files), why="first non-test change")
            return
        if self._core_seen:
            return
        n = max(r - self.base, 0)
        if (not self._grace_applied and self.grace_rounds
                and any(is_test_path(p) for p in files)):
            self._grace_applied = True
            self._grace = self.grace_rounds
        threshold = self.stop_at + self._grace if self.stop_at else 0
        if threshold and n >= threshold and not self._stopped:
            self._stopped = True
            skipped = self.stop is None
            self.events.emit("core_edit_stop", step=r, component="supervisor",
                             error_code=CORE_EDIT_CODE, rounds=n, limit=self.stop_at,
                             grace=self._grace, stop_skipped=skipped)
            if not skipped:
                self.stop("no_core_edit")
            return
        if self.steer_at and not self._steered and n >= self.steer_at:
            self._steered = True
            # An external CLI cannot take a mid-run message, but a steer that lives only in
            # the event log changes nothing. When the manager supplies a queue channel the
            # steer is persisted on the task and reaches the next segment. No capability is
            # granted: this is the same goal/steering append a manager `task steer` makes.
            queued = False
            if self.queue_steer is not None:
                try:
                    from .worker import CORE_EDIT_BRAKE_TEXT

                    self.queue_steer(CORE_EDIT_BRAKE_TEXT.format(n=n))
                    queued = True
                except Exception:  # noqa: BLE001 -- a steer channel must never break the observer
                    queued = False
            self.events.emit("core_edit_brake", step=r, component="supervisor", rounds=n,
                             limit=self.steer_at, injected=False,
                             midrun_steer_supported=False, record_only=not queued,
                             queued_for_next_segment=queued)


def external_brake_observer(root: Path, tid: str, wt: Path, cfg: dict, *, backend: str,
                            events: EventLog, rounds, stop=None, goal: str = "",
                            max_rounds: Optional[int] = None, brake_steer_delivered: bool = False,
                            queue_steer=None):
    """The observer for an external backend, or None (builtin loop brakes itself; 0 = off).

    A config that never mentions ``[worker] core_edit_steer/core_edit_stop`` means "use the
    defaults", exactly as the builtin loop reads them; treating the absent keys as 0 silently
    disabled the observer for every real dispatch (0.3.33, task tcef62b: zero brake events).
    An explicit ``0`` still turns that brake off.
    """
    if backend == "builtin":
        return None
    from .worker import CORE_EDIT_STEER, CORE_EDIT_STOP

    w = dict((cfg or {}).get("worker") or {})
    if not int(w.get("core_edit_steer", CORE_EDIT_STEER) or 0) \
            and not int(w.get("core_edit_stop", CORE_EDIT_STOP) or 0) \
            and not max_rounds:
        return None
    return ExternalBrakeObserver(root, tid, wt, cfg, events, rounds=rounds, stop=stop, goal=goal,
                                 max_rounds=max_rounds, brake_steer_delivered=brake_steer_delivered,
                                 queue_steer=queue_steer)


def _approve_mcp_request(t: dict, question: dict, text: str, cfg: dict) -> dict:
    """Apply a worker's mid-task MCP application: approval appends a grant, denial leaves the
    record untouched. Both outcomes are kept as an audit trail on the task record."""
    server = str(question.get("server") or "")
    tools = [str(x)[:80] for x in question.get("tools") or ["*"]] or ["*"]
    approved = (text or "").strip().lower().startswith(("approve", "approved", "yes", "allow", "ok"))
    problem = ""
    if approved and server:
        if server not in mcp_servers(cfg):
            problem = f"MCP server {server!r} is not in the project registry"
        if not problem:
            t.setdefault("mcp_grants", []).append(
                {"server": server, "tools": tools, "granted_by": "approval", "granted_at": time.time()})
    entry = {"server": server, "tools": tools, "reason": str(question.get("reason") or "")[:200],
             "outcome": "approved" if approved and not problem and server else "denied",
             "at": time.time()}
    if problem:
        entry["why"] = problem
    t.setdefault("mcp_applications", []).append(entry)
    return entry


def answer(ctx: Ctx, tid: str, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        raise AKError("answer needs text", "", f"agentkit task answer {tid} 'answer'", code="AK-USAGE")
    with locked(ctx.root):
        t = load(ctx.root, tid)
        if not t.get("question"):
            raise AKError(f"task {tid} is not waiting for an answer", "no pending worker question", None, code="AK-TASK-STATE")
        t["goal"] = t["goal"] + "\nANSWER: " + text
        t.setdefault("answers", []).append({"question": t["question"], "answer": text, "at": time.time()})
        if t["question"].get("kind") == "mcp_request":
            _approve_mcp_request(t, t["question"], text, ctx.config)
        t.pop("question", None)
        t.pop("waiting", None)
        save(ctx.root, t)
    a = SimpleNamespace(ids=[tid], model=None, budget_tokens=None, budget_usd=None, budget_minutes=None)
    return resume(ctx, a)


def _land_task_changes(root: Path, t: dict) -> Optional[str]:
    """Commit a verified task's working-tree changes onto its task branch (issue #14).

    Workers leave their changes uncommitted in the worktree, so the branch that
    accept tells the supervisor to merge carries nothing and the documented
    merge is a no-op. Called from decide() only after a pass verdict, when
    verify has already consumed the working-tree diff, so committing cannot
    disturb verification. Lands exactly the change set verify computes
    (gitignore-respecting, .agentkit state excluded). Returns the new commit
    sha, or None when there is nothing to land: no git task, worktree gone,
    the worker already committed, or the tree is clean.
    """
    wt_rel, branch, base = t.get("worktree"), t.get("branch"), t.get("base")
    if not wt_rel or not branch or not base:
        return None
    wt = root / wt_rel
    if not wt.is_dir():
        return None
    head = trusted_git(root, wt, "rev-parse", "HEAD", check=False).strip()
    base_sha = trusted_git(root, wt, "rev-parse", str(base), check=False).strip()
    if not head or not base_sha or head != base_sha:
        return None
    changes = V._git_changes(wt, base_sha, V._declared_links(root), root)
    if not changes:
        return None
    paths = sorted(changes)
    present = [p for p in paths if (wt / p).exists() or (wt / p).is_symlink()]
    missing = [p for p in paths if p not in present]
    if present:
        trusted_git(root, wt, "add", "-A", "--", *present)
    if missing:
        # Deleted paths: `git add -A -- <path>` fatals with 'pathspec did not
        # match' when the worker already staged the deletion (git rm); staging
        # the deletion via rm --cached covers both staged and unstaged cases.
        trusted_git(root, wt, "rm", "-q", "--cached", "--ignore-unmatch", "--", *missing)
    goal = " ".join(str(t.get("goal_original") or t.get("goal") or "").split())[:72].rstrip(": ")
    trusted_git(root, wt, "-c", "user.name=agentkit", "-c", "user.email=agentkit@localhost",
                "commit", "-q", "-m", f"agentkit task {t['id']}: {goal}" if goal else f"agentkit task {t['id']}")
    return trusted_git(root, wt, "rev-parse", "HEAD", check=False).strip() or None


def _task_receipt(root: Path, t: dict) -> Optional[dict]:
    """The evidence receipt for a task, or None when none can be found.

    Prefers the reference on the task record (an id under .agentkit/evidence or a
    path), then falls back to the receipt copy the verifier wrote next to the task.
    """
    ref = t.get("receipt")
    paths: list[Path] = []
    if isinstance(ref, dict):
        if ref.get("path"):
            paths.append(Path(ref["path"]))
        if ref.get("id"):
            paths.append(root / ".agentkit" / "evidence" / f"{ref['id']}.json")
    elif isinstance(ref, str):
        p = Path(ref)
        paths.append(p if p.suffix == ".json" else root / ".agentkit" / "evidence" / f"{ref}.json")
    paths.append(tpath(root, t["id"]) / "receipt.json")
    for p in paths:
        if not p.is_absolute():
            p = root / p
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _suspicious_flag_names(value) -> set:
    """Normalise a report/receipt ``suspicious`` list to the flag names it carries."""
    names = set()
    for row in value or []:
        name = row.get("flag") if isinstance(row, dict) else row
        if name:
            names.add(str(name))
    return names


def decide(root: Path, tid: str, accept: bool, reason: str = "", force: bool = False,
           actor: str = "") -> dict:
    """The manager's decision, routed through the task state machine.

    ``actor`` is required: a missing seat is an error, never an implicit human. ``system``
    may accept only a verified ``pass``; ``human`` may force-accept a flagged record when
    every check in the receipt passed; ``plan`` may cross that same edge ONLY for a
    confirm-only integration (``needs_review`` + exactly ``no_diff`` + every check passed).
    No flag widens those rules. A process carrying ``AGENTKIT_WORKER_TASK`` is worker context
    and may never decide anything.
    """
    if actor not in SM.ACTORS:
        raise AKError("decide needs an explicit actor",
                      f"pass one of {', '.join(SM.ACTORS)}; the old implicit human default is gone",
                      "agentkit task accept ID / agentkit task reject ID",
                      data={"actor": actor}, code="AK-TASK-STATE")
    # State events keep the real seat (``plan`` logs as plan). Trust moves use the nearest
    # provenance actor: a plan confirmation is a system-side promotion, never a human one.
    trust_actor = "system" if actor == "plan" else actor
    worker = os.environ.get(WORKER_TASK_ENV)
    if worker:
        # P0-B: a worker process (any backend) may not decide its own task, whatever actor
        # it claims. Manager/group-scheduler processes never carry the marker.
        raise AKError(f"task {tid} cannot be accepted or rejected from a worker process",
                      "workers cannot accept or reject their own task; ask the manager/human to run "
                      "agentkit task accept/reject (a same-uid worker could unset "
                      f"{WORKER_TASK_ENV}; this is a deliberate-act barrier, not cryptographic isolation)",
                      None, code="AK-SELF-ACCEPT")
    with locked(root):
        t = load(root, tid)
        # HMAC isolation: the task record carries only manager-derived MACs. A worker that
        # reads the record cannot change actor/decision or forge a new MAC; the secret lives
        # in the manager home and is masked from the worker sandbox. Enrollment is one-time
        # so pre-HMAC tasks stay decidable; a present-but-wrong MAC fails closed.
        from . import acceptance as ACC
        if ACC.enroll(root, t):
            save(root, t)
        if not ACC.verify(root, t, actor, accept):
            raise AKError(f"task {tid} acceptance credential is invalid",
                          "the decision MAC does not match the manager HMAC key; knowing the task "
                          "record is not enough to accept or reject",
                          "re-create the task if its acceptance record was tampered with",
                          data={"actor": actor, "decision": "accept" if accept else "reject"},
                          code="AK-ACCEPT-SECRET")
        landed = None
        verified = SM.verified_state(t)
        if accept:
            if verified == SM.NEEDS_REVIEW:
                # Structure first: only a human may accept a flagged record. A system caller
                # (the group scheduler, a plan slice) is refused here even if it asks.
                SM.check(SM.NEEDS_REVIEW, SM.ACCEPTED, actor)
                if not force:
                    raise AKError(f"task {tid} is not verified pass",
                                  "only a clean pass can be accepted; a needs_review record needs "
                                  "an explicit human accept (agentkit task accept ID --force)",
                                  None, code="AK-TASK-STATE")
                receipt = _task_receipt(root, t)
                checks = (receipt or {}).get("checks")
                checks = checks if isinstance(checks, list) and checks else None
                if not checks or any(not isinstance(c, dict) or c.get("result") != "pass" for c in checks):
                    raise AKError(f"task {tid} is not verified pass",
                                  "only a clean pass, or needs_review with every check passing, can be accepted",
                                  None, code="AK-TASK-STATE")
                flags = t.get("suspicious")
                if flags is None and receipt is not None:
                    flags = receipt.get("suspicious")
                if actor == "plan" and _suspicious_flag_names(flags) != {"no_diff"}:
                    # A plan runner is not a human. Its narrow edge is only the manager-class
                    # confirmation of an integration slice that produced no diff; any other
                    # suspicious flag is a human decision.
                    raise AKError(f"task {tid} needs a human accept",
                                  "plan may confirm only no_diff integration slices whose checks all pass",
                                  "agentkit task accept ID --force",
                                  data={"flags": sorted(_suspicious_flag_names(flags))},
                                  code="AK-TASK-STATE")
                t["suspicious_override"] = {"forced": True, "flags": flags or []}
            elif verified == SM.PASSED:
                SM.check(SM.PASSED, SM.ACCEPTED, actor)
            else:
                raise AKError(f"task {tid} is not verified pass", "only a clean pass can be accepted",
                              None, code="AK-TASK-STATE")
            SM.transition(t, SM.ACCEPTED, actor, frm=verified, reason=reason or "manager accept")
            landed = _land_task_changes(root, t)
            t.update(accepted=True, accepted_at=time.time())
            if landed:
                t["landed_commit"] = landed
        else:
            SM.transition(t, SM.REJECTED, actor, frm=SM.derive_state(t),
                          reason=reason or "rejected by supervisor")
            t.update(rejected=True, rejected_at=time.time(),
                     rejection_reason=(reason or "rejected by supervisor")[:500])
        save(root, t)
    # Step 3: record any AGENTS.md / CLAUDE.md the accepted task wrote BEFORE learn() runs its
    # single promote, so the same acceptance promotes those instruction records too.
    if accept:
        try:
            _record_instruction_provenance(root, Ctx(root=root, cwd=root), t,
                                           _task_report(root, t), actor=trust_actor)
        except Exception:  # noqa: BLE001 -- provenance must never break an accept
            pass
    # S5: acceptance is the only gate that learns; rejection removes provisional auto entries.
    # Outside the task lock: learn() takes the same lock internally for its own updates.
    try:
        learn(root, t, accepted=bool(accept), actor=trust_actor)
    except Exception:
        pass
    out = {"id": tid, "accepted": bool(t.get("accepted")), "rejected": bool(t.get("rejected")),
           "verdict": t.get("verdict"), "merged": False, "committed": landed[:12] if landed else None,
           "next": f"review task diff {tid}, then merge agentkit/{t['branch'].split('/', 1)[-1]} yourself"}
    rv = t.get("reviewer")
    if rv and rv in {t.get("backend"), t.get("model")}:
        out["warnings"] = [f"reviewer '{rv}' is the same as the worker; self-review is a known false-pass risk"]
    return out


def _ids(root: Path, ids: list) -> list:
    return [load(root, i)["id"] for i in ids]


# ---------------------------------------------------------------- zero-change self-exit guard

ZERO_CHANGE_EVENT = "zero_change_resume"


def zero_change_guard(root: Path, tid: str, rep: dict, *, cfg: Optional[dict] = None,
                      final_fields: Optional[dict] = None) -> Optional[dict]:
    """Resume ONCE a task that ended with no file changes and a failing check.

    Evidence (task t9ec52f, 2026-12-15): a worker explored for 59 rounds and exited with zero
    edits; the verdict was honestly ``fail``, but the mid-run zero-edit brake cannot stop a
    worker that simply returns. This is the structural brake at the terminal boundary: the
    first unchanged failed run is requeued with a steering brief (``SV.ZERO_CHANGE_STEER``)
    and one visible ``zero_change_resume`` task event; the cap (``[tasks]
    zero_change_resumes``, default 1) is a counted field, never a loop. A passing zero-change
    run is untouched, and needs_review/accept paths never call this.

    ``final_fields`` is the runner's terminal field set (worker_status, reason, counters...).
    When given, the decision is made and the requeue persisted under one lock, so the terminal
    state is never written first: a `task wait` observer can never see the fail that is about
    to be requeued. Returns the event payload when a resume was queued, else None.
    """
    t = load(root, tid)
    changed = bool(rep.get("changed"))
    verdict = str(rep.get("verdict") or t.get("verdict") or "")
    if str(t.get("stopped") or "") == "budget":
        return None  # an exhausted budget is the manager's decision, not a zero-edit accident
    # Only a run that ended on its OWN terms is the evidence shape this guard was built for.
    # A brake/cancel (`stopped`) or a worker-side error (invalid key, malformed calls, crash)
    # already decided the outcome; a steering brief cannot fix any of them, and retrying them
    # would duplicate the auto-retry handoff (which owns stop-driven retries). AK-VERIFY-FAIL
    # is the verifier's own code for the unchanged tree, not a worker error.
    ended = {**t, **(final_fields or {})}
    end_code = str(ended.get("error_code") or "")
    if str(ended.get("stopped") or "") or (end_code and end_code != "AK-VERIFY-FAIL"):
        return None
    # Only a write worker is expected to edit; an explore/review/readonly helper exiting with
    # no diff is its normal result (the zero-edit brake uses the same role gate).
    if str(t.get("dispatch_role") or "write") != "write":
        return None
    # A caller that owns the terminal write supplies its live field set; otherwise the verdict
    # already on the record is the state being requeued (lazy/observer callers).
    terminal = dict(final_fields or {})
    settings = task_settings(cfg if cfg is not None else load_config(root))
    cap = int(settings.get("zero_change_resumes", 1))
    # The terminal state must be `failed` for this to be the evidence shape; when no fields are
    # given, trust the record's own derived state.
    if final_fields is None and SM.derive_state(t) != SM.FAILED:
        return None
    decision = SV.zero_change_decision(t, changed=changed, verdict=verdict, cap=cap)
    if decision.get("action") != "resume":
        return None
    with locked(root):
        t = load(root, tid)
        # Re-decide under the lock: another observer must not double-resume the same run.
        if final_fields is None and SM.derive_state(t) != SM.FAILED:
            return None
        decision = SV.zero_change_decision(t, changed=changed, verdict=verdict, cap=cap)
        if decision.get("action") != "resume":
            return None
        SV.record_zero_change_resume(t, decision)
        steer_text = str(decision["steer"])
        d = tpath(root, tid)
        wt = root / t["worktree"]
        # Same segment-boundary hook a manual resume runs, and it must read report.json --
        # so build the retry snapshot BEFORE the report is removed below.
        try:
            from . import resumepack

            if wt.exists():
                resumepack.retry_snapshot({**t, "resumed_from": verdict}, wt, d,
                                          int(settings["snapshot_tokens"]))
        except Exception:  # noqa: BLE001 -- a snapshot must never block the guard
            pass
        t.update(terminal)  # the finished run's fields (worker_status, counters, reason...)
        t["goal"] = str(t.get("goal") or "") + "\nSTEER: " + steer_text
        t.setdefault("steering", []).append(steer_text)
        t["auto_resumed_at"] = time.time()
        prior = {"tokens_in": t.get("tokens_in", t.get("tokens", 0)), "tokens_out": t.get("tokens_out", 0),
                 "usd": t.get("usd", 0.0), "rounds": t.get("rounds", 0), "worker_s": t.get("worker_s", 0),
                 "credits": t.get("credits", 0.0), "round_details": t.get("round_details") or []}
        # The record is still in the machine's `verifying` state (the runner wrote the terminal
        # fields directly without a transition); record the refused run first so the requeue is
        # a legal failed -> queued edge instead of a refused verifying -> queued write.
        _enter(t, SM.FAILED, reason="zero-change failed run")
        _enter(t, SM.QUEUED, reason="zero-change auto-resume: the run changed no file and its check failed")
        for k in ("verdict", "ended", "error_code", "component", "stopped", "claim", "worker_status", "pid",
                  "started", "stopped_at", "stop_requested_at", "last_step"):
            t.pop(k, None)
        t.update(status="queued", reason=None, prior=prior, resumed_from=verdict,
                 resumes=int(t.get("resumes") or 0) + 1)
        # The finished run closed its credential binding; a resume rebinds before it can dispatch
        # (resume() does the same). Without this the queued task fails as AK-CONFIG.
        try:
            gcfg = cfg if cfg is not None else load_config(root)
            gbackend = str(t.get("backend") or "builtin")
            gmodel = str(t.get("model") or "")
            # Only a manager-side caller (with the credential environment present) may rebind.
            # Inside the worker process the key env is scrubbed, so binding here would compute
            # "no descriptor" and wipe the still-active binding the next dispatch needs.
            if _credential_descriptor(gcfg, gbackend, gmodel, root):
                t.update(_bind_task_credential(t, gcfg, gbackend, gmodel, root,
                                               str(t.get("backend_session") or "")))
        except Exception:  # noqa: BLE001 -- a keyless setup has nothing to bind
            pass
        save(root, t)
        (d / "report.json").unlink(missing_ok=True)
    try:
        EventLog(root, tid, "task").emit(ZERO_CHANGE_EVENT, step=t.get("rounds"), component="supervisor",
                                         verdict=verdict, zero_change_resumes=decision["zero_change_resumes"])
    except Exception:  # noqa: BLE001 -- the event must never break the guard
        pass
    # A worker process cannot dispatch (its environment is scrubbed and it is already inside
    # the sandbox); the manager-side scheduler that is polling `task wait`/`status` picks the
    # requeued task up. Calling schedule() from here marked it AK-SANDBOX-UNAVAILABLE.
    if not os.environ.get(WORKER_TASK_ENV):
        try:
            schedule(root)
        except Exception:
            pass
    return {"id": tid, "event": ZERO_CHANGE_EVENT, "verdict": verdict,
            "zero_change_resumes": decision["zero_change_resumes"]}


# ---------------------------------------------------------------- external stall supervisor (fix C part 2b, #34)

SUPERVISOR_CHECK_SECONDS = 30.0  # at most one supervisor check per task per 30 s
DEFAULT_PER_ROUND_COST = 30.0  # seconds; only used before a segment has any measured round


def _supervisor_kill(pid) -> None:
    """Kill a segment's whole process group (the same pattern ``recover`` uses)."""
    try:
        os.killpg(int(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _snapshot_dict(snap) -> dict:
    return {"transcript_bytes": snap.transcript_bytes, "transcript_mtime": snap.transcript_mtime,
            "diff_fingerprint": snap.diff_fingerprint}


def _snapshot_from(record):
    if not isinstance(record, dict):
        return None
    try:
        return SV.Snapshot(int(record["transcript_bytes"]), float(record["transcript_mtime"]),
                           str(record["diff_fingerprint"]))
    except (KeyError, TypeError, ValueError):
        return None


def supervise_one(root: Path, task: dict, now, *, kill=None, resume_fn=None) -> Optional[dict]:
    """Decide from outside whether one running segment is stalled (issue #34).

    Growth-only signals (transcript bytes/mtime + worktree diff fingerprint) from
    ``agentkit.supervisor``; process liveness is never treated as progress. On a
    confirmed stall at 2x the expected segment time: kill the process group, let
    ``recover`` mark the task interrupted, then either resume it (up to
    ``MAX_SUPERVISOR_RESUMES``) or fail it with the stall evidence bundle.
    ``kill`` and ``resume_fn`` are injectable so tests need no processes.
    """
    S = SV

    if not task or task.get("status") != "running" or not task.get("id"):
        return None
    cfg = load_config(root)
    wcfg = cfg.get("worker") or {}
    enabled = wcfg.get("supervisor_enabled", True)
    if enabled is False or (isinstance(enabled, str) and enabled.strip().lower() == "false"):
        return None
    tid = task["id"]
    try:
        now = float(now)
    except (TypeError, ValueError):
        return None
    last_check = task.get("supervisor_last_check")
    try:
        if last_check is not None and now - float(last_check) < SUPERVISOR_CHECK_SECONDS:
            return None
    except (TypeError, ValueError):
        pass
    d = tpath(root, tid)
    current = S.snapshot(d / "transcript.jsonl", root / task["worktree"])
    previous = _snapshot_from(task.get("supervisor_snapshot"))
    fields = {"supervisor_last_check": now, "supervisor_snapshot": _snapshot_dict(current)}
    try:
        last_growth = float(task.get("supervisor_last_growth") or task.get("started") or now)
    except (TypeError, ValueError):
        last_growth = now
    if task.get("supervisor_last_growth") is None:
        fields["supervisor_last_growth"] = last_growth
    if S.advanced(previous, current):
        last_growth = now
        fields["supervisor_last_growth"] = now
        growth_times = list(task.get("supervisor_growth_times") or [])
        growth_times.append(now)
        fields["supervisor_growth_times"] = growth_times[-10:]
    try:
        rounds = int(task.get("rounds") or 0)
    except (TypeError, ValueError):
        rounds = 0
    try:
        started = float(task.get("started") or now)
    except (TypeError, ValueError):
        started = now
    elapsed = max(0.0, now - started)
    per_round = elapsed / rounds if rounds > 0 and elapsed > 0 else DEFAULT_PER_ROUND_COST
    backend = task.get("backend", "builtin")
    task_size = max(1, len(str(task.get("goal_original") or task.get("goal") or "")) + len(str(task.get("goal_summary_en") or "")))
    # No round cap any more: the stall baseline is the estimated rounds needed, not a segment cap.
    baseline = S.expected_seconds(task_size, task_size, per_round)
    try:
        backoff_until = float(task["backoff_until"]) if task.get("backoff_until") is not None else None
    except (TypeError, ValueError):
        backoff_until = None
    verdict = S.check(now, last_growth, baseline, backoff_until)
    fields["supervisor_verdict"] = verdict
    if verdict != "stalled":
        update(root, tid, **fields)
        return {"id": tid, "verdict": verdict, "action": "none"}
    pid = task.get("pid")
    if not pid:
        update(root, tid, **fields)
        return {"id": tid, "verdict": verdict, "action": "no-pid"}
    killer = kill or _supervisor_kill
    killer(pid)
    try:
        recover(root)
    except Exception:
        pass
    fresh = load(root, tid)
    if fresh.get("status") in ACTIVE:
        # the kill did not take effect; do not count it as a stall action
        fresh.update(fields)
        save(root, fresh)
        return {"id": tid, "verdict": verdict, "action": "kill-failed"}
    evidence = S.stall_evidence(now=now, last_growth_time=last_growth, baseline=baseline, current=current,
                                growth_times=task.get("supervisor_growth_times") or (),
                                log_path=d / "worker.log")
    decision = S.resume_decision(fresh, evidence)
    if decision.get("action") == "resume":
        S.record_resume(fresh, decision)
        fresh.update(fields)
        fresh["supervisor_last_growth"] = now  # the resumed segment starts its own clock
        save(root, fresh)
        runner = resume_fn or resume
        args = SimpleNamespace(ids=[tid], model=None, backend=None, budget_tokens=None,
                               budget_usd=None, budget_minutes=None)
        try:
            runner(Ctx(root=root, cwd=root, config=load_config(root)), args)
        except Exception:
            pass  # interrupted is recoverable by hand; never break the wait loop
        return {"id": tid, "verdict": verdict, "action": "resume",
                "supervisor_resumes": S.supervisor_resumes(fresh)}
    fresh.update(fields)
    _enter(fresh, SM.FAILED, reason="stalled (supervisor resume cap reached)")
    fresh.update(status="failed", ended=now, error_code="AK-STALL", component="supervisor",
                 reason=(f"stalled: no growth for {round(now - last_growth)}s "
                         f"(baseline {round(baseline)}s, supervisor resume cap reached)"),
                 stall_evidence=evidence)
    save(root, fresh)
    try:
        EventLog(root, tid, "task").emit("stalled", step=fresh.get("rounds"), component="supervisor",
                                         error_code="AK-STALL", action="fail")
    except Exception:
        pass
    return {"id": tid, "verdict": verdict, "action": "fail", "evidence": evidence}


def cmd_task(ctx: Ctx, a) -> Result:
    root = ctx.root
    sub = a.task_cmd
    config_bad = bool(config_error(ctx.config))
    if sub == "create":
        out = create(ctx, a)
        nxt = ctx.next_cmd("task", "report" if out.get("status") in TERMINAL else "wait", out["id"],
                           *([] if out.get("status") in TERMINAL else ["--timeout", "600"]))
        return Result(out, False, nxt)
    if not (root / ".agentkit" / "tasks").exists() and sub != "create":
        if sub == "status" and not a.ids:
            return Result({"tasks": [], "hint": "no tasks yet: agentkit task create GOAL --check CMD"})
    if sub == "status":
        if not config_bad:
            schedule(root)
        if a.ids:
            ts = [compact_status(root, load(root, i)) for i in a.ids]
            return Result(ts[0] if len(ts) == 1 else {"tasks": ts}, budget_chars=STATUS_CHARS * max(1, len(ts)) if len(ts) > 1 else STATUS_CHARS)
        ts = all_tasks(root)[-8:]
        return Result({"tasks": [compact_status(root, t) for t in ts], "total": len(all_tasks(root))})
    if sub == "wait":
        if not a.ids:
            raise AKError("wait needs task ids", "", "agentkit task wait ID [ID..] --timeout 600")
        _ids(root, a.ids)
        deadline = time.monotonic() + float(a.timeout)
        while True:
            if not config_bad:
                schedule(root)
                for tid in a.ids:
                    try:
                        cur = load(root, tid)
                        if cur.get("status") == "running":
                            supervise_one(root, cur, time.time())
                    except Exception:
                        pass
            ts = [load(root, i) for i in a.ids]
            if all(t["status"] in TERMINAL for t in ts) or time.monotonic() >= deadline:
                break
            time.sleep(0.3)
        done = all(t["status"] in TERMINAL for t in ts)
        # S5: waiting is not accepting -- no learning here; decide(accept=True) owns it.
        if done and len(ts) == 1 and not getattr(a, "no_report", False):
            # C-06: one finished task -> the ≤300-token report inline, saving the host a `task report` round trip
            rep, trunc = report_view(ctx, ts[0]["id"])
            nxt = rep.pop("_next", None)
            return Result({"done": True, **rep}, trunc, nxt, budget_chars=REPORT_CHARS)
        data = {"done": done, "tasks": [compact_status(root, t) for t in ts]}
        nxt = ctx.next_cmd("task", "report", a.ids[0]) if done else ctx.next_cmd("task", "wait", *a.ids, "--timeout", str(int(float(a.timeout))))
        return Result(data, False, nxt)
    if sub == "report":
        if not a.ids:
            raise AKError("report needs a task id", "", "agentkit task report ID")
        if not config_bad:
            schedule(root)
        out, trunc = report_view(ctx, a.ids[0])
        nxt = out.pop("_next", None)
        if getattr(a, "details", False) and ((tpath(root, a.ids[0]) / "report.json").exists() or not config_bad):
            full = json.loads((tpath(root, a.ids[0]) / "report.json").read_text(encoding="utf-8"))
            return Result(full, False, None, budget_chars=REPORT_CHARS * 4)
        return Result(out, trunc, nxt, budget_chars=REPORT_CHARS)
    if sub == "resume":
        if getattr(a, "all_paused", False):
            if a.ids:
                raise AKError("--all-paused does not accept task ids", "pass either ids or --all-paused",
                              "agentkit task resume --all-paused", code="AK-USAGE")
            targets = [t["id"] for t in all_tasks(root) if t.get("status") == "paused"]
            if not targets:
                raise AKError("no paused tasks to resume", "nothing to do", "agentkit task status", code="AK-TASK-STATE")
            results = []
            for tid in targets:
                item = SimpleNamespace(ids=[tid], model=a.model, backend=a.backend,
                                       budget_tokens=a.budget_tokens, budget_usd=a.budget_usd,
                                       budget_minutes=a.budget_minutes)
                results.append(resume(ctx, item))
            return Result({"resumed": targets, "tasks": results})
        out = resume(ctx, a)
        return Result(out, False, ctx.next_cmd("task", "wait", out["id"], "--timeout", "600"))
    if sub == "handoff":
        out = resume(ctx, a, handoff=True)
        return Result(out, False, ctx.next_cmd("task", "wait", out["id"], "--timeout", "600"))
    if sub == "diff":
        return task_diff(ctx, a.id, a.offset)
    if sub == "steer":
        return Result(steer(root, a.id, a.text))
    if sub == "answer":
        out = answer(ctx, a.id, a.text)
        return Result(out, False, ctx.next_cmd("task", "wait", out["id"], "--timeout", "600"))
    if sub == "accept":
        return Result(decide(root, a.id, True, force=getattr(a, "force", False), actor="human"))
    if sub == "reject":
        return Result(decide(root, a.id, False, a.reason or "", actor="human"))
    if sub == "cancel":
        if not a.ids:
            raise AKError("cancel needs task ids", "", "agentkit task cancel ID")
        out = []
        for tid in a.ids:
            out.append(cancel(root, tid))
        schedule(root)
        return Result(out[0] if len(out) == 1 else {"tasks": out})
    if sub == "clean":
        targets = a.ids or ([t["id"] for t in all_tasks(root) if t["status"] in TERMINAL] if a.all else [])
        if not targets:
            raise AKError("nothing to clean", "give task ids or --all (finished tasks only)", "agentkit task clean --all")
        cleaned = []
        for tid in targets:
            t = load(root, tid)
            if t["status"] not in TERMINAL:
                raise AKError(f"task {tid} is {t['status']}", "only finished tasks can be cleaned", f"agentkit task cancel {tid}")
            wt = root / t["worktree"]
            subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(wt)], capture_output=True)
            subprocess.run(["git", "-C", str(root), "worktree", "prune"], capture_output=True)
            if not a.keep_branch:
                subprocess.run(["git", "-C", str(root), "branch", "-D", t["branch"]], capture_output=True)
            update(root, tid, cleaned=True)
            _set_sandbox_state(root, tid, "destroyed")
            cleaned.append(tid)
        return Result({"cleaned": cleaned, "branches_kept": bool(a.keep_branch)})
    raise AKError(f"unknown task subcommand '{sub}'", "use create|status|wait|report|resume|cancel|clean", "agentkit task --help")


def resume(ctx: Ctx, a, handoff: bool = False) -> dict:
    """Continue a paused/interrupted/stopped task, optionally switching model in place."""
    from . import models as M

    root = ctx.root
    command = "handoff" if handoff else "resume"
    try:
        from . import sandbox as S

        S.network_domains(ctx.config)
    except ValueError as e:
        raise AKError(str(e), "fix [sandbox] network allowlist", "agentkit doctor", code="AK-CONFIG")
    if not a.ids:
        raise AKError(f"{command} needs a task id", "", f"agentkit task {command} ID" + (" --model NAME" if handoff else ""))
    tid = a.ids[0]
    requested_model = getattr(a, "model", None)
    requested_backend = getattr(a, "backend", None)
    if handoff and not requested_model and not requested_backend:
        raise AKError("handoff needs --model or --backend", "choose another worker model or backend",
                      f"agentkit task handoff {tid} --backend codex|opencode|qoder|cursor|claude_code", code="AK-USAGE")
    with locked(root):
        recover(root)
        t = load(root, tid)
        if t["status"] not in RESUMABLE:
            raise AKError(f"task {tid} is {t['status']}", "only paused, interrupted or stopped tasks can be resumed",
                          "agentkit task create ... for a new attempt" if t["status"] in TERMINAL else f"agentkit task wait {tid}")
        if t.get("cleaned") or not (root / t["worktree"]).exists():
            raise AKError("task worktree is gone", "it was cleaned; nothing to resume", "agentkit task create ... to run again")
        if t.get("question"):
            raise AKError("task is waiting for a supervisor answer", str(t["question"].get("question", ""))[:200],
                          f"agentkit task answer {tid} 'answer'", code="AK-TASK-WAITING")
        old_model = t["model"]
        old_backend = t.get("backend", "builtin")
        target_backend = requested_backend or old_backend
        if target_backend not in ("builtin", "codex", "opencode", "qoder", "cursor", "claude_code"):
            raise AKError("unknown worker backend", "use builtin, codex, opencode, qoder, cursor or claude_code",
                          "agentkit task resume --help", code="AK-USAGE")
        spec = None
        if target_backend in ("codex", "opencode", "qoder", "cursor", "claude_code"):
            from . import backends as B
            from . import sandbox as S

            label = "Claude Code" if target_backend == "claude_code" else target_backend.capitalize()
            wcfg = getattr(B, f"{target_backend}_config")(ctx.config)
            if not getattr(B, f"{target_backend}_available")(ctx.config):
                raise AKError(f"{target_backend} executable not found",
                              f"set workers.{target_backend}.command or install {label} CLI",
                              "agentkit doctor", code="AK-MODEL-NONE")
            if not wcfg.get("allow_unsandboxed", False) and S.mode(ctx.config) != "policy" and (S.mode(ctx.config) == "off" or not S.available()):
                raise AKError(f"{target_backend} backend requires a working sandbox",
                              "install bubblewrap or set [sandbox] mode=policy/required",
                              "agentkit doctor", code="AK-TASK-STATE")
            model_name = requested_model or (old_model if old_backend == target_backend else wcfg.get("model") or "")
            if target_backend == "opencode" and model_name and (len(model_name.split("/", 1)) != 2 or
                                                                 not all(model_name.split("/", 1))):
                raise AKError("OpenCode model must use provider/model format", "for example openai/gpt-5.1",
                              f"agentkit task {command} {tid} --model provider/model", code="AK-USAGE")
            if target_backend == "cursor" and wcfg.get("transport", "cli") == "sdk" and not model_name:
                raise AKError("Cursor SDK requires an explicit model", "set workers.cursor.model or pass --model",
                              f"agentkit task {command} {tid} --model MODEL", code="AK-USAGE")
            _check_credential_policy(ctx.config, target_backend, wcfg, root, command, tid)
            tier = ""
            try:
                getattr(B, f"{target_backend}_prices")(ctx.config)
                if target_backend == "opencode":
                    B.opencode_usd_budget_known(ctx.config)
                elif target_backend == "qoder":
                    B.qoder_usd_budget_known(ctx.config)
                elif target_backend == "claude_code":
                    B.claude_code_usd_budget_known(ctx.config)
            except ValueError as e:
                raise AKError(str(e), f"fix [workers.{target_backend}]", "agentkit doctor", code="AK-CONFIG")
            key_env = str(wcfg.get("key_env") or ("CURSOR_API_KEY" if target_backend == "cursor" else ""))
            if key_env and not os.environ.get(key_env) and target_backend != "qoder":
                raise AKError(f"environment variable {key_env} is not set", f"{label} reads its key from it",
                              f"export {key_env}=...  then  agentkit task {command} {tid}", code="AK-MODEL-KEYENV")
        else:
            if old_backend in ("codex", "opencode", "qoder", "cursor", "claude_code") and not requested_model:
                raise AKError("switching to builtin needs --model", "choose a configured AgentKit model",
                              f"agentkit task {command} {tid} --model NAME", code="AK-USAGE")
            spec = M.pick(ctx.config, requested_model or old_model)
            model_name, tier = spec.name, spec.tier
            if spec.key_env and not os.environ.get(spec.key_env):
                raise AKError(f"environment variable {spec.key_env} is not set", f"model '{spec.name}' reads its key from it",
                              f"export {spec.key_env}=...  then  agentkit task {command} {tid}")
        if t.get("attachments") and (target_backend != "builtin" or not spec.vision):
            raise AKError("target model or backend does not support image attachments",
                          "resume with a builtin vision model or remove the attachment requirement",
                          f"agentkit task {command} {tid} --model VISION_MODEL", code="AK-MODEL-CAPABILITY")
        switched = target_backend != old_backend or model_name != old_model
        if handoff and not switched:
            raise AKError(f"task {tid} already uses model '{old_model}' on {old_backend}", "handoff requires a different model or backend",
                          f"agentkit task handoff {tid} --backend codex")
        if switched:
            handoff_limit = max_handoffs(ctx.config)
            if int(t.get("handoffs") or 0) >= handoff_limit:
                raise AKError(f"task {tid} reached max_handoffs={handoff_limit}", "resume with the current worker or create a new task",
                              f"agentkit task resume {tid}")
        requested_max_rounds = getattr(a, "max_rounds", None)
        if requested_max_rounds is not None and (isinstance(requested_max_rounds, bool)
                                                 or not isinstance(requested_max_rounds, int)
                                                 or requested_max_rounds < 1):
            raise AKError("max_rounds must be an integer >= 1", "omit --max-rounds to keep the current cap",
                          "agentkit task resume --help", code="AK-USAGE")
        requested_effort = getattr(a, "effort", None)
        if requested_effort is not None and requested_effort not in EFFORTS:
            raise AKError(f"effort must be one of {', '.join(EFFORTS)}", "omit --effort to keep the current effort",
                          f"agentkit task {command} --help", code="AK-USAGE")
        budget = dict(t.get("budget") or {})
        for k, v in (("tokens", a.budget_tokens), ("usd", a.budget_usd), ("minutes", a.budget_minutes)):
            if v:
                budget[k] = v
        if target_backend == "cursor" and wcfg.get("transport", "cli") == "cli" and budget["tokens"]:
            raise AKError("Cursor stream-json does not report token usage",
                          "use --budget-minutes; token budgets require a backend with usage events",
                          f"agentkit task {command} {tid}", code="AK-USAGE")
        if target_backend in ("codex", "opencode", "qoder", "cursor", "claude_code") and budget["usd"]:
            from . import backends as B

            known = (any(B.codex_prices(ctx.config)) if target_backend == "codex" else
                     B.opencode_usd_budget_known(ctx.config) if target_backend == "opencode" else
                     B.qoder_usd_budget_known(ctx.config) if target_backend == "qoder" else
                     B.claude_code_usd_budget_known(ctx.config) if target_backend == "claude_code"
                     else B.cursor_usd_budget_known(ctx.config))
            if not known:
                raise AKError(f"{target_backend.capitalize()} cost is unknown",
                              f"configure workers.{target_backend}.price_in/price_out or remove --budget-usd",
                              "agentkit task resume --help", code="AK-USAGE")
        prior = {"tokens_in": t.get("tokens_in", t.get("tokens", 0)), "tokens_out": t.get("tokens_out", 0),
                 "usd": t.get("usd", 0.0), "rounds": t.get("rounds", 0), "worker_s": t.get("worker_s", 0),
                 "credits": t.get("credits", 0.0), "round_details": t.get("round_details") or []}
        if t.get("stopped") == "budget" and budget == (t.get("budget") or {}):
            raise AKError(f"task {tid} is out of budget", "resuming with the same budget would stop at once",
                          f"agentkit task resume {tid} --budget-tokens N | --budget-usd X | --budget-minutes M")
        if target_backend == "builtin":
            _require_builtin_sandbox(ctx.config)
        prev = t.get("reason") or t["status"]
        # Batch 1 (A): the segment-boundary hook. The attempt that is ending gets one last
        # snapshot, built BEFORE its report.json is removed below, so a resume (or a
        # restart-through-seam dispatch) is fed the verdict and failing checks, not just the diff.
        # A cap of 0 writes nothing (byte-identical behaviour).
        try:
            from .config import task_settings
            from . import resumepack

            wt = root / t["worktree"]
            if wt.exists():
                resumepack.retry_snapshot({**t, "resumed_from": prev}, wt, tpath(root, tid),
                                          int(task_settings(ctx.config)["snapshot_tokens"]))
        except Exception:
            pass
        retry_from = SM.derive_state(t)
        # Stall slice (4): a resume is never unchanged. Capture the stop kind before the pop
        # below clears it; a budget stop must carry an explicit steer on the record.
        from .worker import brake_resume_steer, budget_resume_steer, resume_steer

        stop_record = {"stopped": t.get("stopped"), "rounds": t.get("rounds", 0),
                       "tokens_in": t.get("tokens_in", 0), "tokens_out": t.get("tokens_out", 0),
                       "error_code": t.get("error_code"), "reason": t.get("reason")}
        resume_steer = resume_steer(stop_record)
        # The retry edge for every resumable state goes through the machine; `timed_out` and
        # `failed` are ordinary retries here (a timeout is retried, never learned as a lesson).
        SM.transition(t, SM.QUEUED, "human", reason=f"resume from {retry_from}: {prev}"[:300])
        for k in ("verdict", "ended", "error_code", "component", "stopped", "claim", "worker_status", "pid", "started",
                  "stopped_at", "stop_requested_at", "last_step", "snapshot_tokens"):
            t.pop(k, None)
        t.update(status="queued", budget=budget, prior=prior, resumes=int(t.get("resumes") or 0) + 1,
                 resumed_from=prev, reason=None)
        if requested_max_rounds is not None:
            t["max_rounds"] = requested_max_rounds
        if requested_effort is not None:
            t["effort"] = requested_effort
        # Stall slice (4): a resume is never unchanged. A task that stopped on its budget gets
        # an explicit steer on the record (goal + steering), so the next segment starts from a
        # changed state instead of replaying the plan that exhausted the budget.
        if resume_steer:
            t["goal"] = str(t.get("goal") or "") + "\nSTEER: " + resume_steer
            t.setdefault("steering", []).append(resume_steer)
            if budget_resume_steer(stop_record):
                t["budget_resumed"] = int(t.get("budget_resumed") or 0) + 1
            elif brake_resume_steer(stop_record):
                t["brake_resumed"] = int(t.get("brake_resumed") or 0) + 1
        if switched:
            history = list(t.get("model_history") or [])
            history.append({"from": old_model, "to": model_name, "reason": prev, "at": time.time()})
            backends = list(t.get("backend_history") or [])
            backends.append({"from": old_backend, "to": target_backend, "reason": prev, "at": time.time()})
            t.update(model=model_name, tier=tier, backend=target_backend,
                     handoffs=int(t.get("handoffs") or 0) + 1, model_history=history, backend_history=backends)
            if target_backend != old_backend:
                t.pop("backend_session", None)
                t.pop("backend_transport", None)
        t.update(_bind_task_credential(t, ctx.config, target_backend, model_name, root,
                                       str(t.get("backend_session") or "")))
        d = tpath(root, tid)
        for f in ("report.json", "cancel"):
            (d / f).unlink(missing_ok=True)
        save(root, t)
        EventLog(root, tid, "task").emit("handoff_requested" if switched else "resume_requested",
                                         step=t.get("rounds", 0), cli_run=ctx.run_id or None,
                                         **({"from_model": old_model, "to_model": model_name,
                                             "from_backend": old_backend, "to_backend": target_backend} if switched else {}))
    schedule(root)
    t = load(root, tid)
    out = {"id": tid, "status": t["status"], "resumes": t["resumes"]}
    if t.get("effort"):
        out["effort"] = t["effort"]
    if switched:
        out.update({"handoff": True, "from_model": old_model, "to_model": model_name,
                    "from_backend": old_backend, "to_backend": target_backend, "handoffs": t["handoffs"]})
    if queue_pos(root, tid):
        out["queue_pos"] = queue_pos(root, tid)
    return out


def cancel(root: Path, tid: str) -> dict:
    with locked(root):
        t = load(root, tid)
        if t["status"] in TERMINAL and t["status"] not in RESUMABLE:
            _close_task_credential(root, t, "cancelled")
            return compact_status(root, t)
        (tpath(root, tid) / "cancel").write_text("1")
        if t["status"] == "queued" or t["status"] in RESUMABLE:
            previous = t["status"]
            _enter(t, SM.CANCELLED, actor="human", reason=f"cancel from {previous}")
            t.update(status="cancelled", reason="cancelled before start" if previous == "queued" else f"cancelled from {previous}",
                     ended=time.time(), error_code="AK-TASK-CANCELLED", component="task", last_step=0)
            save(root, t)
            _set_sandbox_state(root, tid, "cancelled", lock=False)
            _close_task_credential(root, t, "cancelled")
            return compact_status(root, t)
        pid = t.get("pid")
    alive = bool(pid and pid_alive(pid))
    if alive:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            t = load(root, tid)
            if t["status"] in TERMINAL or t["status"] == "verifying":
                break
            time.sleep(0.1)
    t = load(root, tid)
    alive = bool(pid and pid_alive(pid))
    if t["status"] == "starting" and not alive:
        update_state(root, tid, SM.CANCELLED, actor="human", status="cancelled",
                     reason="cancelled before worker startup", ended=time.time(),
                     error_code="AK-TASK-CANCELLED", component="task")
        t = load(root, tid)
    if pid and pid_alive(pid) and t["status"] not in TERMINAL | {"verifying"}:
        try:
            if os.name == "posix":
                os.killpg(int(pid), signal.SIGKILL)
            else:
                os.kill(int(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        update_state(root, tid, SM.CANCELLED, actor="human", status="cancelled", reason="cancelled (killed)",
                     ended=time.time(), error_code="AK-TASK-CANCELLED", component="task")
    t = load(root, tid)
    if t["status"] == "verifying":
        # cancelled runner skips verification; wait briefly for it to settle
        for _ in range(50):
            t = load(root, tid)
            if t["status"] in TERMINAL:
                break
            time.sleep(0.1)
    if t["status"] == "cancelled":
        _close_task_credential(root, t, "cancelled")
    return compact_status(root, t)
