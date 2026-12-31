"""Local environment diagnostics for ``agentkit doctor``.

The command is read-only except that it may create the configured runs directory
to verify that it is creatable.  It never contacts the network, never runs a
model, and never prints environment variable values (in particular API keys).
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from typing import Callable

from .store import UNISOLATED_KEY_OPT_IN_ENV, default_runs_dir, probe_sandbox

MIN_PYTHON = (3, 10)


def _one_line(text: object, limit: int = 420) -> str:
    """Collapse whitespace so a detail string stays manager-readable."""
    flat = " ".join(str(text).split())
    if len(flat) > limit:
        flat = flat[: limit - 3] + "..."
    return flat or "unknown error"


def _check_python() -> tuple[bool, str]:
    version_info = sys.version_info
    major = int(version_info[0])
    minor = int(version_info[1])
    micro = int(version_info[2]) if len(version_info) > 2 else 0
    actual = f"{major}.{minor}.{micro}"
    if (major, minor) >= MIN_PYTHON:
        return True, f"Python {actual} satisfies >=3.10"
    return False, f"Python {actual} is below required 3.10; install and use Python 3.10+"


def _check_runs_dir(override: str | None) -> tuple[bool, str]:
    try:
        path = default_runs_dir(override)
    except (OSError, ValueError, RuntimeError) as exc:
        return (
            False,
            "invalid runs_dir path: "
            + _one_line(exc)
            + "; set a writable directory with --runs-dir or AGENTKIT_RUNS_DIR",
        )

    created = False
    try:
        if path.exists():
            if not path.is_dir():
                return (
                    False,
                    f"{path} exists but is not a directory; "
                    "choose a directory with --runs-dir or AGENTKIT_RUNS_DIR",
                )
        else:
            path.mkdir(parents=True, exist_ok=True)
            created = True
    except (OSError, ValueError) as exc:
        return (
            False,
            f"cannot create runs_dir {path}: {_one_line(exc)}; "
            "choose a writable directory with --runs-dir or AGENTKIT_RUNS_DIR",
        )

    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        return (
            False,
            f"cannot inspect runs_dir {path}: {_one_line(exc)}; "
            "choose another directory with --runs-dir or AGENTKIT_RUNS_DIR",
        )
    # Check mode bits as well as os.access so a root-run doctor still flags a
    # directory deliberately chmod'ed read-only (root can bypass os.access).
    if not os.access(path, os.W_OK | os.X_OK) or not (mode & 0o222) or not (mode & 0o111):
        return (
            False,
            f"{path} is not writable; make it writable (chmod u+wx) or "
            "choose another directory with --runs-dir or AGENTKIT_RUNS_DIR",
        )
    if created:
        return True, f"created {path} (writable)"
    return True, f"{path} exists and is writable"


def _sandbox_warning() -> str:
    """Return a truthful, measured isolation warning (never env values)."""
    try:
        probe = probe_sandbox()
    except Exception as exc:  # noqa: BLE001 - diagnostics must degrade
        return (
            "WARNING: sandbox probe failed ("
            + _one_line(exc, 80)
            + "); no true uid isolation; workers/supervisors/sealed checks share "
            "this uid (PR_SET_DUMPABLE=0 only); supervisor API-key handoff refused "
            f"by default (opt-in {UNISOLATED_KEY_OPT_IN_ENV}=1)"
        )
    userns = "yes" if probe.get("unprivileged_userns") else "no"
    bwrap = probe.get("bwrap") or "absent"
    if bwrap != "absent":
        bwrap_ver = probe.get("bwrap_version") or "unknown"
        proc_mount = bool(probe.get("bwrap_proc_mount"))
        proc = "yes" if proc_mount else "no"
        # PID namespaces are never applied: host-visible PIDs are required for
        # timeout/cancel/finalize bwrap-process and descendant kill identity.
        pid_ns = "no"
        degraded = "yes" if probe.get("bwrap_basic") else "no"
        bwrap_desc = (
            f"{bwrap} ({bwrap_ver}, proc-mount-capable={proc}, "
            f"pid-namespace={pid_ns}, degraded={degraded})"
        )
    else:
        bwrap_desc = "absent"
    nsjail = probe.get("nsjail") or "absent"
    route = probe.get("route") or "none"
    if route == "separate-uid" and probe.get("separate_uid"):
        return (
            "sandbox probe: separate-uid isolation active; "
            f"unshare-userns={userns}, bwrap={bwrap_desc}, nsjail={nsjail}"
        )
    pid_note = ""
    if bwrap != "absent" and probe.get("bwrap_basic"):
        pid_note = (
            " PID isolation degraded (pid-namespace-unavailable): agentkit "
            "intentionally keeps the host PID namespace/procfs so child PIDs "
            "stay host-visible and killable by timeout/cancel/finalize; "
            "PR_SET_DUMPABLE=0 seal remains the key protection."
        )
    return (
        "WARNING: no true UID isolation (same-uid residual); worker/supervisor/"
        "sealed-check memory and files share this uid; PR_SET_DUMPABLE=0 is "
        f"best-effort only. probe: unshare-userns={userns}, bwrap={bwrap_desc}, "
        f"nsjail={nsjail}, route={route}.{pid_note} Supervisor API-key handoff is REFUSED "
        f"by default; explicit opt-in only: {UNISOLATED_KEY_OPT_IN_ENV}=1"
    )


def _check_model_env(env: dict[str, str] | None = None) -> tuple[bool, str]:
    required = ("AGENTKIT_MODEL", "AGENTKIT_API_BASE", "AGENTKIT_API_KEY")
    src = os.environ if env is None else env
    missing = [name for name in required if not (src.get(name) or "").strip()]
    warning = _sandbox_warning()
    if missing:
        names = ", ".join(missing)
        pronoun = "it" if len(missing) == 1 else "them"
        return False, (
            f"missing {names}; set {pronoun} in the manager environment; "
            + warning
        )
    # Deliberately report names only; never echo values (API keys are secrets).
    return True, (
        "AGENTKIT_MODEL, AGENTKIT_API_BASE, AGENTKIT_API_KEY are set; "
        + warning
    )


def _check_git() -> tuple[bool, str]:
    git_path = shutil.which("git")
    if not git_path:
        return False, "git executable not found on PATH; install git or add it to PATH"
    return True, f"git executable found at {git_path}"


def _run_check(name: str, fn: Callable[[], tuple[bool, str]]) -> dict:
    try:
        ok, detail = fn()
    except Exception as exc:  # diagnostics must degrade gracefully, never crash
        ok, detail = False, f"check failed: {_one_line(exc)}"
    return {"name": name, "ok": bool(ok), "detail": _one_line(detail)}


def run_doctor(
    runs_dir: str | None = None, *, env: dict[str, str] | None = None
) -> dict:
    """Return the doctor report: ``{"ok": bool, "checks": [...]}``."""
    checks = [
        _run_check("python", _check_python),
        _run_check("runs_dir", lambda: _check_runs_dir(runs_dir)),
        _run_check("model_env", lambda: _check_model_env(env)),
        _run_check("git", _check_git),
    ]
    return {"ok": all(check["ok"] for check in checks), "checks": checks}
