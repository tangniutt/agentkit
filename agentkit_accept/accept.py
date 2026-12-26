"""Outer acceptance runner for the agentkit rebuild.

The acceptance runner treats the patch as untrusted input.  It checks out the
requested base commit in an isolated clone, applies the patch there, restores
every protected path to its baseline state, and only then runs the acceptance
commands.  Commands receive a scrubbed environment and each has its own
timeout.  Raw command output is written to log files; verdicts only carry log
paths.
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath

_SECRET_EXACT = {"API_KEY", "TOKEN", "SECRET"}
_SECRET_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET")
_GIT_TIMEOUT_S = 300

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


def _junit_failed_text(text: str, allow_skips: bool = False) -> bool:
    """Return True when JUnit XML text is missing, malformed, empty, or not clean.

    A report with zero tests, any skipped test (unless explicitly allowed), or
    any failure/error is a failure.  Missing or malformed reports fail closed.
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
    total_skipped = 0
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
                total_skipped += value
            else:
                total_failed += value

    cases = list(root.iter("testcase"))
    for case in cases:
        if case.find("failure") is not None or case.find("error") is not None:
            total_failed += 1
        if case.find("skipped") is not None:
            total_skipped += 1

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
    if total_skipped > 0 and not allow_skips:
        return True
    return False


def _junit_failed(
    junit_path: Path, allow_skips: bool = False, **kwargs: bool
) -> bool:
    """Return whether a JUnit report is missing, malformed, empty, or failed.

    ``True`` also covers a missing/unreadable/unparseable report so a patch
    cannot suppress evidence by deleting or corrupting it.  ``allow_skipped``
    is accepted as an alias for ``allow_skips``.
    """
    if "allow_skipped" in kwargs:
        allow_skips = bool(kwargs.pop("allow_skipped"))
    if kwargs:
        raise TypeError(f"unexpected keyword argument(s): {', '.join(sorted(kwargs))}")
    try:
        text = Path(junit_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return _junit_failed_text(text, allow_skips=allow_skips)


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
        elif case.find("skipped") is not None:
            status = "skipped"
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


def _junit_missing_expected(text: str, expected_ids: set[str]) -> list[str]:
    """Return expected node ids that lack a passed JUnit record."""
    if not expected_ids:
        return ["<no expected tests collected>"]
    passed = [r for r in _junit_passed_records(text) if r["status"] == "passed"]
    missing: list[str] = []
    for nodeid in sorted(expected_ids):
        if not any(_record_matches_nodeid(rec, nodeid) for rec in passed):
            missing.append(nodeid)
    return missing


def _open_report_fd() -> int:
    """Create an unlinked temp report file and return its fd.

    The path is removed immediately, so the check process has no filesystem
    path it can discover or overwrite; the injected pytest plugin writes via
    ``/proc/self/fd/<fd>``.
    """
    fd, path = tempfile.mkstemp(prefix="agentkit-accept-junit-")
    try:
        os.unlink(path)
    except OSError:
        pass
    return fd


def _read_report_fd(fd: int) -> str:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _make_junit_capture_env(
    base_env: dict[str, str], fd: int
) -> tuple[dict[str, str], Path, str]:
    """Return an env that loads a private pytest plugin writing to *fd*.

    The report path is never placed in PYTEST_ADDOPTS (or any other env var):
    the generated plugin hardcodes the inherited anonymous fd path.  The
    plugin also stamps a fresh random nonce into the XML as a global property;
    a same-process attacker that blindly overwrites the fd with forged JUnit
    XML cannot reproduce the nonce.
    """
    plugin_dir = Path(tempfile.mkdtemp(prefix="agentkit-accept-p-"))
    try:
        os.chmod(plugin_dir, 0o700)
    except OSError:
        pass
    modname = "_agentkit_capture_" + secrets.token_hex(8)
    nonce = secrets.token_hex(16)
    (plugin_dir / f"{modname}.py").write_text(
        "import pytest\n"
        f"_NONCE = {nonce!r}\n"
        "def pytest_configure(config):\n"
        f"    config.option.xmlpath = '/proc/self/fd/{int(fd)}'\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_sessionfinish(session, exitstatus):\n"
        "    try:\n"
        "        import _pytest.junitxml as _jx\n"
        "        xml = session.config.stash.get(_jx.xml_key, None)\n"
        "        if xml is not None:\n"
        "            xml.add_global_property('agentkit_report_nonce', _NONCE)\n"
        "    except Exception:\n"
        "        pass\n",
        encoding="utf-8",
    )
    env = dict(base_env)
    for key in _PYTEST_CONTROL_ENV:
        env.pop(key, None)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(plugin_dir) + (os.pathsep + existing if existing else "")
    env["PYTEST_PLUGINS"] = modname
    return env, plugin_dir, nonce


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
                            "args": tokens[j + 2:],
                            "env": dict(env),
                            "cwd": None,
                        }
                    ],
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
                            "args": tokens[j + 1:],
                            "env": dict(env),
                            "cwd": None,
                        }
                    ],
                    "opaque": False,
                    "unknown": False,
                }
            return _cmd_unknown()
        if token == "-c":
            code = tokens[j + 1] if j + 1 < len(tokens) else ""
            if re.search(
                r"\b(?:import\s+pytest|from\s+pytest|pytest\.|"
                r"import\s+unittest|from\s+unittest|unittest\.)",
                code,
            ):
                return _cmd_opaque()
            return _cmd_direct()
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
                return _analyze_tokens(tokens[j:], env, cwd)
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
                return _analyze_tokens(tokens[j:], env, cwd)
            return _cmd_opaque()
        if base in ("pytest", "py.test"):
            return {
                "kind": "pytest",
                "pytest": [
                    {
                        "python": None,
                        "python_opts": [],
                        "args": tokens[i + 1:],
                        "env": dict(env),
                        "cwd": cwd,
                    }
                ],
                "opaque": False,
                "unknown": False,
            }
        if _PYTHON_BASE.match(base):
            result = _analyze_python(tokens, i, env)
            for inv in result.get("pytest", []):
                if inv.get("cwd") is None:
                    inv["cwd"] = cwd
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

    Returns a dict with ``kind`` in ``pytest|direct|opaque|unknown``, a list
    of extracted pytest invocations, and flags for opaque/unknown components.
    """
    tokens = _shell_tokens(cmd)
    segments = _split_shell_segments(tokens)
    if not segments:
        return _cmd_unknown()
    invocations: list[dict] = []
    opaque = False
    unknown = False
    meaningful = 0
    current_cwd = cwd
    for segment in segments:
        segment = _strip_redirections(segment)
        if not segment:
            continue
        if segment[0] == "cd":
            target = segment[1] if len(segment) > 1 else "."
            if not os.path.isabs(target):
                current_cwd = target if current_cwd is None else os.path.join(current_cwd, target)
            else:
                current_cwd = target
            continue
        if segment[0] in ("export", "set", "unset"):
            continue
        meaningful += 1
        result = _analyze_tokens(segment, env, current_cwd)
        invocations.extend(result.get("pytest", []))
        opaque = opaque or bool(result.get("opaque"))
        unknown = unknown or bool(result.get("unknown"))
    if invocations:
        kind = "pytest"
    elif opaque:
        kind = "opaque"
    elif unknown or meaningful == 0:
        kind = "unknown"
    else:
        kind = "direct"
    return {
        "kind": kind,
        "pytest": invocations,
        "opaque": opaque,
        "unknown": unknown,
    }


def _looks_like_pytest_command(cmd: str) -> bool:
    """Whether a check command consults pytest (through common wrappers)."""
    if re.search(r"\bpytest\.main\s*\(", cmd):
        return True
    return bool(_classify_command(cmd).get("pytest"))


def _collection_argv(invocation: dict, env: dict[str, str]) -> list[str]:
    """Build an independent ``pytest --collect-only`` argv for an invocation."""
    py = invocation.get("python")
    py_opts = list(invocation.get("python_opts") or [])
    if py:
        base = os.path.basename(py)
        if _PYTHON_BASE.match(base) and "/" not in py:
            resolved = shutil.which(py, path=env.get("PATH"))
            py = resolved or sys.executable
        prefix = [py, *py_opts, "-m", "pytest"]
    else:
        prefix = [sys.executable, "-m", "pytest"]

    args = list(invocation.get("args") or [])
    filtered: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in ("--junitxml", "--junit-xml", "--resultlog", "--maxfail"):
            skip_next = True
            continue
        if arg.startswith(("--junitxml=", "--junit-xml=", "--resultlog=", "--maxfail=")):
            continue
        if arg in ("--collect-only", "--co"):
            continue
        if re.fullmatch(r"-[qv]+", arg) or arg in ("--quiet", "--verbose"):
            continue
        if arg in ("-x", "--exitfirst", "--stepwise", "--sw", "--cache-clear", "--lf", "--ff"):
            continue
        filtered.append(arg)
    return prefix + ["--collect-only", "-q", "--color=no", *filtered]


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
    coll_env = dict(env)
    for key in _PYTEST_CONTROL_ENV:
        coll_env.pop(key, None)
    coll_env.update(invocation.get("env") or {})
    cwd = checkout
    rel_cwd = invocation.get("cwd")
    if rel_cwd:
        candidate = (checkout / rel_cwd).resolve()
        try:
            candidate.relative_to(checkout.resolve())
        except ValueError:
            return set(), False
        if candidate.is_dir():
            cwd = candidate
    argv = _collection_argv(invocation, coll_env)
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
            timeout=max(1.0, min(float(timeout_s), 60.0)),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return set(), False
    if proc.returncode != 0:
        return set(), False
    node_ids: set[str] = set()
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if "::" not in line:
            continue
        if line.startswith(("=", "-", "E ", "W ", "ERROR", "FAILED")):
            continue
        path_part = line.split("::", 1)[0]
        if " " in path_part:
            continue
        node_ids.add(line)
    return node_ids, bool(node_ids)


def _run_check(
    cmd: str,
    checkout: Path,
    env: dict[str, str],
    timeout_s: float,
    log_path: Path,
    *,
    junit_fd: int | None = None,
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
            cwd=str(checkout),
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
    result_format: str | None = None,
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
    result_format:
        Default result format for string checks (usually ``"auto"``).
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
            check_results: list[dict] = []
            any_timeout = False
            any_failed = False

            for index, (cmd, fmt) in enumerate(check_items):
                log_path = logs_dir / f"check-{index}.log"
                info = _classify_command(cmd)
                kind = info["kind"]

                expected_ids: set[str] = set()
                collection_ok = True
                if kind == "pytest":
                    invocations = info.get("pytest") or []
                    if not invocations:
                        collection_ok = False
                    else:
                        for invocation in invocations:
                            ids, ok = _collect_expected_tests(
                                invocation, checkout, env, timeout
                            )
                            if not ok:
                                collection_ok = False
                            expected_ids |= ids
                        if not expected_ids:
                            collection_ok = False

                report_fd: int | None = None
                run_env = env
                plugin_dir: Path | None = None
                report_nonce: str | None = None
                if kind != "direct" or fmt.lower() in ("junit", "pytest"):
                    report_fd = _open_report_fd()
                    run_env, plugin_dir, report_nonce = _make_junit_capture_env(
                        env, report_fd
                    )

                try:
                    entry, timed_out = _run_check(
                        cmd,
                        checkout,
                        run_env,
                        timeout,
                        log_path,
                        junit_fd=report_fd,
                    )
                    report_text = (
                        _read_report_fd(report_fd) if report_fd is not None else ""
                    )
                finally:
                    if report_fd is not None:
                        try:
                            os.close(report_fd)
                        except OSError:
                            pass
                    if plugin_dir is not None:
                        shutil.rmtree(plugin_dir, ignore_errors=True)

                check_results.append(entry)
                any_timeout = any_timeout or timed_out
                exit_failed = (
                    entry["exit_code"] is not None and entry["exit_code"] != 0
                )
                failed = exit_failed
                fmt_norm = fmt.strip().lower()
                if fmt_norm in ("exit", "exit_code", "exit_codes", "returncode"):
                    # Explicit declaration: the caller accepts exit-code-only
                    # evidence for this command.
                    pass
                elif fmt_norm in ("junit", "pytest"):
                    if kind != "pytest" and not expected_ids:
                        failed = True
                    if not collection_ok:
                        failed = True
                    if report_nonce is not None and not _report_nonce_matches(
                        report_text, report_nonce
                    ):
                        failed = True
                    if _junit_failed_text(report_text, allow_skips=skips_allowed):
                        failed = True
                    if expected_ids and _junit_missing_expected(report_text, expected_ids):
                        failed = True
                elif fmt_norm not in ("auto", ""):
                    failed = True
                elif kind == "pytest":
                    if not collection_ok:
                        failed = True
                    if report_nonce is not None and not _report_nonce_matches(
                        report_text, report_nonce
                    ):
                        failed = True
                    if _junit_failed_text(report_text, allow_skips=skips_allowed):
                        failed = True
                    if expected_ids and _junit_missing_expected(report_text, expected_ids):
                        failed = True
                elif kind == "direct":
                    # A recognised non-test command (python -c, true, grep,
                    # ...) has no hidden test suite to mask; its exit status is
                    # the result.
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
            return _verdict(
                "fail",
                "check_failed",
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
