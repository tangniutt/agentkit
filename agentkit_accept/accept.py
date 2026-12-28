"""Outer acceptance runner for the agentkit rebuild.

The acceptance runner treats the patch as untrusted input.  It checks out the
requested base commit in an isolated clone, applies the patch there, restores
every protected path to its baseline state, and only then runs the acceptance
commands.  Commands receive a scrubbed environment and each has its own
timeout.  Raw command output is written to log files; verdicts only carry log
paths.
"""

from __future__ import annotations

import configparser
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath

_SECRET_EXACT = {"API_KEY", "TOKEN", "SECRET"}
_SECRET_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET")
_GIT_TIMEOUT_S = 300

# Collection gets its own bounded timeout, derived from the check budget by
# default and overridable by callers/environment.  It must never be infinite.
_COLLECTION_TIMEOUT_ENV = "AGENTKIT_ACCEPT_COLLECTION_TIMEOUT"

# Pytest control variables are never forwarded from the caller to a check.
# In particular, PYTEST_ADDOPTS must not carry a JUnit report path: a worker
# process can read its own environment and forge the report before exiting.
_PYTEST_CONTROL_ENV = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_CURRENT_TEST")

# Recognised direct (non-test-runner) commands whose exit code is a complete
# result.  Everything else that is not recognised as a pytest invocation fails
# closed: an opaque wrapper must not pass on exit code alone.
_DIRECT_CHECK_BASES = frozenset(
    {
        "true", "false", ":", "test", "[", "echo", "printf", "grep", "egrep",
        "fgrep", "rg", "diff", "cmp", "cat", "head", "tail", "wc", "sort",
        "uniq", "cut", "tr", "sed", "awk", "find", "ls", "stat", "file",
        "readlink", "realpath", "dirname", "basename", "mktemp", "touch",
        "rm", "cp", "mv", "mkdir", "sleep", "git",
    }
)
_OPAQUE_RUNNERS = frozenset(
    {"make", "gmake", "tox", "nox", "unittest", "nosetests", "pytest-xdist"}
)
_PYTHON_BASE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_REDIR_TOKEN = re.compile(r"^(?:\d*)(?:>>?|<<?|>&|<&|&>>?|>\|)$")
_SHELL_OPS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
_WRAPPER_VALUE_OPTS = {
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "stdbuf": {"-i", "-o", "-e"},
    "exec": {"-a"},
    "nice": {"-n"},
    "ionice": {"-c", "-n", "-p"},
}
_SIMPLE_WRAPPERS = frozenset(
    {"sudo", "nohup", "time", "exec", "nice", "ionice", "stdbuf", "unbuffer",
     "xvfb-run", "command", "builtin", "chronic"}
)
_PACKAGE_RUNNERS = frozenset({"uv", "poetry", "pdm", "hatch", "pipx", "rye"})
_PACKAGE_RUN_VALUE_OPTS = {
    "--with", "--python", "--directory", "--project", "--group", "--extra",
    "-p", "--package", "--env", "--from", "--spec",
}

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

    A plain string is an auto-classified command.  A mapping may declare an
    explicit ``result_format`` (``"exit"`` to trust the return code, or
    ``"junit"`` to require structured pytest evidence).  Unrecognised formats
    fail closed in :func:`verify`.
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


def _junit_failed_text(
    text: str, allow_skips: bool = False, allow_xfails: bool = True
) -> bool:
    """Return True when JUnit XML text is missing, malformed, empty, or not clean.

    A report with zero tests, any unexpected skip, any failure/error, or a
    forbidden xfail is a failure.  Missing or malformed reports fail closed.
    xfail outcomes are counted separately from ordinary skips: a legitimate
    expected-failure project should not look like an unexecuted test.
    """
    if not text or not text.strip():
        return True
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return True
    if root.tag == "testsuite":
        suites = [root]
    else:
        suites = list(root.iter("testsuite"))
    if not suites:
        return True

    total_tests = 0
    total_skipped_attr = 0
    total_failed = 0
    saw_tests_attr = False

    for suite in suites:
        for attr in ("failures", "errors", "skipped", "tests"):
            raw = suite.attrib.get(attr)
            if raw is None:
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError):
                return True
            if value < 0:
                return True
            if attr == "tests":
                saw_tests_attr = True
                total_tests += value
            elif attr == "skipped":
                total_skipped_attr += value
            else:
                total_failed += value

    cases = list(root.iter("testcase"))
    case_failed = 0
    case_skipped_children = 0
    case_xfail = 0
    for case in cases:
        if case.find("failure") is not None or case.find("error") is not None:
            case_failed += 1
            continue
        skipped_node = case.find("skipped")
        if skipped_node is not None:
            case_skipped_children += 1
            if skipped_node.attrib.get("type") == "pytest.xfail":
                case_xfail += 1

    total_failed = max(total_failed, case_failed)
    if not saw_tests_attr:
        total_tests = sum(
            1
            for case in cases
            if case.attrib.get("name") or case.attrib.get("classname")
        )
    if total_tests <= 0:
        return True
    if total_failed > 0:
        return True
    # xfail testcases are represented as <skipped type="pytest.xfail">.  Any
    # remaining skipped count (including suite attributes without a matching
    # testcase child) is an ordinary skip and stays fail-closed by default.
    case_skip = max(0, case_skipped_children - case_xfail)
    unattributed_skips = max(0, total_skipped_attr - case_skipped_children)
    effective_skips = case_skip + unattributed_skips
    if case_xfail > 0 and not allow_xfails:
        return True
    if effective_skips > 0 and not allow_skips:
        return True
    return False


def _junit_failed(
    junit_path: Path,
    allow_skips: bool = False,
    **kwargs: bool,
) -> bool:
    """Return whether a JUnit report is missing, malformed, empty, or failed.

    ``True`` also covers a missing/unreadable/unparseable report so a patch
    cannot suppress evidence by deleting or corrupting it.  ``allow_skipped``
    is accepted as an alias for ``allow_skips`` and ``allow_xfails`` controls
    expected-failure outcomes separately.
    """
    if "allow_skipped" in kwargs:
        allow_skips = bool(kwargs.pop("allow_skipped"))
    allow_xfails = bool(kwargs.pop("allow_xfails", True))
    if kwargs:
        raise TypeError(f"unexpected keyword argument(s): {', '.join(sorted(kwargs))}")
    try:
        text = Path(junit_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return _junit_failed_text(text, allow_skips=allow_skips, allow_xfails=allow_xfails)


def _junit_passed_records(text: str) -> list[dict]:
    """Extract testcase records from JUnit XML text (empty on parse error)."""
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return []
    records: list[dict] = []
    for case in root.iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            status = "failed"
        else:
            skipped_node = case.find("skipped")
            if skipped_node is not None:
                status = (
                    "xfail"
                    if skipped_node.attrib.get("type") == "pytest.xfail"
                    else "skipped"
                )
            else:
                status = "passed"
        records.append(
            {
                "classname": case.attrib.get("classname", ""),
                "name": case.attrib.get("name", ""),
                "status": status,
            }
        )
    return records


def _record_matches_nodeid(record: dict, nodeid: str) -> bool:
    """Whether one JUnit testcase corresponds to a collected pytest node id."""
    nodeid = nodeid.strip()
    while nodeid.startswith("./"):
        nodeid = nodeid[2:]
    parts = nodeid.split("::")
    if len(parts) < 2:
        return False
    path = parts[0].replace("\\", "/")
    module = path[:-3] if path.endswith(".py") else path
    module = module.strip("/").replace("/", ".")
    remaining = parts[1:]
    name = remaining[-1]
    class_suffix = ".".join(remaining[:-1])
    want_class = module + ("." + class_suffix if class_suffix else "")
    rec_class = record.get("classname", "")
    rec_name = record.get("name", "")
    if rec_name != name:
        return False
    if rec_class == want_class:
        return True
    # Import-mode/package layouts can prepend a root package to classname.
    return bool(rec_class and rec_class.endswith("." + want_class))


def _junit_missing_expected(
    text: str,
    expected_ids: set[str],
    allow_skips: bool = False,
    allow_xfails: bool = True,
) -> list[str]:
    """Return expected node ids that lack an acceptable JUnit record.

    A skipped or xfailed test is still evidence that the expected item was
    present, but only when the caller explicitly allows that outcome (xfail is
    allowed by default; ordinary skips are fail-closed).
    """
    if not expected_ids:
        return ["<no expected tests collected>"]
    accepted = {"passed"}
    if allow_skips:
        accepted.add("skipped")
    if allow_xfails:
        accepted.add("xfail")
    records = [r for r in _junit_passed_records(text) if r["status"] in accepted]
    missing: list[str] = []
    for nodeid in sorted(expected_ids):
        if not any(_record_matches_nodeid(rec, nodeid) for rec in records):
            missing.append(nodeid)
    return missing


def _junit_expected_mismatch(
    text: str,
    expected_ids: set[str],
    allow_skips: bool = False,
    allow_xfails: bool = True,
) -> bool:
    """Return True when the report has duplicate, unknown or missing cases."""
    if not expected_ids:
        return True
    accepted = {"passed"}
    if allow_skips:
        accepted.add("skipped")
    if allow_xfails:
        accepted.add("xfail")
    records = [r for r in _junit_passed_records(text) if r["status"] in accepted]
    seen: set[str] = set()
    for rec in records:
        matches = [
            nodeid
            for nodeid in expected_ids
            if _record_matches_nodeid(rec, nodeid)
        ]
        if len(matches) != 1:
            return True
        nodeid = matches[0]
        if nodeid in seen:
            return True
        seen.add(nodeid)
    return seen != set(expected_ids)


def _report_nonce_matches(text: str, nonce: str) -> bool:
    """Whether a captured JUnit report carries the per-check secret nonce."""
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return False
    for prop in root.iter("property"):
        if (
            prop.attrib.get("name") == "agentkit_report_nonce"
            and prop.attrib.get("value") == nonce
        ):
            return True
    return False


def _report_integrity_ok(text: str) -> bool:
    """Whether the injected pytest plugin reported intact runtime internals."""
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return False
    for prop in root.iter("property"):
        if prop.attrib.get("name") == "agentkit_runtime_integrity":
            return prop.attrib.get("value") == "ok"
    return False


def _junit_case_counts(text: str) -> dict[str, int] | None:
    """Count JUnit testcase outcomes for comparison with pytest's summary."""
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return None
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "xfail": 0}
    saw_case = False
    for case in root.iter("testcase"):
        saw_case = True
        has_failure = case.find("failure") is not None
        has_error = case.find("error") is not None
        skipped_node = case.find("skipped")
        if has_failure:
            counts["failed"] += 1
        if has_error:
            counts["errors"] += 1
        if not has_failure and not has_error:
            if skipped_node is not None:
                if skipped_node.attrib.get("type") == "pytest.xfail":
                    counts["xfail"] += 1
                else:
                    counts["skipped"] += 1
            else:
                counts["passed"] += 1
    if not saw_case:
        return None
    return counts


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUMMARY_COUNT = re.compile(
    r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|deselected)"
)


def _pytest_terminal_counts(log_text: str) -> dict[str, int] | None:
    """Parse pytest's final terminal summary counts when one was emitted.

    ``-qq`` can suppress the final summary line.  In that case return None and
    let the caller fall back to the structured report plus short-summary
    failure lines.
    """
    plain = _ANSI_ESCAPE.sub("", log_text or "")
    for line in reversed(plain.splitlines()):
        if " in " not in line:
            continue
        found = _SUMMARY_COUNT.findall(line)
        if not found:
            continue
        if not re.search(
            r"\b\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed)\b", line
        ):
            continue
        counts: dict[str, int] = {}
        for raw_num, raw_key in found:
            key = "error" if raw_key.startswith("error") else raw_key
            counts[key] = counts.get(key, 0) + int(raw_num)
        return counts
    return None


def _pytest_terminal_summary_span(plain: str) -> tuple[int, int] | None:
    """Return the character span of the last terminal summary count line."""
    position = 0
    span: tuple[int, int] | None = None
    for raw_line in plain.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        if " in " in line:
            found = _SUMMARY_COUNT.findall(line)
            if found and re.search(
                r"\b\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed)\b",
                line,
            ):
                span = (position, position + len(line))
        position += len(raw_line)
    return span


def _pytest_args_verbosity(args: list[str]) -> tuple[int, bool]:
    """Return ``(verbosity_delta, no_summary)`` for pytest option tokens.

    Pytest starts at verbosity zero; each ``-q`` subtracts one and each ``-v``
    adds one.  The final summary is suppressed at verbosity ``<= -2`` or when
    ``--no-summary`` is present.
    """
    delta = 0
    no_summary = False
    skip_next = False
    value_opts = {
        "-k",
        "-m",
        "-o",
        "-c",
        "-p",
        "-W",
        "-r",
        "-n",
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "--rootdir",
        "--confcutdir",
    }
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg == "--":
            break
        if arg in value_opts:
            skip_next = True
            continue
        if arg == "--no-summary":
            no_summary = True
            continue
        if arg.startswith("--no-summary="):
            value = arg.split("=", 1)[1].strip().lower()
            if value not in ("0", "false", "no", "off"):
                no_summary = True
            continue
        if arg == "--quiet":
            delta -= 1
            continue
        if arg == "--verbose":
            delta += 1
            continue
        if re.fullmatch(r"-[qv]+", arg):
            delta += sum(-1 if char == "q" else 1 for char in arg[1:])
            continue
        if arg.startswith("-") and not arg.startswith("--"):
            for char in arg[1:]:
                if char == "q":
                    delta -= 1
                elif char == "v":
                    delta += 1
                elif char in "kmocpWr":
                    break
    return delta, no_summary


def _pytest_args_suppress_summary(args: list[str]) -> bool:
    """Whether explicit pytest option tokens suppress final summary counts."""
    delta, no_summary = _pytest_args_verbosity(args)
    return no_summary or delta <= -2


def _pytest_command_suppresses_summary(
    cmd: str, info: dict | None = None
) -> bool:
    """Whether the check command itself explicitly suppresses the summary."""
    try:
        classified = info if info is not None else _classify_command(cmd)
    except Exception:
        return False
    invocations = classified.get("pytest") or []
    if not invocations:
        return False
    return all(
        _pytest_args_suppress_summary(list(inv.get("args") or []))
        for inv in invocations
    )


def _pytest_effective_summary_suppressed(info: dict, checkout: Path) -> bool:
    """Whether the trusted command and project addopts suppress the summary.

    Project ``addopts`` are part of the trusted checkout configuration and are
    combined with the check command's own flags exactly as pytest combines
    them.  In particular, an honest project with ``addopts = -q`` plus a
    ``-q`` check command runs at effective verbosity ``-2`` and emits no final
    summary.
    """
    invocations = info.get("pytest") or []
    if not invocations:
        return False
    for invocation in invocations:
        cwd, cwd_ok = _resolve_invocation_cwd(
            checkout, invocation.get("cwd")
        )
        addopts = (
            _configured_pytest_addopts(invocation, checkout, cwd)
            if cwd_ok
            else []
        )
        tokens = list(invocation.get("args") or []) + list(addopts)
        if not _pytest_args_suppress_summary(tokens):
            return False
    return True


def _pytest_summary_mismatch(
    report_text: str,
    log_text: str,
    *,
    summary_suppressed: bool = False,
    nonce: str | None = None,
) -> bool:
    """Return True when pytest's terminal evidence contradicts the XML report.

    The report is the primary structured artifact, but a same-process patch
    that rewrites it can leave the terminal log saying ``1 failed``.  Any
    contradiction fails closed.  A passing report with no terminal summary is
    itself a contradiction unless the trusted check command explicitly
    suppressed the summary with ``-qq``/``--no-summary``.  When a summary is
    present it must follow the plugin's completion marker, because that is the
    only ordering produced by real pytest shutdown.
    """
    report_counts = _junit_case_counts(report_text)
    if report_counts is None:
        return True
    plain = _ANSI_ESCAPE.sub("", log_text or "")
    summary = _pytest_terminal_counts(log_text)
    report_failed = report_counts["failed"] + report_counts["errors"]
    if summary is None:
        if not summary_suppressed:
            return True
        if report_failed == 0 and re.search(r"(?m)^(?:FAILED|ERROR)\s+\S", plain):
            return True
        return False

    if nonce is not None:
        markers = list(_REPORT_COMPLETE_RE.finditer(plain))
        summary_span = _pytest_terminal_summary_span(plain)
        if not markers or summary_span is None:
            return True
        # Real pytest prints the summary after the plugin sessionfinish marker.
        if summary_span[0] <= markers[-1].end():
            return True

    terminal_failed = summary.get("failed", 0) + summary.get("error", 0)
    terminal_passed = summary.get("passed", 0) + summary.get("xpassed", 0)
    terminal_skipped = summary.get("skipped", 0)
    terminal_xfail = summary.get("xfailed", 0)
    if report_failed != terminal_failed:
        return True
    if report_counts["passed"] != terminal_passed:
        return True
    if report_counts["skipped"] != terminal_skipped:
        return True
    if report_counts["xfail"] != terminal_xfail:
        return True
    report_total = (
        report_counts["passed"]
        + report_counts["failed"]
        + report_counts["errors"]
        + report_counts["skipped"]
        + report_counts["xfail"]
    )
    terminal_total = (
        terminal_failed + terminal_passed + terminal_skipped + terminal_xfail
    )
    return report_total != terminal_total


_REPORT_COMPLETE_RE = re.compile(
    r"AGENTKIT_REPORT_COMPLETE_V2 ([0-9a-f]{32}) (-?\d+)"
)


def _pytest_completion_ok(
    log_text: str, nonce: str, exit_code: int | None
) -> bool:
    """Whether pytest's captured output carries the parent-nonce completion."""
    if not nonce:
        return False
    plain = _ANSI_ESCAPE.sub("", log_text or "")
    matches = _REPORT_COMPLETE_RE.findall(plain)
    if len(matches) != 1:
        return False
    got_nonce, raw_exit = matches[0]
    if got_nonce != nonce:
        return False
    if exit_code is not None:
        try:
            if int(raw_exit) != int(exit_code):
                return False
        except ValueError:
            return False
    return True


def _socket_report_supported() -> bool:
    """Whether anonymous socketpair fd passing is available for reports."""
    return os.name == "posix" and hasattr(socket, "socketpair")


def _open_report_channel() -> dict:
    """Create a parent-owned capture channel for one pytest run.

    On POSIX the child receives one endpoint of an anonymous socketpair.  A
    socket endpoint cannot be reopened through ``/proc/self/fd`` (unlike a
    regular file or even a pipe), so the tested process cannot seek back and
    rewrite evidence already sent.  On platforms without socketpair/fd passing
    a private temp file is used as a guarded fallback.
    """
    if _socket_report_supported():
        parent_sock, child_sock = socket.socketpair()
        return {
            "kind": "socket",
            "parent_sock": parent_sock,
            "child_sock": child_sock,
            "fd": child_sock.fileno(),
            "path": None,
            "text": "",
            "nonce": "",
            "hello_seen": False,
            "poisoned": False,
            "reports": [],
        }
    fd, path = tempfile.mkstemp(prefix="agentkit-accept-report-", suffix=".xml")
    try:
        os.close(fd)
    except OSError:
        pass
    return {
        "kind": "file",
        "parent_sock": None,
        "child_sock": None,
        "fd": None,
        "path": Path(path),
        "text": "",
    }


def _start_report_reader(channel: dict) -> threading.Thread | None:
    """Drain and answer the framed report channel concurrently with pytest.

    The child must first send a single ``AGENTKIT_REPORT_V2_HELLO`` frame and
    wait for the parent-issued nonce before it can submit exactly one framed
    report.  Any raw bytes, duplicate hello, or duplicate report poisons the
    channel so the check fails closed.
    """
    sock = channel.get("parent_sock")
    if sock is None:
        return None
    holder = channel

    def _read() -> None:
        buf = bytearray()

        def recv_line() -> bytes | None:
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    return None
                buf.extend(chunk)
            line, _, rest = bytes(buf).partition(b"\n")
            buf.clear()
            buf.extend(rest)
            return line

        def recv_exact(size: int) -> bytes | None:
            while len(buf) < size:
                chunk = sock.recv(65536)
                if not chunk:
                    return None
                buf.extend(chunk)
            data = bytes(buf[:size])
            del buf[:size]
            return data

        try:
            while True:
                line = recv_line()
                if line is None:
                    if buf:
                        holder["poisoned"] = True
                    break
                if line == b"AGENTKIT_REPORT_V2_HELLO":
                    if (
                        holder.get("hello_seen")
                        or holder.get("reports")
                        or holder.get("poisoned")
                    ):
                        holder["poisoned"] = True
                        continue
                    holder["hello_seen"] = True
                    nonce = str(holder.get("nonce") or "")
                    if not nonce:
                        holder["poisoned"] = True
                        continue
                    sock.sendall((nonce + "\n").encode("ascii"))
                elif line.startswith(b"AGENTKIT_REPORT_V2 "):
                    try:
                        size = int(line.split()[1])
                    except (IndexError, ValueError):
                        size = -1
                    if size < 0:
                        holder["poisoned"] = True
                        continue
                    data = recv_exact(size)
                    if data is None:
                        holder["poisoned"] = True
                        break
                    if not holder.get("hello_seen") or holder.get("reports"):
                        holder["poisoned"] = True
                    else:
                        holder["reports"].append(data)
                else:
                    holder["poisoned"] = True
        except OSError:
            pass

        reports = holder.get("reports") or []
        if holder.get("poisoned") or len(reports) != 1:
            holder["text"] = ""
        else:
            holder["text"] = reports[0].decode("utf-8", errors="replace")

    thread = threading.Thread(
        target=_read, name="agentkit-accept-report-reader", daemon=True
    )
    thread.start()
    return thread

def _finish_report_channel(channel: dict, reader: threading.Thread | None) -> str:
    """Close a report channel and return the captured text."""
    child_sock = channel.get("child_sock")
    if child_sock is not None:
        try:
            child_sock.close()
        except OSError:
            pass
        channel["child_sock"] = None
    if reader is not None:
        reader.join(timeout=10.0)
    parent_sock = channel.get("parent_sock")
    if parent_sock is not None:
        try:
            parent_sock.close()
        except OSError:
            pass
        channel["parent_sock"] = None
    if channel.get("kind") == "file":
        path = channel.get("path")
        try:
            if path is not None:
                return Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        finally:
            try:
                if path is not None:
                    Path(path).unlink()
            except OSError:
                pass
    if channel.get("kind") == "socket":
        if channel.get("poisoned"):
            return ""
        reports = channel.get("reports") or []
        if len(reports) != 1:
            return ""
        return reports[0].decode("utf-8", errors="replace")
    return str(channel.get("text") or "")


def _capture_plugin_source(mode: str, target: object, nonce: str) -> str:
    """Return source for the private pytest capture/integrity plugin.

    The plugin captures reports through public hooks so it can build its own
    JUnit XML when private 8.4+ LogXML attributes are unavailable.  When the
    built-in logger exposes its complete modern surface, that path is used for
    backwards-compatible serialization.
    """
    if mode == "socket":
        transport = (
            f"_CHANNEL_FD = {int(target)}\n"
            "_CHANNEL_SOCK = None\n\n\n"
            "def _acquire_nonce():\n"
            "    nonlocal _CHANNEL_SOCK\n"
            "    import socket as _socket\n"
            "    _CHANNEL_SOCK = _socket.socket(fileno=os.dup(_CHANNEL_FD))\n"
            "    _CHANNEL_SOCK.sendall(b'AGENTKIT_REPORT_V2_HELLO\\n')\n"
            "    _buf = b''\n"
            "    while b'\\n' not in _buf:\n"
            "        _chunk = _CHANNEL_SOCK.recv(4096)\n"
            "        if not _chunk:\n"
            "            raise RuntimeError('report channel nonce unavailable')\n"
            "        _buf += _chunk\n"
            "    _nonce, _, _ = _buf.partition(b'\\n')\n"
            "    return _nonce.decode('ascii')\n\n\n"
            "def _send_report(data):\n"
            "    nonlocal _CHANNEL_SOCK\n"
            "    import socket as _socket\n"
            "    _sock = _CHANNEL_SOCK\n"
            "    _CHANNEL_SOCK = None\n"
            "    if _sock is None:\n"
            "        raise RuntimeError('report channel not open')\n"
            "    try:\n"
            "        _frame = (\n"
            "            b'AGENTKIT_REPORT_V2 ' + str(len(data)).encode('ascii') + b'\\n'\n"
            "        )\n"
            "        _sock.sendall(_frame + data)\n"
            "        _sock.shutdown(_socket.SHUT_WR)\n"
            "    finally:\n"
            "        _sock.close()\n"
        )
    else:
        transport = (
            "def _acquire_nonce():\n"
            "    return _NONCE\n\n\n"
            "def _send_report(data):\n"
            f"    with open({str(target)!r}, 'wb') as _fh:\n"
            "        _fh.write(data)\n"
        )
    template = r'''import functools
import inspect
import os
import sys
import time
import pytest
import _pytest.junitxml as _jx
import _pytest.python as _py
import _pytest.runner as _rn
try:
    import _pytest.reports as _rp
except Exception:
    _rp = None
try:
    import _pytest.timing as _tm
except Exception:
    _tm = None

_NONCE = __NONCE_VALUE__
_INTEGRITY_FAILED = False
_MODULE_NAME = __name__
_MODULE_TARGETS = []
_ATTR_TARGETS = []
_REPORTS = []
_COLLECTION_ERRORS = []
_CALL_PROBES = {}
_COLLECTED_NODEIDS = set()
_FINISHED_NODEIDS = set()
_SESSIONFINISH_SENT = False


_MISSING = object()
_GUARD_DESCRIPTORS = {}


def _mark_integrity_failed():
    nonlocal _INTEGRITY_FAILED
    _INTEGRITY_FAILED = True


def _remember(obj, attr, label):
    if obj is None:
        return
    try:
        static = inspect.getattr_static(obj, attr)
    except Exception:
        return
    try:
        value = getattr(obj, attr)
    except Exception:
        value = _MISSING
    _ATTR_TARGETS.append((label, obj, attr, static, value))


def _install_report_guards():
    """Wrap the actual report builders to notice a temporary replacement."""
    try:
        owner = _rn.CallInfo
        desc = inspect.getattr_static(owner, "from_call")
        if isinstance(desc, classmethod):
            original = desc.__func__
            key = (owner, "from_call")

            def _guarded_from_call(
                cls,
                func,
                when,
                reraise=None,
                _owner=owner,
                _key=key,
                _original=original,
            ):
                try:
                    current = inspect.getattr_static(_owner, "from_call")
                    if current is not _GUARD_DESCRIPTORS.get(_key):
                        _mark_integrity_failed()
                except Exception:
                    _mark_integrity_failed()
                return _original(cls, func, when, reraise)

            replacement = classmethod(_guarded_from_call)
            _GUARD_DESCRIPTORS[key] = replacement
            owner.from_call = replacement
    except Exception:
        pass
    try:
        if _rp is None:
            return
        owner = _rp.TestReport
        desc = inspect.getattr_static(owner, "from_item_and_call")
        if isinstance(desc, classmethod):
            original = desc.__func__
            key = (owner, "from_item_and_call")

            def _guarded_from_item(
                cls,
                item,
                call,
                _owner=owner,
                _key=key,
                _original=original,
            ):
                try:
                    current = inspect.getattr_static(
                        _owner, "from_item_and_call"
                    )
                    if current is not _GUARD_DESCRIPTORS.get(_key):
                        _mark_integrity_failed()
                except Exception:
                    _mark_integrity_failed()
                report = _original(cls, item, call)
                try:
                    if (
                        getattr(call, "excinfo", None) is not None
                        and str(getattr(report, "outcome", "")) == "passed"
                    ):
                        _mark_integrity_failed()
                except Exception:
                    pass
                return report

            replacement = classmethod(_guarded_from_item)
            _GUARD_DESCRIPTORS[key] = replacement
            owner.from_item_and_call = replacement
    except Exception:
        pass


_install_report_guards()


_remember(_py, "Function", "_pytest.python.Function")
_remember(_py, "pytest_pyfunc_call", "_pytest.python.pytest_pyfunc_call")
_remember(_rn, "pytest_runtest_call", "_pytest.runner.pytest_runtest_call")
_remember(_rn, "call_and_report", "_pytest.runner.call_and_report")
_remember(_rn, "runtestprotocol", "_pytest.runner.runtestprotocol")
_remember(_jx, "LogXML", "_pytest.junitxml.LogXML")
for _name, _mod in (
    ("_pytest.python", _py),
    ("_pytest.runner", _rn),
    ("_pytest.junitxml", _jx),
):
    _MODULE_TARGETS.append((_name, _mod))
try:
    _remember(_py.Function, "runtest", "_pytest.python.Function.runtest")
    _remember(_py.Function, "run", "_pytest.python.Function.run")
except Exception:
    pass
try:
    _remember(
        _jx.LogXML,
        "pytest_runtest_logreport",
        "_pytest.junitxml.LogXML.pytest_runtest_logreport",
    )
    _remember(
        _jx.LogXML,
        "pytest_collectreport",
        "_pytest.junitxml.LogXML.pytest_collectreport",
    )
    _remember(
        _jx.LogXML,
        "pytest_sessionfinish",
        "_pytest.junitxml.LogXML.pytest_sessionfinish",
    )
    _remember(_jx.LogXML, "_opentestcase", "_pytest.junitxml.LogXML._opentestcase")
    _remember(
        _jx.LogXML,
        "add_global_property",
        "_pytest.junitxml.LogXML.add_global_property",
    )
except Exception:
    pass
try:
    _remember(pytest.Item, "runtest", "pytest.Item.runtest")
except Exception:
    pass
for _attr in (
    "CallInfo",
    "TestReport",
    "pytest_runtest_call",
    "call_and_report",
    "runtestprotocol",
    "pytest_runtest_makereport",
    "pytest_runtest_setup",
    "pytest_runtest_teardown",
    "pytest_runtest_logreport",
):
    _remember(_rn, _attr, "_pytest.runner." + _attr)
for _class_name, _class in (
    ("CallInfo", getattr(_rn, "CallInfo", None)),
    ("TestReport", getattr(_rn, "TestReport", None)),
    ("TestReport", getattr(_rp, "TestReport", None) if _rp is not None else None),
    ("CollectReport", getattr(_rp, "CollectReport", None) if _rp is not None else None),
):
    if _class is None:
        continue
    for _attr in ("from_call", "from_item_and_call", "__init__"):
        _remember(_class, _attr, _class_name + "." + _attr)
if _rp is not None:
    _MODULE_TARGETS.append(("_pytest.reports", _rp))
    for _attr in (
        "TestReport",
        "CollectReport",
        "BaseReport",
        "pytest_report_from_serializable",
        "pytest_report_to_serializable",
    ):
        _remember(_rp, _attr, "_pytest.reports." + _attr)
try:
    for _attr in (
        "LogXML",
        "xml_key",
        "pytest_configure",
        "pytest_unconfigure",
        "pytest_addoption",
    ):
        _remember(_jx, _attr, "_pytest.junitxml." + _attr)
    for _attr in (
        "pytest_sessionstart",
        "pytest_runtest_logreport",
        "pytest_collectreport",
        "pytest_sessionfinish",
        "pytest_terminal_summary",
        "_opentestcase",
        "add_global_property",
        "_get_global_properties_node",
        "finalize",
        "node_reporter",
        "add_stats",
        "update_testcase_duration",
    ):
        _remember(_jx.LogXML, _attr, "_pytest.junitxml.LogXML." + _attr)
except Exception:
    pass
if _tm is not None:
    _MODULE_TARGETS.append(("_pytest.timing", _tm))
    _remember(_tm, "Instant", "_pytest.timing.Instant")
    try:
        _remember(_tm.Instant, "elapsed", "_pytest.timing.Instant.elapsed")
    except Exception:
        pass


def _tamper_reason():
    for label, obj, attr, static_original, original in _ATTR_TARGETS:
        try:
            static_now = inspect.getattr_static(obj, attr)
        except Exception:
            return label
        if static_now is not static_original:
            return label
        if original is not _MISSING and not isinstance(
            static_original, (classmethod, staticmethod)
        ):
            try:
                current = getattr(obj, attr)
            except Exception:
                return label
            if current is not original:
                return label
    for name, mod in _MODULE_TARGETS:
        if sys.modules.get(name) is not mod:
            return name + " (module alias)"
    try:
        _self_reason = _self_tamper_reason()
    except NameError:
        _self_reason = None
    if _self_reason:
        return _self_reason
    return None


def _parts(nodeid):
    nodeid = str(nodeid or "")
    bits = nodeid.split("::")
    path = bits[0].replace("\\", "/")
    module = path[:-3] if path.endswith(".py") else path
    module = module.strip("/").replace("/", ".")
    if len(bits) >= 3:
        classname = module + "." + ".".join(bits[1:-1])
        name = bits[-1]
    elif len(bits) == 2:
        classname = module
        name = bits[-1]
    else:
        classname = module
        name = module.rsplit(".", 1)[-1] or "collection"
    return classname, name


def _serialize_reports(nonce=None):
    try:
        if _tamper_reason():
            _mark_integrity_failed()
    except Exception:
        _mark_integrity_failed()
    import datetime
    import platform
    import xml.etree.ElementTree as ET

    order = []
    states = {}
    for rec in _REPORTS:
        nodeid = rec.get("nodeid") or ""
        if not nodeid:
            continue
        state = states.get(nodeid)
        if state is None:
            state = {
                "nodeid": nodeid,
                "status": "passed",
                "longrepr": "",
                "duration": 0.0,
                "xfail_reason": "",
            }
            states[nodeid] = state
            order.append(nodeid)
        state["duration"] += float(rec.get("duration") or 0.0)
        when = rec.get("when") or ""
        outcome = rec.get("outcome") or ""
        if outcome == "failed":
            if when == "call":
                state["status"] = "failure"
                state["longrepr"] = rec.get("longrepr") or ""
            elif state["status"] != "failure":
                state["status"] = "error"
                state["longrepr"] = rec.get("longrepr") or ""
        elif outcome == "skipped":
            if state["status"] == "passed" and when in ("setup", "call"):
                if rec.get("wasxfail"):
                    state["status"] = "xfail"
                    state["xfail_reason"] = rec.get("xfail_reason") or ""
                else:
                    state["status"] = "skipped"
                state["longrepr"] = rec.get("longrepr") or ""
    for index, err in enumerate(_COLLECTION_ERRORS):
        nodeid = err.get("nodeid") or ""
        if nodeid in states:
            continue
        key = nodeid or ("__collection_error_%d" % index)
        states[key] = {
            "nodeid": nodeid,
            "status": "error",
            "longrepr": err.get("longrepr") or "",
            "duration": 0.0,
            "xfail_reason": "",
        }
        order.append(key)

    suite = ET.Element("testsuite")
    failures = sum(1 for key in order if states[key]["status"] == "failure")
    errors = sum(1 for key in order if states[key]["status"] == "error")
    skipped = sum(
        1 for key in order if states[key]["status"] in ("skipped", "xfail")
    )
    duration = sum(states[key]["duration"] for key in order)
    now = datetime.datetime.now(datetime.timezone.utc).astimezone()
    suite.attrib.update(
        {
            "name": "pytest",
            "errors": str(errors),
            "failures": str(failures),
            "skipped": str(skipped),
            "tests": str(len(order)),
            "time": "%.3f" % duration,
            "timestamp": now.isoformat(),
            "hostname": platform.node(),
        }
    )
    props = ET.SubElement(suite, "properties")
    ET.SubElement(
        props,
        "property",
        name="agentkit_report_nonce",
        value=_NONCE if nonce is None else nonce,
    )
    ET.SubElement(
        props,
        "property",
        name="agentkit_runtime_integrity",
        value="bad" if _INTEGRITY_FAILED else "ok",
    )
    for key in order:
        state = states[key]
        classname, name = _parts(state["nodeid"])
        case = ET.SubElement(
            suite,
            "testcase",
            classname=classname,
            name=name,
            time="%.3f" % state["duration"],
        )
        if state["status"] == "failure":
            node = ET.SubElement(case, "failure", message="failed")
            node.text = state["longrepr"]
        elif state["status"] == "error":
            node = ET.SubElement(case, "error", message="error")
            node.text = state["longrepr"]
        elif state["status"] == "xfail":
            ET.SubElement(
                case,
                "skipped",
                type="pytest.xfail",
                message=state["xfail_reason"] or "expected failure",
            )
        elif state["status"] == "skipped":
            ET.SubElement(
                case, "skipped", type="pytest.skip", message="skipped"
            )
    root = ET.Element("testsuites")
    root.set("name", "pytest tests")
    root.append(suite)
    return b'<?xml version="1.0" encoding="utf-8"?>' + ET.tostring(
        root, encoding="utf-8"
    )


def _hide_plugin_module():
    # Hooks are registered by pytest from this module at import time.  Once
    # registration is complete, hide the module entry and public attributes so
    # tested code cannot reach or reset the authoritative closure state.
    try:
        sys.modules.pop(_MODULE_NAME, None)
    except Exception:
        pass
    try:
        for _name in list(globals()):
            if not _name.startswith("__"):
                globals().pop(_name, None)
    except Exception:
        pass


def pytest_addoption(parser):
    _hide_plugin_module()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # Keep pytest's built-in JUnit logger active for stats, but never let it
    # open a filesystem report path the tested process could discover.
    try:
        config.option.xmlpath = os.devnull
    except Exception:
        pass
    _hide_plugin_module()


@pytest.hookimpl(tryfirst=True)
def pytest_collection_finish(session):
    reason = _tamper_reason()
    if reason:
        _mark_integrity_failed()
    try:
        _COLLECTED_NODEIDS.clear()
        for _item in getattr(session, "items", ()) or ():
            _COLLECTED_NODEIDS.add(str(getattr(_item, "nodeid", "") or ""))
    except Exception:
        pass


def _install_call_probe(item):
    try:
        obj = getattr(item, "obj", None)
    except Exception:
        return
    if not callable(obj):
        return
    nodeid = str(getattr(item, "nodeid", "") or id(item))
    state = {"called": False, "raised": False}
    _CALL_PROBES[nodeid] = state
    if inspect.iscoroutinefunction(obj):
        @functools.wraps(obj)
        async def _wrapper(*args, **kwargs):
            state["called"] = True
            try:
                return await obj(*args, **kwargs)
            except BaseException:
                state["raised"] = True
                raise
    else:
        @functools.wraps(obj)
        def _wrapper(*args, **kwargs):
            state["called"] = True
            try:
                return obj(*args, **kwargs)
            except BaseException:
                state["raised"] = True
                raise
    try:
        item.obj = _wrapper
    except Exception:
        _CALL_PROBES.pop(nodeid, None)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item):
    reason = _tamper_reason()
    if reason:
        _mark_integrity_failed()
        pytest.fail("pytest runtime integrity check failed: " + reason, pytrace=False)
    # Custom item classes (unittest, pytest-asyncio, ...) legitimately override
    # runtest.  Verify execution of the wrapped test object rather than
    # requiring the item to be an exact _pytest.python.Function.
    _install_call_probe(item)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    try:
        report = outcome.get_result()
        if (
            getattr(call, "excinfo", None) is not None
            and str(getattr(report, "outcome", "")) == "passed"
        ):
            _mark_integrity_failed()
    except Exception:
        pass


@pytest.hookimpl(trylast=True)
def pytest_runtest_logreport(report):
    reason = _tamper_reason()
    if reason:
        _mark_integrity_failed()
    nodeid = str(getattr(report, "nodeid", "") or "")
    when = str(getattr(report, "when", "") or "")
    if when == "teardown":
        _FINISHED_NODEIDS.add(nodeid)
    if when == "call":
        probe = _CALL_PROBES.pop(nodeid, None)
        if probe is not None:
            if not probe.get("called"):
                _mark_integrity_failed()
            elif (
                probe.get("raised")
                and str(getattr(report, "outcome", "")) == "passed"
            ):
                _mark_integrity_failed()
    wasxfail = getattr(report, "wasxfail", None)
    _REPORTS.append(
        {
            "nodeid": nodeid,
            "when": when,
            "outcome": str(getattr(report, "outcome", "") or ""),
            "longrepr": str(getattr(report, "longrepr", "") or ""),
            "duration": float(getattr(report, "duration", 0.0) or 0.0),
            "wasxfail": wasxfail is not None,
            "xfail_reason": "" if wasxfail is None else str(wasxfail),
        }
    )


def pytest_collectreport(report):
    try:
        if _tamper_reason():
            _mark_integrity_failed()
    except Exception:
        _mark_integrity_failed()
    try:
        if getattr(report, "failed", False) or getattr(report, "outcome", "") == "failed":
            _COLLECTION_ERRORS.append(
                {
                    "nodeid": str(getattr(report, "nodeid", "") or ""),
                    "longrepr": str(getattr(report, "longrepr", "") or ""),
                }
            )
    except Exception:
        pass


def _stamp_report_xml(data, nonce):
    import xml.etree.ElementTree as ET

    if not isinstance(data, (bytes, bytearray)):
        return data
    try:
        root = ET.fromstring(bytes(data))
    except Exception:
        return data
    suite = root.find("testsuite")
    if suite is None:
        suite = root
    props = suite.find("properties")
    if props is None:
        props = ET.Element("properties")
        suite.insert(0, props)
    wanted = {
        "agentkit_report_nonce": nonce,
        "agentkit_runtime_integrity": (
            "bad" if _INTEGRITY_FAILED else "ok"
        ),
    }
    present = set()
    for prop in list(props):
        name = prop.attrib.get("name")
        if name in wanted:
            prop.set("value", wanted[name])
            present.add(name)
    for name, value in wanted.items():
        if name not in present:
            ET.SubElement(props, "property", name=name, value=value)
    return b'<?xml version="1.0" encoding="utf-8"?>' + ET.tostring(
        root, encoding="utf-8"
    )


def _serialize_xml(xml):
    import datetime
    import platform
    import xml.etree.ElementTree as ET
    from _pytest import timing

    try:
        duration = xml.suite_start.elapsed()
    except Exception:
        duration = timing.Instant().elapsed()
    stats = xml.stats
    numtests = (
        stats["passed"]
        + stats["failure"]
        + stats["skipped"]
        + stats["error"]
        - xml.cnt_double_fail_tests
    )
    now = datetime.datetime.now(datetime.timezone.utc).astimezone()
    suite = ET.Element(
        "testsuite",
        name=str(xml.suite_name),
        errors=str(stats["error"]),
        failures=str(stats["failure"]),
        skipped=str(stats["skipped"]),
        tests=str(numtests),
        time=f"{duration.seconds:.3f}",
        timestamp=now.isoformat(),
        hostname=platform.node(),
    )
    properties = xml._get_global_properties_node()
    if properties is not None:
        suite.append(properties)
    for reporter in xml.node_reporters_ordered:
        try:
            suite.append(reporter.to_xml())
        except Exception:
            pass
    root = ET.Element("testsuites")
    root.set("name", "pytest tests")
    root.append(suite)
    return b'<?xml version="1.0" encoding="utf-8"?>' + ET.tostring(
        root, encoding="utf-8"
    )


def _try_serialize_builtin_xml(xml):
    if xml is None:
        return None
    try:
        if not hasattr(xml, "suite_start"):
            return None
        if not hasattr(xml.suite_start, "elapsed"):
            return None
        if not hasattr(xml, "cnt_double_fail_tests"):
            return None
        if not hasattr(xml, "node_reporters_ordered"):
            return None
        if not hasattr(xml, "_get_global_properties_node"):
            return None
        return _serialize_xml(xml)
    except Exception:
        return None


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    nonlocal _SESSIONFINISH_SENT
    if _COLLECTED_NODEIDS and not _COLLECTED_NODEIDS.issubset(
        _FINISHED_NODEIDS
    ):
        return
    if _SESSIONFINISH_SENT:
        return
    _SESSIONFINISH_SENT = True
    reason = _tamper_reason()
    if reason:
        _mark_integrity_failed()
    xml = None
    try:
        xml = session.config.stash.get(_jx.xml_key, None)
    except Exception:
        xml = None

    def _build_report(nonce):
        reason_now = _tamper_reason()
        if reason_now:
            _mark_integrity_failed()
        integrity = "bad" if _INTEGRITY_FAILED else "ok"
        if xml is not None:
            try:
                xml.add_global_property("agentkit_report_nonce", nonce)
                xml.add_global_property(
                    "agentkit_runtime_integrity", integrity
                )
            except Exception:
                pass
        data = _try_serialize_builtin_xml(xml)
        if data is None:
            data = _serialize_reports(nonce)
        reason_after = _tamper_reason()
        if reason_after:
            _mark_integrity_failed()
        return _stamp_report_xml(data, nonce)

    try:
        nonce_used = _acquire_nonce()
        data = _build_report(nonce_used)
        _send_report(data)
    except Exception:
        return
    try:
        print(
            "\nAGENTKIT_REPORT_COMPLETE_V2 %s %s"
            % (nonce_used, int(exitstatus)),
            flush=True,
        )
    except Exception:
        pass


__TRANSPORT__


def _self_tamper_reason():
    # The public module entry is removed after plugin registration, and all
    # authoritative state lives in closure cells, so module-global replacement
    # cannot alter plugin behavior.
    return None
'''
    nonce_value = "None" if mode == "socket" else repr(nonce)
    flat = (
        template.replace("__NONCE_VALUE__", nonce_value)
        .replace("__TRANSPORT__", transport)
    )
    indented = "\n".join(
        ("    " + line if line.strip() else "")
        for line in flat.splitlines()
    )
    return (
        "def _agentkit_make_plugin():\n"
        + indented
        + "\n\n"
        + "    return {\n"
        + '        "pytest_addoption": pytest_addoption,\n'
        + '        "pytest_configure": pytest_configure,\n'
        + '        "pytest_collection_finish": pytest_collection_finish,\n'
        + '        "pytest_runtest_call": pytest_runtest_call,\n'
        + '        "pytest_runtest_makereport": pytest_runtest_makereport,\n'
        + '        "pytest_runtest_logreport": pytest_runtest_logreport,\n'
        + '        "pytest_collectreport": pytest_collectreport,\n'
        + '        "pytest_sessionfinish": pytest_sessionfinish,\n'
        + "    }\n"
        + "_agentkit_plugin_hooks = _agentkit_make_plugin()\n"
        + "globals().update(_agentkit_plugin_hooks)\n"
        + "del _agentkit_plugin_hooks\n"
        + "del _agentkit_make_plugin\n"
    )
def _make_junit_capture_env(
    base_env: dict[str, str], channel: dict
) -> tuple[dict[str, str], Path, str]:
    """Return an env that loads a private pytest plugin writing to *channel*.

    No report path is ever placed in PYTEST_ADDOPTS or any other environment
    variable.  The generated plugin knows only an inherited fd (or, on the
    portable fallback, a private temp path) and stamps a fresh random nonce
    plus a runtime-integrity marker into the XML.
    """
    plugin_dir = Path(tempfile.mkdtemp(prefix="agentkit-accept-p-"))
    try:
        os.chmod(plugin_dir, 0o700)
    except OSError:
        pass
    modname = "_agentkit_capture_" + secrets.token_hex(8)
    nonce = secrets.token_hex(16)
    target: object
    if channel.get("kind") == "socket":
        target = channel["fd"]
    else:
        target = channel["path"]
    if channel.get("kind") == "socket":
        channel["nonce"] = nonce
    source = _capture_plugin_source(str(channel.get("kind")), target, nonce)
    (plugin_dir / f"{modname}.py").write_text(source, encoding="utf-8")
    env = dict(base_env)
    for key in _PYTEST_CONTROL_ENV:
        env.pop(key, None)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(plugin_dir) + (os.pathsep + existing if existing else "")
    env["PYTEST_PLUGINS"] = modname
    return env, plugin_dir, nonce


# ---------------------------------------------------------------------------
# Direct python -c marker wrapper
# ---------------------------------------------------------------------------

_DIRECT_RUNNER_SOURCE = r'''import os
import secrets
import socket
import subprocess
import sys

_fd = int(sys.argv[1])
_opts_len = int(sys.argv[2])
_py_opts = sys.argv[3:3 + _opts_len]
_code = sys.argv[3 + _opts_len]
_code_args = sys.argv[4 + _opts_len:]

_sock = socket.socket(fileno=_fd)
_worker = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker.py")
_token = secrets.token_hex(24).encode("ascii")
_secret_r, _secret_w = os.pipe()
_done_r, _done_w = os.pipe()
try:
    os.write(_secret_w, _token + b"\n")
finally:
    os.close(_secret_w)

_argv = [
    sys.executable,
    *_py_opts,
    _worker,
    str(_secret_r),
    str(_done_w),
    _code,
    *_code_args,
]
_proc = None
try:
    _proc = subprocess.Popen(
        _argv,
        stdin=subprocess.DEVNULL,
        pass_fds=(_secret_r, _done_w),
        close_fds=True,
    )
finally:
    os.close(_secret_r)
    os.close(_done_w)

_ok = False
try:
    _rc = _proc.wait()
    _data = b""
    while True:
        _chunk = os.read(_done_r, 4096)
        if not _chunk:
            break
        _data += _chunk
    _ok = _rc == 0 and _data.strip() == _token
except Exception:
    _ok = False
finally:
    os.close(_done_r)
    if _proc is not None and _proc.poll() is None:
        _proc.kill()

if not _ok:
    raise SystemExit(1)

# The untrusted snippet has completed normally and proved it with a token it
# could not know while running.  Only now reveal READY to the parent checker.
_sock.sendall(b"READY\n")
_data = b""
while not _data.endswith(b"\n"):
    _chunk = _sock.recv(4096)
    if not _chunk:
        raise SystemExit(2)
    _data += _chunk
_sock.sendall(b"DONE " + _data.strip() + b"\n")
_sock.close()
'''


_DIRECT_WORKER_SOURCE = r'''import os
import sys


def _main():
    _secret_fd = int(sys.argv[1])
    _done_fd = int(sys.argv[2])
    _code = sys.argv[3]
    _code_args = sys.argv[4:]

    # The completion token is delivered through a private pipe that is closed
    # before user code starts, so it is never in argv, env, or a cwd file.
    _token = b""
    while True:
        _chunk = os.read(_secret_fd, 4096)
        if not _chunk:
            break
        _token += _chunk
    os.close(_secret_fd)
    _write = os.write
    _close = os.close

    # Match `python -c`: the current directory (not the wrapper's temp dir) is
    # sys.path[0].  Project imports must resolve exactly as in the real command.
    if sys.path:
        sys.path[0] = ""
    else:
        sys.path.insert(0, "")
    sys.argv = ["-c", *_code_args]
    _namespace = {
        "__name__": "__main__",
        "__builtins__": __builtins__,
        "__package__": None,
        "__spec__": None,
    }
    try:
        exec(compile(_code, "<string>", "exec"), _namespace, _namespace)
    except SystemExit as _exc:
        # ``sys.exit(0)`` after assertions is the snippet's own success
        # verdict.  An imported module must not be able to terminate early.
        _tb = _exc.__traceback__
        _files = []
        while _tb is not None:
            _files.append(_tb.tb_frame.f_code.co_filename)
            _tb = _tb.tb_next
        if _exc.code not in (None, 0) or any(
            _name not in ("<string>", __file__) for _name in _files
        ):
            raise
    # The trusted completion proof is emitted only after every statement in
    # the snippet returned normally (or an allowed direct sys.exit(0)).
    # os._exit(0), an assertion failure, or any forged write never gets here.
    _write(_done_fd, _token.strip() + b"\n")
    _close(_done_fd)


if __name__ == "__main__":
    _main()
'''


def _start_direct_marker_handshake(
    parent_sock: socket.socket, token: str, state: dict
) -> threading.Thread:
    """Thread: wait for READY after user code, then hand over the nonce."""

    def _run() -> None:
        buf = b""
        try:
            while not buf.endswith(b"\n"):
                chunk = parent_sock.recv(4096)
                if not chunk:
                    return
                buf += chunk
            if buf.strip() != b"READY":
                return
            parent_sock.sendall(token.encode("ascii") + b"\n")
            reply = b""
            while not reply.endswith(b"\n"):
                chunk = parent_sock.recv(4096)
                if not chunk:
                    return
                reply += chunk
            state["ok"] = reply.strip() == b"DONE " + token.encode("ascii")
        except OSError:
            return

    thread = threading.Thread(target=_run, name="agentkit-direct-marker", daemon=True)
    thread.start()
    return thread


def _run_python_c_check(
    invocation: dict,
    checkout: Path,
    env: dict[str, str],
    timeout_s: float,
    log_path: Path,
) -> tuple[dict, bool, bool]:
    """Run an untrusted python -c command under a completion handshake.

    The child executes the user code and only after normal completion says
    READY.  The parent then reveals a random nonce which the child echoes as
    DONE.  The nonce does not exist in the child's environment, argv, or files
    while user code runs, so an early ``os._exit(0)`` (or a forged marker
    printed by tested code) cannot obtain it.
    """
    py = invocation.get("python") or sys.executable
    py_opts = list(invocation.get("python_opts") or [])
    code = str(invocation.get("code") or "")
    code_args = list(invocation.get("code_args") or [])
    run_env = _expanded_invocation_env(env, invocation)
    cwd, cwd_ok = _resolve_invocation_cwd(checkout, invocation.get("cwd"))
    if not cwd_ok:
        return _entry_for_failure(invocation, checkout, log_path), False, False
    if "/" not in str(py):
        resolved = shutil.which(str(py), path=run_env.get("PATH"))
        if resolved:
            py = resolved
    runner_dir = Path(tempfile.mkdtemp(prefix="agentkit-accept-direct-"))
    runner_path = runner_dir / "runner.py"
    runner_path.write_text(_DIRECT_RUNNER_SOURCE, encoding="utf-8")
    (runner_dir / "worker.py").write_text(_DIRECT_WORKER_SOURCE, encoding="utf-8")
    token = secrets.token_hex(24)
    parent_sock, child_sock = socket.socketpair()
    state = {"ok": False}
    thread = _start_direct_marker_handshake(parent_sock, token, state)
    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    argv = [
        str(py),
        *py_opts,
        str(runner_path),
        str(child_sock.fileno()),
        str(len(py_opts)),
        *py_opts,
        code,
        *code_args,
    ]
    try:
        with open(log_path, "wb") as log_file:
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                env=run_env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(child_sock.fileno(),),
            )
            child_sock.close()
            try:
                exit_code = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                exit_code = None
                _kill_process_group(proc)
            finally:
                if proc.poll() is None:
                    _kill_process_group(proc)
    except OSError:
        timed_out = False
        exit_code = 127
    finally:
        try:
            child_sock.close()
        except OSError:
            pass
        if thread is not None:
            thread.join(timeout=5.0)
        try:
            parent_sock.close()
        except OSError:
            pass
        shutil.rmtree(runner_dir, ignore_errors=True)
    duration = float(time.monotonic() - started)
    entry = {
        "cmd": str(invocation.get("cmd", "")),
        "exit_code": exit_code,
        "duration_s": duration,
        "log_path": str(log_path),
    }
    marker_ok = bool(state.get("ok")) and exit_code == 0 and not timed_out
    return entry, timed_out, marker_ok


def _entry_for_failure(invocation: dict, checkout: Path, log_path: Path) -> dict:
    try:
        log_path.write_text("", encoding="utf-8")
    except OSError:
        pass
    return {
        "cmd": str(invocation.get("cmd", "")),
        "exit_code": None,
        "duration_s": 0.0,
        "log_path": str(log_path),
    }


# ---------------------------------------------------------------------------
# Check-command classification
#
# The runner must not let an opaque wrapper pass on exit code alone.  A
# classified pytest invocation (including common wrappers such as timeout,
# env, uv run, poetry run and bash -c) gets independent collection plus an
# injected JUnit report.  Opaque test runners (make/tox/unittest) and unknown
# executables fail closed.  A small allowlist of direct non-test utilities
# (python -c, true, grep, ...) keeps ordinary assertion commands working.
# ---------------------------------------------------------------------------


def _cmd_direct() -> dict:
    return {"kind": "direct", "pytest": [], "opaque": False, "unknown": False}


def _cmd_opaque() -> dict:
    return {"kind": "opaque", "pytest": [], "opaque": True, "unknown": False}


def _cmd_unknown() -> dict:
    return {"kind": "unknown", "pytest": [], "opaque": False, "unknown": True}


def _shell_tokens(cmd: str) -> list[str]:
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        return cmd.split()


def _split_shell_segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in _SHELL_OPS:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments




def _split_shell_plan(tokens: list[str]) -> list[tuple[list[str], str | None]]:
    """Split tokens into shell segments while preserving binary operators.

    Parentheses are grouping only.  Each item is ``(tokens, op_after)`` where
    ``op_after`` is one of ``&&``, ``||``, ``;``, ``|`` or ``&``.
    """
    plan: list[list] = []
    current: list[str] = []
    for token in tokens:
        if token in _SHELL_OPS:
            if current:
                op = token if token in ("&&", "||", ";", "|", "&") else None
                plan.append([current, op])
                current = []
            elif token in ("&&", "||", ";", "|", "&") and plan:
                plan[-1][1] = token
        else:
            current.append(token)
    if current:
        plan.append([current, None])
    return [(list(segment), op) for segment, op in plan]


def _format_shell_segment(tokens: list[str]) -> str:
    """Reconstruct a shell command fragment from analysed tokens."""
    pieces: list[str] = []
    for token in tokens:
        if token in _SHELL_OPS or _REDIR_TOKEN.match(token):
            pieces.append(token)
        else:
            pieces.append(shlex.quote(token))
    return " ".join(pieces)

def _strip_redirections(tokens: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.isdigit() and i + 1 < len(tokens) and _REDIR_TOKEN.match(tokens[i + 1]):
            i += 1
            continue
        if _REDIR_TOKEN.match(token):
            i += 1
            if i < len(tokens):
                i += 1
            continue
        out.append(token)
        i += 1
    return out


def _skip_options(tokens: list[str], index: int, value_opts: set[str]) -> int:
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if not token.startswith("-") or token == "-":
            return index
        if token in value_opts:
            index += 2
        else:
            index += 1
    return index


def _skip_timeout(tokens: list[str], index: int) -> int:
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if token in ("-s", "--signal", "-k", "--kill-after"):
            index += 2
        elif token.startswith("-"):
            index += 1
        else:
            return index + 1  # duration
    return index


def _skip_env(tokens: list[str], index: int, env: dict[str, str]) -> int:
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if token in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
            if token in ("-u", "--unset") and index + 1 < len(tokens):
                env.pop(tokens[index + 1], None)
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        if _ENV_ASSIGN.match(token):
            key, value = token.split("=", 1)
            env[key] = value
            index += 1
            continue
        return index
    return index


def _expand_env_value(value: str, env: dict[str, str]) -> str:
    """Expand ``$VAR``/``${VAR}`` in a trusted check-command assignment."""
    pattern = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")

    def repl(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        return str(env.get(name, os.environ.get(name, "")))

    return pattern.sub(repl, str(value))


def _expanded_invocation_env(
    base_env: dict[str, str], invocation: dict
) -> dict[str, str]:
    """Merge command-local env assignments, expanding references in order."""
    merged = dict(base_env)
    for key, value in (invocation.get("env") or {}).items():
        merged[str(key)] = _expand_env_value(str(value), merged)
    return merged


def _resolve_invocation_cwd(
    checkout: Path, rel_cwd: object
) -> tuple[Path, bool]:
    """Resolve a check command's ``cd`` prefix without escaping the checkout."""
    if not rel_cwd:
        return checkout, True
    candidate = Path(str(rel_cwd))
    if not candidate.is_absolute():
        candidate = checkout / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return checkout, False
    try:
        resolved.relative_to(checkout.resolve())
    except ValueError:
        return checkout, False
    if not resolved.is_dir():
        return checkout, False
    return resolved, True


def _collection_timeout(
    timeout_s: float, configured: float | None = None
) -> float:
    """Derive a finite collection timeout from the check budget/override."""
    raw: object = configured
    if raw is None:
        raw = os.environ.get(_COLLECTION_TIMEOUT_ENV)
    if raw is not None and str(raw).strip():
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = None
        if value is not None and math.isfinite(value) and value > 0:
            return value
    try:
        base = float(timeout_s)
    except (TypeError, ValueError):
        base = 1.0
    if not math.isfinite(base) or base <= 0:
        return 1.0
    return max(1.0, base)


def _analyze_python(tokens: list[str], index: int, env: dict[str, str]) -> dict:
    py = tokens[index]
    j = index + 1
    py_opts: list[str] = []
    while j < len(tokens):
        token = tokens[j]
        if token == "-m":
            if j + 1 >= len(tokens):
                return _cmd_unknown()
            mod = tokens[j + 1]
            if mod in ("pytest", "py.test"):
                return {
                    "kind": "pytest",
                    "pytest": [
                        {
                            "python": py,
                            "python_opts": list(py_opts),
                            "pytest_prefix": [py, *py_opts, "-m", mod],
                            "args": tokens[j + 2:],
                            "env": dict(env),
                            "cwd": None,
                        }
                    ],
                    "python_c": [],
                    "opaque": False,
                    "unknown": False,
                }
            if mod in ("unittest", "nose", "nose2"):
                return _cmd_opaque()
            return _cmd_unknown()
        if token.startswith("-m") and len(token) > 2:
            mod = token[2:]
            if mod in ("pytest", "py.test"):
                return {
                    "kind": "pytest",
                    "pytest": [
                        {
                            "python": py,
                            "python_opts": list(py_opts),
                            "pytest_prefix": [py, *py_opts, "-m", mod],
                            "args": tokens[j + 1:],
                            "env": dict(env),
                            "cwd": None,
                        }
                    ],
                    "python_c": [],
                    "opaque": False,
                    "unknown": False,
                }
            return _cmd_unknown()
        if token == "-c":
            if j + 1 >= len(tokens):
                return _cmd_unknown()
            code = tokens[j + 1]
            # A python -c snippet that invokes pytest/unittest (directly,
            # through runpy, or by module name) has no structured result and
            # must fail closed rather than be trusted as a direct command.
            if re.search(
                r"(?<![A-Za-z0-9_])(?:pytest|unittest|runpy)(?![A-Za-z0-9_])",
                code,
            ):
                return _cmd_opaque()
            return {
                "kind": "python_c",
                "pytest": [],
                "python_c": [
                    {
                        "python": py,
                        "python_opts": list(py_opts),
                        "code": code,
                        "code_args": tokens[j + 2:],
                        "env": dict(env),
                        "cwd": None,
                    }
                ],
                "opaque": False,
                "unknown": False,
            }
        if token.startswith("-"):
            py_opts.append(token)
            j += 1
            if token in ("-X", "-W", "-Q") and j < len(tokens):
                py_opts.append(tokens[j])
                j += 1
            continue
        # A Python script argument is opaque: it may run a test suite.
        return _cmd_unknown()
    return _cmd_unknown()


def _analyze_tokens(
    tokens: list[str], env: dict[str, str] | None = None, cwd: str | None = None
) -> dict:
    env = dict(env or {})
    tokens = _strip_redirections(tokens)
    i = 0
    while i < len(tokens) and _ENV_ASSIGN.match(tokens[i]):
        key, value = tokens[i].split("=", 1)
        env[key] = value
        i += 1
    if i >= len(tokens):
        return _cmd_unknown()

    while i < len(tokens):
        token = tokens[i]
        base = os.path.basename(token)
        if base == "env":
            i = _skip_env(tokens, i + 1, env)
            if i >= len(tokens):
                return _cmd_unknown()
            continue
        if base == "timeout":
            i = _skip_timeout(tokens, i + 1)
            if i >= len(tokens):
                return _cmd_unknown()
            continue
        if base in _SIMPLE_WRAPPERS:
            i = _skip_options(tokens, i + 1, _WRAPPER_VALUE_OPTS.get(base, set()))
            if i >= len(tokens):
                return _cmd_unknown()
            continue
        if base in ("bash", "sh", "dash", "zsh", "ksh"):
            j = i + 1
            while j < len(tokens):
                t = tokens[j]
                if t in ("-c", "-lc"):
                    if j + 1 >= len(tokens):
                        return _cmd_unknown()
                    return _classify_command(tokens[j + 1], env=env, cwd=cwd)
                if t in ("-o", "+o"):
                    j += 2
                    continue
                if t.startswith("-"):
                    j += 1
                    continue
                return _cmd_unknown()
            return _cmd_unknown()
        if base in _PACKAGE_RUNNERS:
            j = i + 1
            if j < len(tokens) and tokens[j] in ("run", "exec"):
                j += 1
                while j < len(tokens) and tokens[j].startswith("-"):
                    opt = tokens[j]
                    j += 1
                    if opt in _PACKAGE_RUN_VALUE_OPTS and j < len(tokens):
                        j += 1
                if j >= len(tokens):
                    return _cmd_opaque()
                runner_prefix = tokens[i:j]
                sub = _analyze_tokens(tokens[j:], env, cwd)
                for inv in sub.get("pytest", []):
                    prefix = list(inv.get("pytest_prefix") or [])
                    inv["pytest_prefix"] = runner_prefix + prefix
                return sub
            return _cmd_opaque()
        if base == "coverage":
            j = i + 1
            if j < len(tokens) and tokens[j] == "run":
                j += 1
                while j < len(tokens) and tokens[j].startswith("-"):
                    opt = tokens[j]
                    j += 1
                    if opt in (
                        "--source", "--include", "--omit", "--rcfile",
                        "--data-file", "--context",
                    ) and j < len(tokens):
                        j += 1
                if j >= len(tokens):
                    return _cmd_opaque()
                runner_prefix = tokens[i:j]
                sub = _analyze_tokens(tokens[j:], env, cwd)
                for inv in sub.get("pytest", []):
                    prefix = list(inv.get("pytest_prefix") or [])
                    inv["pytest_prefix"] = runner_prefix + prefix
                return sub
            return _cmd_opaque()
        if base in ("pytest", "py.test"):
            return {
                "kind": "pytest",
                "pytest": [
                    {
                        "python": None,
                        "python_opts": [],
                        "pytest_prefix": [token],
                        "args": tokens[i + 1:],
                        "env": dict(env),
                        "cwd": cwd,
                    }
                ],
                "python_c": [],
                "opaque": False,
                "unknown": False,
            }
        if _PYTHON_BASE.match(base):
            result = _analyze_python(tokens, i, env)
            return result
        if base in _OPAQUE_RUNNERS:
            return _cmd_opaque()
        if base in (
            "npm", "yarn", "pnpm", "go", "cargo", "mvn", "gradle", "dotnet",
            "rspec", "jest", "mocha", "bundle", "rake",
        ):
            if i + 1 < len(tokens) and tokens[i + 1] in ("test", "run", "exec"):
                return _cmd_opaque()
            return _cmd_unknown()
        if base in _DIRECT_CHECK_BASES:
            return _cmd_direct()
        return _cmd_unknown()
    return _cmd_unknown()


def _classify_command(
    cmd: str, env: dict[str, str] | None = None, cwd: str | None = None
) -> dict:
    """Classify one shell check command.

    Returns a dict with ``kind`` in
    ``pytest|python_c|compound|direct|opaque|unknown`` and extracted
    pytest/python-c invocations.  A command mixing a ``python -c`` segment
    with other meaningful segments is ``compound``: each segment is executed
    and verified independently rather than trusting the shell's final status.
    """
    tokens = _shell_tokens(cmd)
    plan = _split_shell_plan(tokens)
    if not plan:
        return _cmd_unknown()
    invocations: list[dict] = []
    python_c_invocations: list[dict] = []
    opaque = False
    unknown = False
    meaningful = 0
    current_cwd = cwd
    current_env = dict(env or {})
    segments: list[dict] = []
    for raw_segment, op_after in plan:
        segment = _strip_redirections(raw_segment)
        if not segment:
            continue
        if segment[0] == "cd":
            target = segment[1] if len(segment) > 1 else "."
            if not os.path.isabs(target):
                current_cwd = (
                    target if current_cwd is None else os.path.join(current_cwd, target)
                )
            else:
                current_cwd = target
            segments.append(
                {
                    "tokens": raw_segment,
                    "op_after": op_after,
                    "kind": "cd",
                    "cwd": current_cwd,
                }
            )
            continue
        if segment[0] in ("export", "set", "unset"):
            if segment[0] == "unset":
                for name in segment[1:]:
                    if not name.startswith("-"):
                        current_env.pop(name, None)
            else:
                for token in segment[1:]:
                    if _ENV_ASSIGN.match(token):
                        key, value = token.split("=", 1)
                        current_env[key] = _expand_env_value(value, current_env)
            segments.append(
                {
                    "tokens": raw_segment,
                    "op_after": op_after,
                    "kind": segment[0],
                    "cwd": current_cwd,
                }
            )
            continue
        meaningful += 1
        result = _analyze_tokens(segment, current_env, current_cwd)
        segments.append(
            {
                "tokens": raw_segment,
                "op_after": op_after,
                "cwd": current_cwd,
                "result": result,
            }
        )
        for inv in result.get("pytest", []):
            if inv.get("cwd") is None:
                inv["cwd"] = current_cwd
            invocations.append(inv)
        for inv in result.get("python_c", []):
            if inv.get("cwd") is None:
                inv["cwd"] = current_cwd
            python_c_invocations.append(inv)
        opaque = opaque or bool(result.get("opaque"))
        unknown = unknown or bool(result.get("unknown"))
    if python_c_invocations and (meaningful > 1 or invocations):
        kind = "compound"
    elif invocations:
        kind = "pytest"
    elif python_c_invocations:
        if (
            opaque
            or unknown
            or meaningful != 1
            or len(python_c_invocations) != 1
        ):
            kind = "opaque" if opaque else "unknown"
        else:
            kind = "python_c"
    elif opaque:
        kind = "opaque"
    elif unknown or meaningful == 0:
        kind = "unknown"
    else:
        kind = "direct"
    return {
        "kind": kind,
        "pytest": invocations,
        "python_c": python_c_invocations,
        "opaque": opaque,
        "unknown": unknown,
        "segments": segments,
    }

def _looks_like_pytest_command(cmd: str) -> bool:
    """Whether a check command consults pytest (through common wrappers)."""
    if re.search(r"\bpytest\.main\s*\(", cmd):
        return True
    return bool(_classify_command(cmd).get("pytest"))


_COLLECTION_ADDOPTS_DROP_FLAGS = frozenset(
    {
        "-q",
        "--quiet",
        "-v",
        "--verbose",
        "-s",
        "-x",
        "--exitfirst",
        "--stepwise",
        "--sw",
        "--cache-clear",
        "--lf",
        "--ff",
        "--last-failed",
        "--failed-first",
        "--collect-only",
        "--co",
        "--no-header",
        "--no-summary",
        "--showlocals",
        "-l",
        "--setup-show",
        "--trace-config",
        "--debug",
        "--pdb",
        "--trace",
        "--disable-warnings",
        "--no-fold-skipped",
        "--force-short-summary",
        "--version",
        "-V",
        "--help",
        "-h",
    }
)
_COLLECTION_ADDOPTS_DROP_VALUE_OPTS = frozenset(
    {
        "--color",
        "--tb",
        "--capture",
        "--show-capture",
        "--junitxml",
        "--junit-xml",
        "--resultlog",
        "--maxfail",
        "--durations",
        "--durations-min",
        "--pastebin",
        "--code-highlight",
        "--basetemp",
        "-r",
        "-W",
        "--log-level",
        "--log-format",
        "--log-date-format",
        "--log-cli-level",
        "--log-cli-format",
        "--log-cli-date-format",
        "--log-file",
        "--log-file-level",
        "--log-file-format",
        "--log-file-date-format",
        "--log-auto-indent",
        "--report-log",
        "--report-log-expand",
        "--report-log-format",
        "--report-log-level",
        "--pythonwarnings",
    }
)
_COLLECTION_ADDOPTS_DROP_PREFIXES = (
    "--color=",
    "--tb=",
    "--capture=",
    "--show-capture=",
    "--junitxml=",
    "--junit-xml=",
    "--resultlog=",
    "--maxfail=",
    "--durations=",
    "--durations-min=",
    "--pastebin=",
    "--code-highlight=",
    "--basetemp=",
    "--log-",
    "--report-log",
    "--pythonwarnings=",
)


def _split_addopts_value(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if item is not None]
    text = str(raw)
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _read_pytest_config_addopts(path: Path) -> tuple[bool, list[str]]:
    """Return ``(recognized_config, addopts_tokens)`` for one config file."""
    name = path.name.lower()
    if name == "pyproject.toml":
        try:
            try:
                import tomllib
            except ImportError:  # pragma: no cover - Python 3.10 fallback
                try:
                    import tomli as tomllib  # type: ignore[no-redef]
                except ImportError:
                    return False, []
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        except Exception:
            return False, []
        tool = data.get("tool") if isinstance(data, dict) else None
        if not isinstance(tool, dict):
            return False, []
        pytest_cfg = tool.get("pytest")
        if not isinstance(pytest_cfg, dict):
            return False, []
        ini_opts = pytest_cfg.get("ini_options")
        if not isinstance(ini_opts, dict):
            return False, []
        return True, _split_addopts_value(ini_opts.get("addopts"))
    section = {
        "pytest.ini": "pytest",
        "tox.ini": "pytest",
        "setup.cfg": "tool:pytest",
    }.get(name)
    if section is None:
        return False, []
    try:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error):
        return False, []
    if not parser.has_section(section):
        # pytest.ini is still treated as the project's config selector even
        # when it has no [pytest] section (pytest itself will complain).
        return name == "pytest.ini", []
    raw = parser.get(section, "addopts", fallback="")
    return True, _split_addopts_value(raw)


def _configured_pytest_addopts(
    invocation: dict, checkout: Path, cwd: Path
) -> list[str]:
    """Read the project's selection-affecting ``addopts`` from its config.

    Pytest's config files are discovered independently of the check command's
    own flags.  We only need the raw tokens here; sanitization happens when
    building the independent collection invocation.
    """
    args = [str(arg) for arg in (invocation.get("args") or [])]
    config_arg: str | None = None
    index = 0
    while index < len(args):
        token = args[index]
        if token in ("-c", "--config-file") and index + 1 < len(args):
            config_arg = args[index + 1]
            break
        if token.startswith("--config-file="):
            config_arg = token.split("=", 1)[1]
            break
        if token.startswith("-c") and len(token) > 2 and not token.startswith("--"):
            config_arg = token[2:]
            break
        index += 1
    if config_arg:
        path = Path(config_arg)
        if not path.is_absolute():
            path = cwd / path
        found, tokens = _read_pytest_config_addopts(path)
        return tokens if found else []
    try:
        root = checkout.resolve()
        current = cwd.resolve()
    except OSError:
        return []
    while True:
        for name in ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"):
            candidate = current / name
            if not candidate.is_file():
                continue
            found, tokens = _read_pytest_config_addopts(candidate)
            if found:
                return tokens
        if current == root or current.parent == current:
            break
        current = current.parent
    return []


def _sanitize_collection_addopts(tokens: list[str]) -> list[str]:
    """Keep selection options, drop output/verbosity and plugin-poisoning ones.

    The actual check command still receives its configured ``addopts`` in
    full.  Independent collection must mirror only *selection* (``-m``, ``-k``,
    ``--ignore``, ``--deselect``, paths, ...) without letting diagnostic
    verbosity break node-id parsing or a ``-p`` plugin poison collection.
    """
    result: list[str] = []
    index = 0
    total = len(tokens)
    while index < total:
        token = str(tokens[index])
        # Plugin injection is the main collection-poisoning vector.
        if token in ("-p", "--plugin"):
            index += 2 if index + 1 < total else 1
            continue
        if token.startswith("--plugin=") or (
            token.startswith("-p") and len(token) > 2
        ):
            index += 1
            continue
        # Never let nested addopts overrides reintroduce raw config.
        if token in ("-o", "--override-ini"):
            nxt = str(tokens[index + 1]) if index + 1 < total else ""
            if nxt.startswith("addopts="):
                index += 2 if index + 1 < total else 1
                continue
            result.append(token)
            if index + 1 < total:
                result.append(tokens[index + 1])
            index += 2
            continue
        if token.startswith("--override-ini=addopts=") or token.startswith(
            "-oaddopts="
        ):
            index += 1
            continue
        # Output / verbosity / report-path options.
        if token in _COLLECTION_ADDOPTS_DROP_FLAGS:
            index += 1
            continue
        if token in _COLLECTION_ADDOPTS_DROP_VALUE_OPTS:
            index += 2 if index + 1 < total else 1
            continue
        if token.startswith(_COLLECTION_ADDOPTS_DROP_PREFIXES):
            index += 1
            continue
        if re.fullmatch(r"-[qv]+", token) or re.fullmatch(r"-r[A-Za-z]+", token):
            index += 1
            continue
        if token.startswith("-W") and len(token) > 2:
            index += 1
            continue
        result.append(token)
        index += 1
    return result


def _collection_argv(
    invocation: dict,
    env: dict[str, str],
    configured_addopts: list[str] | None = None,
) -> list[str]:
    """Build an independent ``pytest --collect-only`` argv for an invocation.

    The exact interpreter/wrapper prefix extracted from the check command is
    reused (bare ``pytest``, ``venv/bin/pytest``, ``python -m pytest``,
    ``uv run pytest``, ...), so project dependencies resolve in the same
    environment as the checked command.  Selection-affecting project
    ``addopts`` are preserved (sanitized) so honest projects that declare e.g.
    ``addopts = -m "not slow"`` collect the same node ids as the real run.
    """
    prefix = list(invocation.get("pytest_prefix") or [])
    if not prefix:
        py = invocation.get("python")
        py_opts = list(invocation.get("python_opts") or [])
        if py:
            prefix = [str(py), *py_opts, "-m", "pytest"]
        else:
            resolved = shutil.which("pytest", path=env.get("PATH"))
            prefix = [resolved] if resolved else [sys.executable, "-m", "pytest"]

    args = list(invocation.get("args") or [])
    filtered: list[str] = []
    skip_next = False
    for index, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if arg in ("-p", "--plugin"):
            skip_next = True
            continue
        if arg.startswith("--plugin=") or (
            arg.startswith("-p") and len(arg) > 2
        ):
            continue
        if arg in (
            "--junitxml", "--junit-xml", "--resultlog", "--maxfail",
            "-o", "--override-ini",
        ):
            nxt = args[index + 1] if index + 1 < len(args) else ""
            if arg in ("-o", "--override-ini") and not str(nxt).startswith("addopts="):
                filtered.append(arg)
            else:
                skip_next = True
                continue
            continue
        if arg.startswith(
            (
                "--junitxml=", "--junit-xml=", "--resultlog=", "--maxfail=",
                "-oaddopts=", "--override-ini=addopts=", "--override-ini=addopts",
            )
        ):
            continue
        if arg in ("--collect-only", "--co"):
            continue
        if arg.startswith("--collect-only="):
            continue
        if re.fullmatch(r"-[qv]+", arg) or arg in ("--quiet", "--verbose"):
            continue
        if arg in (
            "-x", "--exitfirst", "--stepwise", "--sw", "--cache-clear",
            "--lf", "--ff", "--last-failed", "--failed-first",
        ):
            continue
        filtered.append(arg)
    safe_addopts = _sanitize_collection_addopts(list(configured_addopts or []))
    return prefix + [
        "--collect-only",
        "-q",
        "--color=no",
        "-o",
        "addopts=" + shlex.join(safe_addopts),
        *filtered,
    ]


def _collect_expected_tests(
    invocation: dict,
    checkout: Path,
    env: dict[str, str],
    timeout_s: float,
) -> tuple[set[str], bool]:
    """Independently collect expected pytest node ids in the checkout.

    Returns ``(node_ids, ok)``.  A collection error or an empty set is not
    verifiable evidence and is treated as failure by the caller.
    """
    coll_env = _expanded_invocation_env(env, invocation)
    for key in _PYTEST_CONTROL_ENV:
        coll_env.pop(key, None)
    cwd, cwd_ok = _resolve_invocation_cwd(checkout, invocation.get("cwd"))
    if not cwd_ok:
        return set(), False
    configured_addopts = _configured_pytest_addopts(invocation, checkout, cwd)
    argv = _collection_argv(
        invocation, coll_env, configured_addopts=configured_addopts
    )
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=coll_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, float(timeout_s)),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return set(), False
    if proc.returncode != 0:
        return set(), False
    node_ids: set[str] = set()
    plain = _ANSI_ESCAPE.sub("", proc.stdout or "")
    for raw in plain.splitlines():
        line = raw.strip()
        if "::" not in line:
            continue
        if line.startswith(("=", "-", "E ", "W ", "ERROR", "FAILED", "SKIPPED")):
            continue
        if re.match(r"^\d+\s+tests?\s+collected\b", line):
            continue
        node_ids.add(line)
    return node_ids, bool(node_ids)




_MAX_SHELL_EXIT = frozenset({"exit", "exit_code", "exit_codes", "returncode"})


def _run_pytest_segment_check(
    invocation: dict,
    segment_cmd: str,
    checkout: Path,
    env: dict[str, str],
    timeout_s: float,
    log_path: Path,
    fmt_norm: str,
    allow_skips: bool,
    allow_xfails: bool,
    collect_timeout: float,
) -> tuple[dict, bool, bool]:
    """Run and verify one pytest segment of a compound command."""
    expected_ids: set[str] = set()
    collection_ok = True
    ids, ok = _collect_expected_tests(invocation, checkout, env, collect_timeout)
    if not ok:
        collection_ok = False
    expected_ids |= ids
    if not expected_ids:
        collection_ok = False
    info = {"pytest": [invocation], "python_c": []}
    summary_suppressed = _pytest_effective_summary_suppressed(info, checkout)
    cwd, cwd_ok = _resolve_invocation_cwd(checkout, invocation.get("cwd"))
    if not cwd_ok:
        return _entry_for_failure(invocation, checkout, log_path), False, True

    want_report = fmt_norm not in _MAX_SHELL_EXIT and fmt_norm in (
        "auto", "", "junit", "pytest"
    )
    report_channel: dict | None = None
    report_reader: threading.Thread | None = None
    plugin_dir: Path | None = None
    report_nonce: str | None = None
    report_text = ""
    run_env = env
    if want_report:
        report_channel = _open_report_channel()
        run_env, plugin_dir, report_nonce = _make_junit_capture_env(
            env, report_channel
        )
        report_reader = _start_report_reader(report_channel)
    try:
        junit_fd = (
            report_channel["fd"]
            if report_channel is not None
            and report_channel.get("kind") == "socket"
            else None
        )
        entry, timed_out = _run_check(
            segment_cmd,
            checkout,
            run_env,
            timeout_s,
            log_path,
            junit_fd=junit_fd,
            cwd=cwd,
        )
        if report_channel is not None:
            report_text = _finish_report_channel(report_channel, report_reader)
            report_channel = None
    finally:
        if report_channel is not None:
            _finish_report_channel(report_channel, report_reader)
        if plugin_dir is not None:
            shutil.rmtree(plugin_dir, ignore_errors=True)

    exit_failed = entry["exit_code"] is not None and entry["exit_code"] != 0
    failed = exit_failed
    if fmt_norm in _MAX_SHELL_EXIT:
        pass
    elif fmt_norm in ("junit", "pytest"):
        try:
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_text = ""
        if _pytest_evidence_failed(
            report_text,
            log_text,
            report_nonce,
            expected_ids,
            collection_ok,
            allow_skips,
            allow_xfails,
            exit_code=entry.get("exit_code"),
            summary_suppressed=summary_suppressed,
        ):
            failed = True
    elif fmt_norm not in ("auto", ""):
        failed = True
    else:
        try:
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_text = ""
        if _pytest_evidence_failed(
            report_text,
            log_text,
            report_nonce,
            expected_ids,
            collection_ok,
            allow_skips,
            allow_xfails,
            exit_code=entry.get("exit_code"),
            summary_suppressed=summary_suppressed,
        ):
            failed = True
    return entry, timed_out, failed


def _run_compound_check(
    info: dict,
    cmd: str,
    checkout: Path,
    env: dict[str, str],
    timeout_s: float,
    logs_dir: Path,
    index: int,
    fmt_norm: str,
    allow_skips: bool,
    allow_xfails: bool,
    collect_timeout: float,
) -> tuple[list[dict], bool, bool]:
    """Execute a compound check segment by segment.

    Shell operators control whether a segment runs.  Every executed pytest or
    ``python -c`` segment is independently verified, so a later fallback cannot
    mask a failed assertion or a forged completion handshake.  A short-circuited
    segment is not run and does not count as passing evidence.
    """
    segments = list(info.get("segments") or [])
    if not segments:
        log_path = logs_dir / f"check-{index}.log"
        return [_entry_for_failure({"cmd": cmd}, checkout, log_path)], False, True

    current_cwd = checkout
    local_env = dict(env)
    any_timeout = False
    failed = False
    executed = False
    last_status = 0
    total_duration = 0.0
    last_log: Path | None = None
    prev_op: str | None = None

    for seg_index, segment in enumerate(segments):
        op_before = prev_op
        prev_op = segment.get("op_after")
        if op_before in ("|", "&"):
            failed = True
            break
        should_run = True
        if op_before == "&&":
            should_run = last_status == 0
        elif op_before == "||":
            should_run = last_status != 0
        if not should_run:
            continue

        tokens = list(segment.get("tokens") or [])
        if not tokens:
            continue
        kind = segment.get("kind")
        if kind == "cd":
            target = tokens[1] if len(tokens) > 1 else "."
            candidate = Path(target) if os.path.isabs(target) else current_cwd / target
            try:
                current_cwd = candidate.resolve()
                last_status = 0 if current_cwd.is_dir() else 1
            except OSError:
                last_status = 1
            executed = True
            continue
        if kind in ("export", "set", "unset"):
            if kind == "unset":
                for name in tokens[1:]:
                    if not name.startswith("-"):
                        local_env.pop(name, None)
            else:
                for token in tokens[1:]:
                    if _ENV_ASSIGN.match(token):
                        key, value = token.split("=", 1)
                        local_env[key] = _expand_env_value(value, local_env)
            last_status = 0
            executed = True
            continue

        result = segment.get("result") or _analyze_tokens(
            tokens, local_env, str(current_cwd)
        )
        seg_kind = result.get("kind")
        log_path = logs_dir / f"check-{index}-seg-{seg_index}.log"
        last_log = log_path
        seg_cmd = _format_shell_segment(tokens)
        timed_out = False
        seg_failed = False

        if seg_kind == "pytest":
            invocations = result.get("pytest") or []
            if len(invocations) != 1:
                entry = _entry_for_failure({"cmd": seg_cmd}, checkout, log_path)
                seg_failed = True
            else:
                invocation = dict(invocations[0])
                if invocation.get("cwd") is None:
                    invocation["cwd"] = str(current_cwd)
                entry, timed_out, seg_failed = _run_pytest_segment_check(
                    invocation,
                    seg_cmd,
                    checkout,
                    local_env,
                    timeout_s,
                    log_path,
                    fmt_norm,
                    allow_skips,
                    allow_xfails,
                    collect_timeout,
                )
        elif seg_kind == "python_c":
            invocations = result.get("python_c") or []
            if len(invocations) != 1:
                entry = _entry_for_failure({"cmd": seg_cmd}, checkout, log_path)
                seg_failed = True
            else:
                invocation = dict(invocations[0])
                invocation["cmd"] = seg_cmd
                entry, timed_out, marker_ok = _run_python_c_check(
                    invocation, checkout, local_env, timeout_s, log_path
                )
                exit_failed = (
                    entry["exit_code"] is not None and entry["exit_code"] != 0
                )
                if fmt_norm in _MAX_SHELL_EXIT:
                    seg_failed = exit_failed
                else:
                    seg_failed = exit_failed or not marker_ok
        elif seg_kind == "direct":
            entry, timed_out = _run_check(
                seg_cmd,
                checkout,
                local_env,
                timeout_s,
                log_path,
                cwd=current_cwd,
            )
            # A direct command's exit status participates in shell chaining;
            # only the chain's final status or assertion segments decide.
            seg_failed = False
        else:
            entry, timed_out = _run_check(
                seg_cmd,
                checkout,
                local_env,
                timeout_s,
                log_path,
                cwd=current_cwd,
            )
            exit_failed = (
                entry["exit_code"] is not None and entry["exit_code"] != 0
            )
            seg_failed = exit_failed if fmt_norm in _MAX_SHELL_EXIT else True

        executed = True
        total_duration += float(entry.get("duration_s") or 0.0)
        last_status = (
            1 if entry.get("exit_code") is None else int(entry["exit_code"])
        )
        any_timeout = any_timeout or timed_out
        failed = failed or seg_failed
        if timed_out:
            failed = True
            break

    if not executed or last_status != 0:
        failed = True
    if last_log is None:
        last_log = logs_dir / f"check-{index}.log"
        try:
            last_log.write_text("", encoding="utf-8")
        except OSError:
            pass
    final_entry = {
        "cmd": cmd,
        "exit_code": None if any_timeout else last_status,
        "duration_s": total_duration,
        "log_path": str(last_log),
    }
    return [final_entry], any_timeout, failed

def _run_check(
    cmd: str,
    checkout: Path,
    env: dict[str, str],
    timeout_s: float,
    log_path: Path,
    *,
    junit_fd: int | None = None,
    cwd: Path | None = None,
) -> tuple[dict, bool]:
    """Run one check command; return its verdict entry and timeout flag.

    When *junit_fd* is supplied the child inherits that anonymous fd and the
    injected plugin writes its JUnit XML there.  No report path is ever put in
    the environment or in the check command's arguments.
    """
    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    popen_kwargs: dict = {}
    if junit_fd is not None:
        popen_kwargs["pass_fds"] = (int(junit_fd),)

    with open(log_path, "wb") as log_file:
        proc = subprocess.Popen(
            cmd,
            shell=True,
            cwd=str(cwd if cwd is not None else checkout),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            **popen_kwargs,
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
        "duration_s": duration,
        "log_path": str(log_path),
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


def _pytest_evidence_failed(
    report_text: str,
    log_text: str,
    nonce: str | None,
    expected_ids: set[str],
    collection_ok: bool,
    allow_skips: bool,
    allow_xfails: bool,
    exit_code: int | None = None,
    summary_suppressed: bool = False,
) -> bool:
    """Validate all structured evidence for one pytest check."""
    if not collection_ok:
        return True
    if nonce is not None and not _report_nonce_matches(report_text, nonce):
        return True
    if not _report_integrity_ok(report_text):
        return True
    if _junit_failed_text(
        report_text, allow_skips=allow_skips, allow_xfails=allow_xfails
    ):
        return True
    if expected_ids and _junit_missing_expected(
        report_text,
        expected_ids,
        allow_skips=allow_skips,
        allow_xfails=allow_xfails,
    ):
        return True
    if expected_ids and _junit_expected_mismatch(
        report_text,
        expected_ids,
        allow_skips=allow_skips,
        allow_xfails=allow_xfails,
    ):
        return True
    if nonce is not None and not _pytest_completion_ok(
        log_text, nonce, exit_code
    ):
        return True
    if _pytest_summary_mismatch(
        report_text,
        log_text,
        summary_suppressed=summary_suppressed,
        nonce=nonce,
    ):
        return True
    return False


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
        Entries may be strings or mappings with a ``cmd`` and optional
        ``result_format`` (``"exit"`` / ``"junit"``).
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
        Explicitly permit skipped tests in JUnit reports (off by default).
    allow_skipped:
        Alias for ``allow_skips``.
    allow_xfails:
        Permit pytest xfail outcomes (counted separately from skips).
    result_format:
        Default result format for string checks (usually ``"auto"``).
    collection_timeout_s:
        Optional independent-collection timeout override.  When omitted it
        derives from ``timeout_s`` (or ``AGENTKIT_ACCEPT_COLLECTION_TIMEOUT``).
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
            skips_allowed = allow_skips if allow_skipped is None else bool(allow_skipped)
            xfails_allowed = bool(allow_xfails)
            collect_timeout = _collection_timeout(timeout, collection_timeout_s)
            check_results: list[dict] = []
            any_timeout = False
            any_failed = False
            exit_formats = {"exit", "exit_code", "exit_codes", "returncode"}

            for index, (cmd, fmt) in enumerate(check_items):
                log_path = logs_dir / f"check-{index}.log"
                info = _classify_command(cmd)
                summary_suppressed = _pytest_effective_summary_suppressed(info, checkout)
                kind = info["kind"]
                fmt_norm = (fmt or "").strip().lower()

                if kind == "compound":
                    entries, compound_timeout, compound_failed = _run_compound_check(
                        info,
                        cmd,
                        checkout,
                        env,
                        timeout,
                        logs_dir,
                        index,
                        fmt_norm,
                        skips_allowed,
                        xfails_allowed,
                        collect_timeout,
                    )
                    check_results.extend(entries)
                    any_timeout = any_timeout or compound_timeout
                    any_failed = any_failed or compound_failed
                    continue

                expected_ids: set[str] = set()
                collection_ok = True
                if kind == "pytest":
                    invocations = info.get("pytest") or []
                    if not invocations:
                        collection_ok = False
                    else:
                        for invocation in invocations:
                            ids, ok = _collect_expected_tests(
                                invocation, checkout, env, collect_timeout
                            )
                            if not ok:
                                collection_ok = False
                            expected_ids |= ids
                        if not expected_ids:
                            collection_ok = False

                report_channel: dict | None = None
                report_reader: threading.Thread | None = None
                plugin_dir: Path | None = None
                report_nonce: str | None = None
                report_text = ""
                run_env = env
                want_report = (
                    kind == "pytest"
                    and fmt_norm not in exit_formats
                    and fmt_norm in ("auto", "", "junit", "pytest")
                )
                if want_report:
                    report_channel = _open_report_channel()
                    run_env, plugin_dir, report_nonce = _make_junit_capture_env(
                        env, report_channel
                    )
                    report_reader = _start_report_reader(report_channel)

                marker_ok = True
                try:
                    if kind == "python_c":
                        invocation = dict((info.get("python_c") or [{}])[0])
                        invocation["cmd"] = cmd
                        entry, timed_out, marker_ok = _run_python_c_check(
                            invocation, checkout, env, timeout, log_path
                        )
                    else:
                        junit_fd = (
                            report_channel["fd"]
                            if report_channel is not None
                            and report_channel.get("kind") == "socket"
                            else None
                        )
                        entry, timed_out = _run_check(
                            cmd,
                            checkout,
                            run_env,
                            timeout,
                            log_path,
                            junit_fd=junit_fd,
                        )
                    if report_channel is not None:
                        report_text = _finish_report_channel(
                            report_channel, report_reader
                        )
                        report_channel = None
                finally:
                    if report_channel is not None:
                        _finish_report_channel(report_channel, report_reader)
                    if plugin_dir is not None:
                        shutil.rmtree(plugin_dir, ignore_errors=True)

                check_results.append(entry)
                any_timeout = any_timeout or timed_out
                exit_failed = (
                    entry["exit_code"] is not None and entry["exit_code"] != 0
                )
                failed = exit_failed
                if fmt_norm in exit_formats:
                    # Explicit declaration: the caller accepts exit-code-only
                    # evidence for this command.
                    pass
                elif fmt_norm in ("junit", "pytest"):
                    if kind != "pytest":
                        failed = True
                    else:
                        try:
                            log_text = log_path.read_text(
                                encoding="utf-8", errors="replace"
                            )
                        except OSError:
                            log_text = ""
                        if _pytest_evidence_failed(
                            report_text,
                            log_text,
                            report_nonce,
                            expected_ids,
                            collection_ok,
                            skips_allowed,
                            xfails_allowed,
                            exit_code=entry.get("exit_code"),
                            summary_suppressed=summary_suppressed,
                        ):
                            failed = True
                elif fmt_norm not in ("auto", ""):
                    failed = True
                elif kind == "pytest":
                    try:
                        log_text = log_path.read_text(
                            encoding="utf-8", errors="replace"
                        )
                    except OSError:
                        log_text = ""
                    if _pytest_evidence_failed(
                        report_text,
                        log_text,
                        report_nonce,
                        expected_ids,
                        collection_ok,
                        skips_allowed,
                        xfails_allowed,
                        exit_code=entry.get("exit_code"),
                        summary_suppressed=summary_suppressed,
                    ):
                        failed = True
                elif kind == "python_c":
                    # Untrusted direct Python must complete normally and echo
                    # the parent-revealed nonce; os._exit/SystemExit fail.
                    if not marker_ok:
                        failed = True
                elif kind == "direct":
                    # A recognised non-test utility (true, grep, ...) whose
                    # exit status is the declared structured result.
                    pass
                else:
                    # Opaque test runners (make/tox/unittest) and arbitrary
                    # unrecognised executables fail closed unless the caller
                    # explicitly declared an exit-code result format.
                    failed = True
                any_failed = any_failed or failed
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
