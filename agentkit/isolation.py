# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP6: real isolation probes and the parallel-group resource envelope.

Probes only ever run local, unprivileged, network-free commands:

* bwrap: bind ``/usr`` read-only and run ``/usr/bin/true`` in a new namespace.
  The binary being on PATH is not evidence; a known manager VM has bwrap
  installed but cannot launch it.
* docker: ask the daemon, then run ``true`` with ``--network none --pull=never``
  in the smallest image already present. Images are never pulled: without a
  local image the result is ``no_local_image``.
* policy: no process jail at all. Always available, never enforced; writes
  outside the worktree are detected after the fact, not blocked.

Everything here is read-only: no container, network, root or image pull.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid

from . import sandbox
from .config import group_settings

BWRAP_TIMEOUT = 10.0
DOCKER_TIMEOUT = 60.0
ERROR_LIMIT = 300


def _trim(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= ERROR_LIMIT else text[: ERROR_LIMIT - 1] + "…"


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def _result(tier: str, *, enforced: bool, daemon=None) -> dict:
    return {"tier": tier, "status": "unavailable", "available": False, "enforced": enforced,
            "binary": None, "version": None, "daemon": daemon, "image": None,
            "evidence": "", "error": None}


def not_probed(tier: str) -> dict:
    """A tier that was deliberately not probed (doctor --no-probe)."""
    enforced = tier != "policy"
    d = _result(tier, enforced=enforced)
    d["status"] = "not_probed"
    d["evidence"] = "probe skipped (--no-probe)"
    return d


def probe_bwrap(timeout: float = BWRAP_TIMEOUT) -> dict:
    """Launch a trivial command under bubblewrap; never trust `which` alone."""
    d = _result("bwrap", enforced=True)
    if os.name != "posix":
        d["error"] = "not POSIX: bubblewrap is a Linux feature"
        return d
    exe = shutil.which("bwrap")
    if not exe:
        d["error"] = "bwrap binary not found on PATH"
        return d
    d["binary"] = exe
    try:
        v = _run([exe, "--version"], min(timeout, 5.0))
        if v.returncode == 0:
            line = (v.stdout or v.stderr or "").strip().splitlines()
            d["version"] = line[0][:80] if line else None
    except (OSError, subprocess.SubprocessError):
        pass  # version is optional evidence, not the availability gate
    cmd = [exe, "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev",
           "--tmpfs", "/tmp", "/usr/bin/true"]
    try:
        r = _run(cmd, timeout)
    except subprocess.TimeoutExpired:
        d["error"] = f"launch timed out after {timeout:g}s"
        return d
    except (OSError, subprocess.SubprocessError) as e:
        d["error"] = _trim(str(e))
        return d
    if r.returncode == 0:
        d.update(status="available", available=True,
                 evidence="ran /usr/bin/true inside a new namespace")
    else:
        d["error"] = _trim((r.stderr or "").strip() or (r.stdout or "").strip() or f"exit {r.returncode}")
        d["evidence"] = f"launch exited {r.returncode}"
    return d


def _local_images(exe: str, timeout: float) -> list[str]:
    """Image IDs already present locally; oldest/any order, no pull."""
    r = _run([exe, "image", "ls", "-q", "--no-trunc"], timeout)
    if r.returncode != 0:
        raise RuntimeError(_trim((r.stderr or r.stdout or "docker image ls failed")))
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def _smallest_image(exe: str, ids: list[str], timeout: float) -> str:
    """Smallest local image by Docker's reported size; first id when inspect fails."""
    sample = ids[:50]
    try:
        r = _run([exe, "image", "inspect", "--format", "{{.Size}}", *sample], timeout)
        sizes = [int(x) for x in r.stdout.split() if x.strip().isdigit()]
        if r.returncode == 0 and len(sizes) == len(sample):
            return sample[sizes.index(min(sizes))]
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return sample[0]


def probe_docker(timeout: float = DOCKER_TIMEOUT) -> dict:
    """Run a minimal container with no network; never pull an image."""
    d = _result("docker", enforced=True, daemon=False)
    exe = shutil.which("docker")
    if not exe:
        d["error"] = "docker binary not found on PATH"
        return d
    d["binary"] = exe
    try:
        v = _run([exe, "version", "--format", "{{.Server.Version}}"], min(timeout, 15.0))
    except subprocess.TimeoutExpired:
        d["error"] = "docker version timed out after 15s (daemon not answering)"
        return d
    except (OSError, subprocess.SubprocessError) as e:
        d["error"] = _trim(str(e))
        return d
    if v.returncode != 0:
        d["error"] = _trim((v.stderr or v.stdout or "docker daemon did not answer").strip())
        return d
    d["daemon"] = True
    d["version"] = (v.stdout or "").strip()[:80] or None
    try:
        ids = _local_images(exe, min(timeout, 15.0))
    except subprocess.TimeoutExpired:
        d["error"] = "docker image ls timed out after 15s"
        return d
    except (OSError, subprocess.SubprocessError, RuntimeError) as e:
        d["error"] = _trim(str(e))
        return d
    if not ids:
        d["error"] = "no_local_image: no local image available and pulls are not allowed"
        d["evidence"] = "daemon answered; local image list is empty"
        return d
    image = _smallest_image(exe, ids, min(timeout, 15.0))
    d["image"] = image
    name = f"ak-probe-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    cmd = [exe, "run", "--rm", "--name", name, "--pull=never", "--network", "none", image, "true"]
    try:
        r = _run(cmd, timeout)
    except subprocess.TimeoutExpired:
        # The CLI was killed; remove any container it left behind so no orphan runs.
        try:
            subprocess.run([exe, "rm", "-f", name], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
        d["error"] = f"container run timed out after {timeout:g}s; removed container {name} if present"
        return d
    except (OSError, subprocess.SubprocessError) as e:
        d["error"] = _trim(str(e))
        return d
    if r.returncode == 0:
        d.update(status="available", available=True,
                 evidence=f"ran `true` in local image {image[:19]} with --network none")
    else:
        d["error"] = _trim((r.stderr or "").strip() or (r.stdout or "").strip() or f"exit {r.returncode}")
        d["evidence"] = f"container run exited {r.returncode}"
    return d


def probe_policy() -> dict:
    """The no-jail tier: always available, explicitly not enforced."""
    d = _result("policy", enforced=False)
    d.update(status="available", available=True,
             evidence="worktree only; no process jail",
             note="readonly/policy is post-checked, not enforced: a worker that writes outside "
                  "its worktree is detected afterwards, not blocked")
    return d


def tier_line(t: dict) -> str:
    """One compact doctor/manual line for a tier result."""
    tier = t["tier"]
    if t["status"] == "not_probed":
        return f"{tier}: not_probed"
    if t["tier"] == "policy":
        return "policy: available (enforced=false; post-checked, not enforced)"
    if t["available"]:
        version = f" {t['version']}" if t.get("version") else ""
        detail = t.get("evidence") or ""
        return _trim(f"{tier}: available{version}" + (f"; {detail}" if detail else ""))
    return _trim(f"{tier}: unavailable ({t.get('error') or 'probe failed'})")


def isolation_report(cfg: dict, *, probe: bool = True) -> dict:
    """Tiers in preference order (docker > bwrap > policy) plus the selected tier.

    ``auto`` picks the strongest working tier and falls back to ``policy``;
    ``required`` needs an enforced (docker/bwrap) tier and fails closed with a
    named AK-SANDBOX-UNAVAILABLE error; ``policy`` and ``off`` stay as today.
    """
    tiers = [probe_docker() if probe else not_probed("docker"),
             probe_bwrap() if probe else not_probed("bwrap"),
             probe_policy()]
    by = {t["tier"]: t for t in tiers}
    mode = sandbox.mode(cfg)
    error = None
    if mode == "off":
        selected, enforced = "off", False
    elif mode == "policy":
        selected, enforced = "policy", False
    elif mode == "required":
        working = [name for name in ("docker", "bwrap") if by[name]["available"]]
        selected, enforced = (working[0], True) if working else (None, False)
        if not working:
            failed = "; ".join(f"{name}: {by[name].get('error') or by[name]['status']}"
                               for name in ("docker", "bwrap"))
            error = f"AK-SANDBOX-UNAVAILABLE: mode=required but no enforced tier works ({failed})"
    else:  # auto
        working = [name for name in ("docker", "bwrap") if by[name]["available"]]
        selected = working[0] if working else "policy"
        enforced = bool(working)
    return {"mode": mode, "selected": selected, "enforced": enforced,
            "error": _trim(error) if error else None, "tiers": tiers}


# ---------------------------------------------------------------- resource envelope


def host_mem_mib(path: str = "/proc/meminfo") -> int | None:
    """Total host memory in MiB from /proc/meminfo, or None when unavailable."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return max(int(line.split()[1]) // 1024, 0)
    except (OSError, ValueError, IndexError):
        pass
    return None


def host_cpus() -> int | None:
    try:
        count = os.cpu_count()
    except Exception:  # pragma: no cover - os.cpu_count is not expected to raise
        count = None
    return count if isinstance(count, int) and count > 0 else None


def _pool(label: str, capacity: int, mem_each: int, cpu_each: float,
          cpus: float | None, cap: int) -> tuple[int, str]:
    mem_n = capacity // mem_each
    cpu_n = int(cpus // cpu_each) if cpus else 0
    fit = min(mem_n, cpu_n, cap)
    if fit > 0:
        reason = f"{fit} fit (memory {mem_n}, cpu {cpu_n}, max_parallel {cap})"
    elif not cpus:
        reason = f"host CPU count unknown; one {label} worker needs {cpu_each:g} CPUs"
    elif capacity < mem_each:
        reason = (f"reserve leaves {capacity} MiB; one {label} worker needs {mem_each} MiB")
    elif cpu_n == 0:
        reason = f"{cpus:g} CPUs cannot host one {label} worker at {cpu_each:g} CPUs each"
    else:
        reason = f"max_parallel={cap} leaves no {label} slot"
    return fit, reason


def envelope(host_mib: int | None, host_cpus: int | None, settings: dict | None = None) -> dict:
    """How many write / readonly workers fit after the reserve. Never negative.

    ``host_mib``/``host_cpus`` are injectable so tests never depend on the host;
    an unknown or too-small host reports 0 with a plain-language reason.
    """
    s = group_settings({"groups": settings} if settings else {})
    reserve = int(s["reserve_mib"])
    total = int(host_mib) if isinstance(host_mib, int) and host_mib > 0 else 0
    available = max(total - reserve, 0)
    cpus = float(host_cpus) if isinstance(host_cpus, (int, float)) and host_cpus > 0 else None
    write, write_reason = _pool("write", available, int(s["write_worker_mib"]),
                                float(s["write_worker_cpus"]), cpus, int(s["max_parallel"]))
    readonly, readonly_reason = _pool("readonly", available, int(s["readonly_mib"]),
                                      float(s["readonly_cpus"]), cpus, int(s["max_parallel"]))
    return {
        "host_mib": total or None,
        "host_cpus": cpus,
        "reserve_mib": reserve,
        "available_mib": available,
        "write": write, "readonly": readonly,
        "write_reason": write_reason, "readonly_reason": readonly_reason,
        "limits": {k: s[k] for k in ("write_worker_mib", "write_worker_cpus", "write_worker_pids",
                                     "readonly_mib", "readonly_cpus", "readonly_pids", "max_parallel")},
    }
