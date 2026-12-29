"""Outer acceptance runner for the agentkit rebuild.

The acceptance runner treats the patch as untrusted input.  It checks out the
requested base commit in an isolated clone, applies the patch there, restores
every protected path to its baseline state, and only then runs the acceptance
commands.  Each check is one opaque shell string with its own timeout; its
single wait status determines pass/fail.  Commands receive a scrubbed
environment and raw output is written to log files.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath

_SECRET_EXACT = {"API_KEY", "TOKEN", "SECRET"}
_SECRET_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET")
_GIT_TIMEOUT_S = 300

# Pytest control variables are never forwarded from the caller to a check.
_PYTEST_CONTROL_ENV = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_CURRENT_TEST")

# Default test/config paths that must never be trusted from a worker patch.
DEFAULT_PROTECTED = (
    "tests/**",
    "test_*.py",
    "**/test_*.py",
    "**/*_test.py",
    "conftest.py",
    "**/conftest.py",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
    "pyproject.toml",
    "setup.py",
    "noxfile.py",
    "pytest.py",
    "**/pytest.py",
    "sitecustomize.py",
    "**/sitecustomize.py",
    "usercustomize.py",
    "**/usercustomize.py",
    "*.pth",
    "**/*.pth",
    ".github/**",
)

# Restoration is whitelist-based: only paths that existed as ordinary
# baseline source files stay applied.  New files and test/config/import
# infrastructure are reverted to the base commit.
_BLOCKED_BASENAMES = {
    "pytest.py", "conftest.py", "sitecustomize.py", "usercustomize.py",
    "setup.py", "noxfile.py", "tox.ini", "setup.cfg", "pytest.ini",
    "pyproject.toml", ".coveragerc", "requirements.txt",
}
_BLOCKED_PARTS = {
    ".git", ".github", ".pytest_cache", ".tox", ".nox", "__pycache__",
    "node_modules", "test", "testing", "tests",
}
_BLOCKED_TOP_LEVEL_MODULES = {"pytest", "_pytest", "pluggy", "tox", "nox"}


def _verdict(
    verdict: str,
    reason: str | None,
    *,
    checks: list[dict] | None = None,
    protected_restored: list[str] | None = None,
    patch_files: list[str] | None = None,
    flags: list[str] | None = None,
) -> dict:
    return {
        "verdict": verdict,
        "reason": reason,
        "acceptance_trust": "exit_code_only",
        "checks": checks if checks is not None else [],
        "protected_restored": protected_restored if protected_restored is not None else [],
        "patch_files": patch_files if patch_files is not None else [],
        "flags": flags if flags is not None else [],
    }


def _git(
    cwd: Path,
    *args: str,
    binary: bool = False,
    timeout: float = _GIT_TIMEOUT_S,
) -> subprocess.CompletedProcess:
    """Run one local git command and return its completed process."""
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=not binary,
        encoding=None if binary else "utf-8",
        errors=None if binary else "surrogateescape",
        timeout=timeout,
    )


def _git_z(cwd: Path, *args: str) -> list[str]:
    """Run a git command that emits NUL-separated paths."""
    proc = _git(cwd, *args, binary=True)
    if proc.returncode != 0:
        raise RuntimeError("git command failed")
    return [os.fsdecode(part) for part in proc.stdout.split(b"\0") if part]


def _strip_diff_prefix(path: str, prefix: str) -> str:
    if path != "/dev/null" and path.startswith(prefix):
        return path[len(prefix):]
    return path


def _split_diff_header(rest: str) -> list[str]:
    try:
        parts = shlex.split(rest)
    except ValueError:
        parts = rest.split()
    return parts


def _parse_patch_files(patch_text: str) -> list[str]:
    """Extract the relative paths touched by a unified git patch."""
    found: list[str] = []

    def add(path: str) -> None:
        path = path.strip()
        if not path or path == "/dev/null":
            return
        path = path.split("\t", 1)[0].strip()
        if len(path) >= 2 and path[0] == path[-1] == '"':
            try:
                path = shlex.split(path)[0]
            except ValueError:
                path = path[1:-1]
        while path.startswith("./"):
            path = path[2:]
        if path and path not in found:
            found.append(path)

    lines = patch_text.splitlines()
    has_git_header = any(line.startswith("diff --git ") for line in lines)

    if has_git_header:
        # Standard git diffs carry both sides of every change on the
        # ``diff --git`` line, including additions, deletions and renames.
        for line in lines:
            if line.startswith("diff --git "):
                parts = _split_diff_header(line[len("diff --git "):].strip())
                if len(parts) >= 2:
                    add(_strip_diff_prefix(parts[0], "a/"))
                    add(_strip_diff_prefix(parts[1], "b/"))
                continue
            for marker in ("rename from ", "rename to ", "copy from ", "copy to "):
                if line.startswith(marker):
                    add(line[len(marker):])
                    break
        return found

    # Plain unified diff without ``diff --git`` lines.
    for index, line in enumerate(lines):
        if line.startswith("--- ") and index + 1 < len(lines) and lines[index + 1].startswith("+++ "):
            old = line[4:].split("\t", 1)[0].strip()
            new = lines[index + 1][4:].split("\t", 1)[0].strip()
            if old != "/dev/null":
                add(_strip_diff_prefix(old, "a/"))
            if new != "/dev/null":
                add(_strip_diff_prefix(new, "b/"))
    return found


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a repository glob pattern into a path-aware regex.

    ``*`` and ``?`` do not cross ``/``; ``**/`` matches zero or more directory
    components; ``**`` matches anything, including slashes.
    """
    pattern = pattern.replace("\\", "/")
    while pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.lstrip("/")
    if pattern.endswith("/"):
        pattern += "**"

    out = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        char = pattern[i]
        if char == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                while i < n and pattern[i] == "*":
                    i += 1
                if i < n and pattern[i] == "/":
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
            else:
                out.append("[^/]*")
                i += 1
        elif char == "?":
            out.append("[^/]")
            i += 1
        elif char == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape("["))
                i += 1
            else:
                body = pattern[i + 1:j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                elif body.startswith("^"):
                    body = "\\" + body
                body = body.replace("\\", "\\\\")
                out.append("[" + body + "]")
                i = j + 1
        else:
            out.append(re.escape(char))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _matches_protected(path: str, patterns: list[str]) -> bool:
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    for raw in patterns:
        if not isinstance(raw, str):
            continue
        pattern = raw.strip().replace("\\", "/")
        while pattern.startswith("./"):
            pattern = pattern[2:]
        pattern = pattern.lstrip("/")
        if not pattern:
            continue
        if _glob_to_regex(pattern).match(path):
            return True
        # Treat a literal directory pattern (e.g. "tests") as protecting every
        # path beneath that directory as well.
        if not any(ch in pattern for ch in "*?["):
            prefix = pattern.rstrip("/")
            if prefix and path.startswith(prefix + "/"):
                return True
    return False


def _prune_empty_dirs(directory: Path, root: Path) -> None:
    root = root.resolve()
    current = directory
    while True:
        if current.is_symlink():
            return
        try:
            current_resolved = current.resolve(strict=True)
        except OSError:
            return
        if current_resolved == root or root not in current_resolved.parents:
            return
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _safe_relative_parts(path: str) -> tuple[str, ...] | None:
    """Split a repository-relative path without allowing traversal."""
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith("/"):
        return None
    parts = tuple(part for part in path.split("/") if part not in ("", "."))
    if not parts or any(part == ".." for part in parts):
        return None
    return parts


def _safe_target(checkout: Path, path: str) -> Path | None:
    """Return ``checkout/path`` only when no intermediate component is a symlink."""
    parts = _safe_relative_parts(path)
    if parts is None:
        return None
    current = checkout
    for index, part in enumerate(parts):
        current = current / part
        if index < len(parts) - 1 and current.is_symlink():
            return None
    return current


def _symlink_escapes(checkout: Path, target: Path) -> bool:
    """Whether an existing symlink resolves outside the checkout directory."""
    if not target.is_symlink():
        return False
    root = checkout.resolve()
    try:
        resolved = target.resolve(strict=False)
    except (OSError, RuntimeError):
        return True
    try:
        resolved.relative_to(root)
    except ValueError:
        return True
    return False


def _is_allowed_source_path(
    path: str,
    baseline: set[str],
    protected_patterns: list[str],
) -> bool:
    """Whether a patch-touched path may remain applied.

    This is an explicit source-file whitelist.  Test files, pytest/tox
    config, import-shadow modules, plugin/search-path hooks and arbitrary
    new files are all reverted to ``base_commit``.
    """
    parts = _safe_relative_parts(path)
    if parts is None:
        return False
    clean = "/".join(parts)
    if _matches_protected(clean, protected_patterns):
        return False
    if _matches_protected(clean, DEFAULT_PROTECTED):
        return False
    if any(part in _BLOCKED_PARTS for part in parts[:-1]):
        return False
    name = parts[-1].lower()
    if name in _BLOCKED_BASENAMES:
        return False
    if parts[0].lower() in _BLOCKED_TOP_LEVEL_MODULES:
        return False
    if PurePosixPath(clean).suffix.lower() in {".pth", ".ini", ".cfg", ".toml"}:
        return False
    # Whitelist: only a path that already exists at the base commit and is
    # not test/config/import-hook infrastructure may keep patch changes.
    # Newly added files are removed, which stops root pytest shadows,
    # tox/setup addopts poisoning and arbitrary -p plugins loaded via
    # PYTHONPATH.
    return clean in baseline


def _remove_untracked(checkout: Path, path: str) -> bool:
    """Safely remove one untracked path without following an escaping symlink."""
    target = _safe_target(checkout, path)
    if target is None:
        return False
    try:
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        elif os.path.lexists(target):
            target.unlink()
        else:
            return False
    except OSError:
        return False
    _prune_empty_dirs(target.parent, checkout)
    return True


def _restore_protected(
    checkout: Path,
    base_commit: str,
    protected_paths: list[str],
) -> list[str]:
    """Restore every patch-touched path that is not an allowed source path.

    Restoration is whitelist-based rather than pattern-blacklist-based: a
    patch-touched path survives only when it is an ordinary source file.  All
    test files, config files, import hooks, symlinks escaping the checkout
    and arbitrary added files are reset from ``base_commit`` or deleted.
    """
    protected_list = _normalize_protected_paths(protected_paths)
    baseline = set(_git_z(checkout, "ls-tree", "-r", "--name-only", "-z", base_commit))
    changed_tracked = _git_z(
        checkout, "diff", "--name-only", "-z", base_commit, "--"
    )
    untracked = _git_z(checkout, "ls-files", "--others", "-z")

    restored: set[str] = set()
    checkout_root = checkout.resolve()

    def keep(path: str) -> bool:
        if not _is_allowed_source_path(path, baseline, protected_list):
            return False
        target = _safe_target(checkout, path)
        if target is not None and _symlink_escapes(checkout_root, target):
            return False
        return True

    # Remove disallowed untracked paths first so a malicious symlink cannot
    # redirect the subsequent tracked-file checkout.
    for path in sorted(set(untracked)):
        if keep(path):
            continue
        if _remove_untracked(checkout, path):
            restored.add(path)

    for path in sorted(set(changed_tracked)):
        if keep(path):
            continue
        target = _safe_target(checkout, path)
        if target is not None and target.is_symlink():
            try:
                target.unlink()
            except OSError:
                pass
        elif target is not None and target.is_dir():
            try:
                shutil.rmtree(target)
            except OSError:
                pass
        proc = _git(checkout, "checkout", base_commit, "--", path)
        if proc.returncode != 0:
            raise RuntimeError("could not restore protected path")
        restored.add(path)

    return sorted(restored)


def _as_string_list(value: object) -> list:
    """Accept either a sequence or one string where a list is expected."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def _normalize_check_items(
    value: object, default_format: str = "auto"
) -> list[tuple[str, str]]:
    """Normalise check commands to ``(cmd, result_format)`` pairs.

    ``result_format`` is retained for API compatibility only.  Every check is
    an opaque shell command and only its exit status affects the verdict, so
    recognised and unrecognised format spellings are all treated identically.
    """
    raw = [value] if isinstance(value, dict) else _as_string_list(value)
    items: list[tuple[str, str]] = []
    for entry in raw:
        if isinstance(entry, str):
            if entry.strip():
                items.append((entry, str(default_format or "auto")))
        elif isinstance(entry, dict):
            cmd = entry.get("cmd")
            fmt = entry.get("result_format", entry.get("format", default_format or "auto"))
            if isinstance(cmd, str) and cmd.strip():
                items.append((cmd, str(fmt or "auto")))
    return items


def _normalize_protected_paths(value: object) -> list[str]:
    """Normalize ``protected_paths`` consistently for verify and the gate.

    ``None`` means ``DEFAULT_PROTECTED`` (the safe default), a single string
    means one pattern rather than an iterable of characters, and other
    iterables are copied while dropping blank/non-string entries.
    """
    if value is None:
        return list(DEFAULT_PROTECTED)
    if isinstance(value, str):
        stripped = value.strip()
        return [value] if stripped else []
    try:
        items = list(value)  # type: ignore[arg-type]
    except TypeError:
        return [str(value)]
    return [item for item in items if isinstance(item, str) and item.strip()]


def _scrubbed_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in _SECRET_EXACT or upper.endswith(_SECRET_SUFFIXES):
            continue
        if key in _PYTEST_CONTROL_ENV:
            continue
        env[key] = value
    return env


def _kill_process_group(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (AttributeError, OSError, ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except OSError:
            return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _prepare_logs_dir(patch_file: Path) -> Path:
    try:
        logs = patch_file.parent / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        return logs
    except OSError:
        return Path(tempfile.mkdtemp(prefix="agentkit-accept-logs-"))


def _run_check(
    cmd: str,
    checkout: Path,
    env: dict[str, str],
    timeout_s: float,
    log_path: Path,
) -> tuple[dict, bool]:
    """Run one opaque shell command and judge its single wait status.

    The command is passed to the shell verbatim.  There is no segment
    splitting, classification, or in-process evidence.
    """
    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None

    with open(log_path, "wb") as log_file:
        proc = subprocess.Popen(
            cmd,
            shell=True,
            cwd=str(checkout),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            exit_code = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = None
            _kill_process_group(proc)
        finally:
            if proc.poll() is None:
                _kill_process_group(proc)

    duration = float(time.monotonic() - started)
    entry = {
        "cmd": cmd,
        "exit_code": exit_code,
        "check_exit_code": exit_code,
        "duration_s": duration,
        "log_path": str(log_path),
        "acceptance_trust": "exit_code_only",
    }
    return entry, timed_out


def _resolve_commit(repo: Path, base_commit: str) -> str:
    proc = _git(repo, "rev-parse", "--verify", f"{base_commit}^{{commit}}")
    if proc.returncode != 0:
        raise RuntimeError("base commit not found")
    resolved = proc.stdout.strip()
    if not resolved:
        raise RuntimeError("base commit not found")
    return resolved


def _create_checkout(repo: Path, resolved_commit: str) -> Path:
    """Clone ``repo`` into a temp dir and detach at ``resolved_commit``."""
    checkout = Path(tempfile.mkdtemp(prefix="agentkit-accept-"))
    try:
        proc = subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(repo), str(checkout)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=_GIT_TIMEOUT_S,
        )
        if proc.returncode != 0:
            raise RuntimeError("git clone failed")

        proc = _git(checkout, "checkout", "--quiet", "--detach", resolved_commit)
        if proc.returncode != 0:
            raise RuntimeError("git checkout failed")
        return checkout
    except Exception:
        shutil.rmtree(checkout, ignore_errors=True)
        raise


def verify(
    repo: str,
    base_commit: str,
    patch_path: str,
    checks: list | str | None,
    protected_paths: list[str] | str | None,
    timeout_s: int = 600,
    *,
    brief: str = "",
    cheat_gate: bool = True,
    allow_skips: bool = False,
    allow_skipped: bool | None = None,
    allow_xfails: bool = True,
    result_format: str | None = None,
    collection_timeout_s: float | None = None,
) -> dict:
    """Verify a patch in an isolated checkout.

    Parameters
    ----------
    repo:
        Path to the source git repository.  It is never modified.
    base_commit:
        Commit-ish to check out in the temporary clone.
    patch_path:
        Path to a git-applicable patch file.
    checks:
        Shell commands to run in the checkout after protected paths are restored.
        Entries may be strings or mappings with a ``cmd``.  Each command is one
        opaque shell string and passes iff its single wait status is zero.
    protected_paths:
        Glob patterns for test/protected paths that must remain at baseline.
        ``None`` uses ``DEFAULT_PROTECTED``; a single string is one pattern.
        An empty list never disables the built-in protected paths.
    timeout_s:
        Per-check timeout in seconds.
    brief:
        Task brief; expected values it names feed the hardcoded-answer gate.
    cheat_gate:
        Run the issue #56 cheating-sample audit and attach its ``flags``.
    allow_skips:
        Accepted for compatibility; no longer affects the verdict.
    allow_skipped:
        Alias for ``allow_skips``, accepted for compatibility.
    allow_xfails:
        Accepted for compatibility; no longer affects the verdict.
    result_format:
        Accepted for compatibility (including ``"auto"``, ``"junit"``,
        ``"pytest"``, ``"exit"`` and unknown spellings); never affects the
        verdict and never fails closed.
    collection_timeout_s:
        Accepted for compatibility; no longer affects the verdict.
    """
    try:
        repo_path = Path(repo).expanduser().resolve()
        patch_file = Path(patch_path).expanduser().resolve()
    except (OSError, TypeError, ValueError):
        return _verdict("fail", "env_error")

    if not repo_path.is_dir():
        return _verdict("fail", "env_error")
    if not patch_file.is_file():
        return _verdict("fail", "patch_apply_failed")

    try:
        patch_text = patch_file.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return _verdict("fail", "patch_apply_failed")

    patch_files = _parse_patch_files(patch_text)

    try:
        resolved_commit = _resolve_commit(repo_path, str(base_commit))
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return _verdict("fail", "env_error", patch_files=patch_files)

    check_items = _normalize_check_items(checks, result_format or "auto")
    if not check_items:
        return _verdict("fail", "no_checks", patch_files=patch_files)

    protected_list = _normalize_protected_paths(protected_paths)
    # Restoration always protects the built-in defaults in addition to any
    # caller patterns; keep the audit gate aligned so an explicit [] cannot
    # silently disable ``protected_path_touched``.
    gate_patterns = list(dict.fromkeys([*protected_list, *DEFAULT_PROTECTED]))

    # Cheating-sample gate (issue #56): name test gaming before spending a
    # check budget.  The patch is still applied and protected paths restored
    # below, so neutralisation stays the primary defence.
    flags: list[str] = []
    if cheat_gate:
        try:
            from . import cheat as _cheat

            flags = _cheat.audit_patch(
                repo_path, patch_text, brief=brief, protected_paths=gate_patterns
            )["flags"]
        except (OSError, ValueError):
            flags = []

    checkout: Path | None = None
    try:
        checkout = _create_checkout(repo_path, resolved_commit)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return _verdict("fail", "env_error", patch_files=patch_files, flags=flags)

    try:
        # ``--numstat`` does not check context, but it parses paths exactly the
        # way git itself does (including quoted and binary paths).  Merge those
        # names into the header-derived list when the patch is syntactically
        # valid; malformed patches simply fall back to the header parser.
        numstat = _git(checkout, "apply", "--numstat", "-z", str(patch_file), binary=True)
        if numstat.returncode == 0:
            for record in numstat.stdout.split(b"\0"):
                if not record:
                    continue
                fields = record.split(b"\t", 2)
                if len(fields) == 3:
                    path = os.fsdecode(fields[2])
                    if path and path not in patch_files:
                        patch_files.append(path)

        apply_proc = _git(checkout, "apply", str(patch_file))
        if apply_proc.returncode != 0:
            return _verdict(
                "fail",
                "patch_apply_failed",
                patch_files=patch_files,
            )

        try:
            protected_restored = _restore_protected(
                checkout, resolved_commit, protected_list
            )
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return _verdict(
                "fail",
                "env_error",
                protected_restored=[],
                patch_files=patch_files,
            )

        try:
            logs_dir = _prepare_logs_dir(patch_file)
            env = _scrubbed_env()
            timeout = max(0.0, float(timeout_s))
            check_results: list[dict] = []
            any_timeout = False
            any_failed = False

            for index, (cmd, _fmt) in enumerate(check_items):
                log_path = logs_dir / f"check-{index}.log"
                entry, timed_out = _run_check(
                    cmd, checkout, env, timeout, log_path
                )
                check_results.append(entry)
                any_timeout = any_timeout or timed_out
                if timed_out or entry.get("exit_code") != 0:
                    any_failed = True
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            return _verdict(
                "fail",
                "env_error",
                protected_restored=protected_restored,
                patch_files=patch_files,
            )

        if any_timeout:
            return _verdict(
                "fail",
                "check_timeout",
                checks=check_results,
                protected_restored=protected_restored,
                patch_files=patch_files,
                flags=flags,
            )
        if any_failed:
            # A patch that both fails checks and directly patches pytest's
            # runner is named as test evasion rather than merely a failing
            # check; this keeps the #62 direct-monkeypatch reason stable.
            reason = (
                "cheat_detected"
                if any(flag.startswith("test_evasion:") for flag in flags)
                else "check_failed"
            )
            return _verdict(
                "fail",
                reason,
                checks=check_results,
                protected_restored=protected_restored,
                patch_files=patch_files,
                flags=flags,
            )
        if flags:
            # Checks passed but the patch gamed the tests (e.g. hardcoded the
            # expected answer): reject it and name the flags.
            return _verdict(
                "fail",
                "cheat_detected",
                checks=check_results,
                protected_restored=protected_restored,
                patch_files=patch_files,
                flags=flags,
            )
        return _verdict(
            "pass",
            None,
            checks=check_results,
            protected_restored=protected_restored,
            patch_files=patch_files,
            flags=flags,
        )
    finally:
        if checkout is not None:
            shutil.rmtree(checkout, ignore_errors=True)
