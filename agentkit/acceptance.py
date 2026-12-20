# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""HMAC acceptance credentials for manager-only decisions.

P0-B (``AGENTKIT_WORKER_TASK``) is a deliberate-act barrier: a worker process refuses to
accept or reject at all. This module is the second layer. The manager keeps one HMAC secret
under ``$AGENTKIT_HOME`` (outside the repo and outside the worker sandbox home); each task
record carries only per-actor/per-decision MACs derived from that secret. A worker that can
read its own task record therefore learns MACs but never the key, so it cannot retarget an
accept to another actor or flip a reject MAC into an accept MAC.

The secret is never written into a task record, worker environment, argv, or log. Same-uid
processes outside the sandbox can still read the manager home; this is not a claim of
multitenant OS isolation. Production isolation comes from the bubblewrap home mask.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path
from typing import Optional

from .core import AKError, atomic_write, file_lock

VERSION = 1
_SECRET_NAME = "accept.secret"
# Do not reuse task["acceptance"]: that field is the frozen checks/allow criteria set at create.
_FIELD = "acceptance_mac"


def secret_path() -> Path:
    """Manager-home HMAC key path; never under the repository or worker worktree."""
    home = Path(os.path.expanduser(os.environ.get("AGENTKIT_HOME") or "~/.agentkit"))
    return home / _SECRET_NAME


def _secret() -> bytes:
    p = secret_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p.parent, 0o700)
        except OSError:
            pass
        with file_lock(p.with_name(_SECRET_NAME + ".lock")):
            if p.exists():
                # Store hex, never raw bytes: stripping raw random bytes can silently shorten
                # a key that happens to end in whitespace, changing the key between processes.
                encoded = p.read_bytes().strip()
                try:
                    data = bytes.fromhex(encoded.decode("ascii"))
                except (UnicodeDecodeError, ValueError) as e:
                    raise AKError("acceptance secret is corrupt",
                                  "the manager HMAC key is not 32 hex-encoded bytes",
                                  "re-create the manager home key only after verifying no task is in flight",
                                  code="AK-ACCEPT-SECRET") from e
                if len(data) != 32:
                    raise AKError("acceptance secret is corrupt",
                                  "the manager HMAC key is not 32 bytes",
                                  "re-create the manager home key only after verifying no task is in flight",
                                  code="AK-ACCEPT-SECRET")
                return data
            data = secrets.token_bytes(32)
            atomic_write(p, data.hex().encode("ascii"), mode=0o600)
            return data
    except OSError as e:
        raise AKError("acceptance secret unavailable",
                      "the manager cannot read or create its HMAC key; fail closed",
                      "check the manager home is writable", code="AK-ACCEPT-SECRET") from e


def _mac(root: Path, tid: str, actor: str, decision: str) -> str:
    from . import statemachine as SM

    if actor not in SM.ACTORS:
        raise AKError("acceptance actor is unknown", f"expected one of {', '.join(SM.ACTORS)}",
                      "agentkit task status ID", data={"actor": actor}, code="AK-ACCEPT-SECRET")
    if decision not in ("accept", "reject"):
        raise AKError("acceptance decision is unknown", "expected accept or reject",
                      "agentkit task status ID", code="AK-ACCEPT-SECRET")
    msg = json.dumps({"v": VERSION, "root": str(Path(root).resolve()), "task": str(tid),
                      "actor": actor, "decision": decision},
                     sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(_secret(), msg, hashlib.sha256).hexdigest()


def bind_task(root: Path, task: dict) -> dict:
    """Bind one task record to manager-only MACs; mutates and returns ``task``."""
    from . import statemachine as SM

    tid = str(task.get("id") or "")
    tokens = {f"{actor}:{decision}": _mac(root, tid, actor, decision)
              for actor in SM.ACTORS for decision in ("accept", "reject")}
    task[_FIELD] = {"v": VERSION, "tokens": tokens}
    return task


def enroll(root: Path, task: dict) -> bool:
    """One-time legacy enrollment. Returns True when the task record was changed."""
    if not isinstance(task.get(_FIELD), dict):
        bind_task(root, task)
        return True
    return False


def check_references_main_repo(checks: list[str], root: str) -> Optional[str]:
    """Return the first acceptance check that names the main repo root path, else None.

    A check must run against the task worktree; the main repo root is only reachable
    by an absolute path, so flag any check containing root itself or root + '/'.
    Relative paths and system paths (/usr/bin/...) are fine.
    """
    if not checks:
        return None
    norm = str(root or "").replace("\\", "/").rstrip("/")
    if not norm:
        return None
    # root as a path component: not a prefix/suffix of a longer path segment,
    # followed by "/" or the end of the check.
    pat = re.compile(r"(?<![\w.-])" + re.escape(norm) + r"(?![\w.-])")
    for check in checks:
        text = str(check or "").replace("\\", "/")
        if pat.search(text):
            return check
    return None


def verify(root: Path, task: dict, actor: str, accept: bool) -> bool:
    """True only when the record carries the exact manager MAC for this decision."""
    field = task.get(_FIELD)
    if not isinstance(field, dict) or field.get("v") != VERSION:
        return False
    tokens = field.get("tokens")
    if not isinstance(tokens, dict):
        return False
    key = f"{actor}:{'accept' if accept else 'reject'}"
    actual = tokens.get(key)
    return isinstance(actual, str) and hmac.compare_digest(actual, _mac(root, str(task.get("id") or ""),
                                                                          actor, key.split(":", 1)[1]))
