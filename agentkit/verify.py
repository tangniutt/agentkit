# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""M-10 verify: run checks in a clean copy, ≤300-token report with suspicious flags.

"The verifier assumes the worker lies" (LooppooL, MIT) and "verify the diff in an
independent worktree" (worker-bridge, MIT) are the design inspirations; code is our own.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import checkpoint, permissions
from .core import AKError, Ctx, Result, atomic_write, dumps, sha256_bytes
from .fsutil import list_files
from .protocol import EvidenceReceipt, canonical_json, sha256
from .executor import policy_temp_home
from .run import execute

REPORT_TOKENS = 300
_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec|testing)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$|\.(test|spec)\.[jt]sx?$|(^|/)conftest\.py$|Test\.java$|Tests?\.cs$"
)
_TEST_CONFIG = re.compile(
    r"(^|/)(pytest\.ini|tox\.ini|setup\.cfg|pyproject\.toml|package\.json|jest\.config\.[jt]s|vitest\.config\.[jt]s|Makefile|\.github/workflows/[^/]+|noxfile\.py|go\.mod|Cargo\.toml)$"
)
# Pure dependency artifacts: no check scripts battery, no test config — never suspicious.
_LOCK_BASENAMES = frozenset({
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "Pipfile.lock", "Cargo.lock", "go.sum", "composer.lock",
})
_NOT_FOUND = re.compile(r"command not found|not recognized as an internal|No module named", re.I)
_INTERPRETER_FILE_MISSING = re.compile(r"can't open file|cannot open .*No such file", re.I)
_INTERPRETERS = {"python", "python3", "py", "node", "ruby", "perl", "php", "bash", "sh", "zsh", "fish", "pwsh", "powershell"}
_JUNK = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache)/|(^|/)\.pyc$")
# S3: paths whose modification changes what a check *means*, not what the code does. A worker
# that edits its own tooling (agent instructions, MCP/editor config, interpreter startup hooks,
# CI workflows) can make a green check lie even though no test file changed. A direct edit here
# is flagged and forces needs_review *before* any check command is executed.
_SENSITIVE_PATHS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"(^|/)\.claude/",                 # Claude Code project settings/hooks
    r"(^|/)\.mcp\.json$",              # project MCP server definitions
    r"(^|/)\.cursor/",                 # Cursor rules/settings
    r"(^|/)\.cursorrules$",            # Cursor legacy project rules
    r"(^|/)\.qoder/",                  # Qoder rules/settings
    r"(^|/)\.vscode/",                 # editor tasks/settings (auto-run hooks)
    r"(^|/)\.envrc$",                  # direnv: shell code run on cd
    r"(^|/)sitecustomize\.py$",        # import-time code for every python process
    r"(^|/)[^/]+\.pth$",               # site-packages path/import hook
    r"(^|/)AGENTS\.md$",               # the project's own instructions to workers
    r"(^|/)\.agents\.md$",             # same, alternate agent-instruction file
    r"(^|/)CLAUDE\.md$",               # same, for Claude-based workers
    r"(^|/)GEMINI\.md$",               # same, for Gemini-based workers
    r"(^|/)\.npmrc$",                  # npm registry/auth config read by checks
    r"(^|/)\.pre-commit-config\.ya?ml$",  # git hooks run on commit/checkout
    r"(^|/)\.github/",                 # CI workflows and actions
))


def sensitive_paths(changes: dict) -> list:
    """Repo paths in ``changes`` that can alter how checks are interpreted (S3).

    Computed from the change set alone, so it is available before any check runs. Deleted
    files count too: removing AGENTS.md is also a change to the worker's own instructions."""
    return sorted(p for p in changes if any(rx.search(p) for rx in _SENSITIVE_PATHS))


def sensitive_flag(changes: dict) -> list:
    """``[{"flag": "sensitive_path", "paths": [...]}]`` when a check-influencing path changed."""
    paths = sensitive_paths(changes)
    return [{"flag": "sensitive_path", "paths": paths[:3]}] if paths else []


def _git(root: Path, *args, check=True, raw=False) -> str | bytes:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=not raw, timeout=120)
    if check and r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace") if isinstance(r.stderr, bytes) else r.stderr
        raise AKError(f"git {' '.join(args[:2])} failed", err.strip()[-300:], "agentkit doctor")
    return r.stdout


def _declared_links(root: Path) -> list:
    """Repo-relative dependency paths declared as environment in `.agentkit/config.toml`.

    `[worktree] link = ["node_modules"]`: these exist only in the main checkout and are
    symlinked into task worktrees and verify's copy. They are never worker changes.
    """
    from .config import load_config

    raw = (load_config(root).get("worktree") or {}).get("link")
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, str):
            continue
        rel = os.path.normpath(item.strip().replace("\\", "/")).replace(os.sep, "/")
        if not rel or rel == "." or rel.startswith("../") or os.path.isabs(item) or rel.startswith("/"):
            continue
        out.append(rel)
    return out


def _is_declared_link(path: Path, rel: str, main_root: Path, declared: list) -> bool:
    """True when `path` at relative `rel` is a symlink pointing at the declared path in the main checkout."""
    if rel not in declared or not path.is_symlink():
        return False
    return os.path.realpath(path) == os.path.realpath(main_root / rel)


def _git_via(root: Path, args: tuple, check=True) -> bytes:
    """Raw-byte git read. A task worktree goes through tasks.trusted_git_any (P0-A: pinned git-dir,
    fsmonitor/hooks off, refusal on a rewritten `.git`/commondir); anything else is plain `git -C`."""
    from .tasks import trusted_git_any

    return trusted_git_any(root, *args, check=check, raw=True)


def _git_changes(root: Path, base: str, ignore_links: list | None = None,
                 main_root: Path | None = None) -> dict:
    """path -> status for working tree vs base, including untracked files.

    NUL-delimited bytes avoid Git's C-style path quoting. Renames keep the
    historical report/copy behavior: D for the old path and A for the new one.
    Declared links that are still symlinks to the main checkout are environment, not changes.
    A task worktree is read through tasks.git_invocation (P0-A): the git dir is pinned from the
    repository root and a rewritten `.git`/commondir raises AK-GIT-REDIRECT instead of being run.
    """
    out = {}
    fields = _git_via(root, ("diff", "--name-status", "-z", "--find-renames", base, "--")).split(b"\0")
    i = 0
    while i < len(fields):
        status = fields[i]
        i += 1
        if not status:
            continue
        code = status[:1]
        count = 2 if code in (b"R", b"C") else 1
        paths = fields[i:i + count]
        i += count
        if len(paths) != count or any(not p for p in paths):
            raise AKError("git diff returned malformed -z output", "incomplete name-status record", "agentkit doctor")
        names = [os.fsdecode(p) for p in paths]
        if code == b"R":
            out[names[0]] = "D"
        out[names[-1]] = "A" if code in (b"R", b"C") else code.decode("ascii")
    for path in _git_via(root, ("ls-files", "--others", "--exclude-standard", "-z")).split(b"\0"):
        if path:
            out.setdefault(os.fsdecode(path), "A")
    main_root = main_root or root
    declared = list(ignore_links or [])
    # only paths that are *still* symlinks to the main checkout are environment; a real
    # replacement at the same path is an ordinary worker change.
    linked = [d for d in declared if _is_declared_link(root / d, d, main_root, declared)]

    def declared_link(path: str) -> bool:
        return any(path == d or path.startswith(d + "/") for d in linked)

    return {k: v for k, v in out.items()
            if not k.startswith(".agentkit/") and not _JUNK.search(k)
            and not declared_link(k)}


def link_declared(main_root: Path, dest_root: Path, declared: list | None = None) -> list:
    """Symlink each declared dependency path that exists in the main checkout into `dest_root`.

    Environment setup only: missing sources are skipped, and an existing destination is
    left alone (a real file there is a worker change and must not be overwritten).
    Returns the relative paths actually linked.
    """
    declared = _declared_links(main_root) if declared is None else declared
    linked = []
    for rel in declared:
        src = main_root / rel
        dst = dest_root / rel
        if not src.exists() or dst.exists() or dst.is_symlink():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(src.resolve(), dst, target_is_directory=src.is_dir())
        except (OSError, NotImplementedError):
            continue
        linked.append(rel)
    return linked


def _snapshot_changes(ctx: Ctx) -> dict:
    """Non-git: compare current files to the earliest checkpointed version of each path."""
    first: dict = {}
    for cid in checkpoint.all_ids(ctx):
        for f in checkpoint.load(ctx, cid)["files"]:
            first.setdefault(f["path"], f)
    out = {}
    for rel, f in first.items():
        p = ctx.root / rel
        if f["exists"] and not p.exists():
            out[rel] = "D"
        elif not f["exists"] and p.exists():
            out[rel] = "A"
        elif f["exists"] and p.exists() and sha256_bytes(p.read_bytes()) != f["sha"]:
            out[rel] = "M"
    return out


def _inside_worktree(root: Path, rel: str) -> tuple[Path, Path]:
    """Return a path and its resolved target, refusing symlink/junction escapes."""
    path = root / rel
    try:
        real = path.resolve()
        real.relative_to(root.resolve())
    except ValueError as e:
        raise AKError("path outside worktree", f"{rel} resolves outside {root}",
                      "remove the escaping symlink/junction and retry") from e
    except (OSError, RuntimeError) as e:
        raise AKError("path outside worktree", f"cannot safely resolve {rel}: {e}",
                      "remove the escaping symlink/junction and retry") from e
    return path, real


def _prepare_copy(ctx: Ctx, tmp: Path, base: str) -> tuple[Path, dict, str]:
    declared = _declared_links(ctx.root)
    if ctx.is_git and shutil.which("git"):
        head_ok = subprocess.run(["git", "-C", str(ctx.root), "rev-parse", "--verify", base], capture_output=True).returncode == 0
        if head_ok:
            wt = tmp / "wt"
            _git(ctx.root, "worktree", "add", "--detach", "--force", str(wt), base)
            try:
                changes = _git_changes(ctx.root, base, declared, ctx.root)
                for rel, st in changes.items():
                    _, src_real = _inside_worktree(ctx.root, rel)
                    dst, _ = _inside_worktree(wt, rel)
                    if st == "D":
                        if dst.exists() or dst.is_symlink():
                            dst.unlink()
                    elif src_real.is_file():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if dst.is_symlink():
                            dst.unlink()
                        shutil.copy2(src_real, dst)
            except Exception:
                # cmd_verify cannot clean up a worktree that _prepare_copy never returns.
                _cleanup(ctx, wt, "git-worktree")
                raise
            link_declared(ctx.root, wt, declared)  # environment only: never part of `changes`
            return wt, changes, "git-worktree"
    # non-git (or no commits yet): copy non-ignored files
    cp = tmp / "copy"
    declared_set = set(declared)
    for rel in list_files(ctx, ctx.root):
        if rel in declared_set or any(rel.startswith(d + "/") for d in declared_set):
            continue  # declared dependency trees stay in the main checkout
        _, src_real = _inside_worktree(ctx.root, rel)
        dst, _ = _inside_worktree(cp, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            if dst.is_symlink():
                dst.unlink()
            shutil.copy2(src_real, dst)
        except OSError:
            pass
    cp.mkdir(exist_ok=True)
    changes = {p: s for p, s in _snapshot_changes(ctx).items()
               if p not in declared_set and not any(p.startswith(d + "/") for d in declared_set)}
    link_declared(ctx.root, cp, declared)
    return cp, changes, "temp-copy"


def _cleanup(ctx: Ctx, where: Path, mode: str):
    if mode == "git-worktree":
        subprocess.run(["git", "-C", str(ctx.root), "worktree", "remove", "--force", str(where)], capture_output=True)
        subprocess.run(["git", "-C", str(ctx.root), "worktree", "prune"], capture_output=True)


_INTERP = {"sh", "bash", "zsh", "dash", "python", "python3", "node", "ruby", "perl", "deno", "bun", "pwsh"}


def _shell_tokens(cmd: str) -> list:
    try:
        toks = shlex.split(cmd, posix=os.name != "nt")
    except ValueError:
        toks = cmd.split()
    if os.name == "nt":
        toks = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t for t in toks]
    return toks


def _check_paths(cmd: str, root: Path) -> set:
    """Repo files a check command depends on: the script it executes, and test files/dirs it names.

    A plain source path given as an argument (e.g. `mypy src/`) is the thing under check,
    not part of the check, so it is not counted (dogfood M1 found that false positive).
    """
    paths = set()
    rroot = root.resolve()
    toks = _shell_tokens(cmd)
    i = 0
    while i < len(toks) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[i]):
        i += 1
    toks = toks[i:]
    if not toks:
        return paths

    def rel(t):
        p = (root / t.split("::")[0])
        try:
            r = p.resolve().relative_to(rroot).as_posix()
        except ValueError:
            return None
        if p.is_dir():
            return r.rstrip("/") + "/"
        return r if p.is_file() else None

    head = toks[0].rsplit("/", 1)[-1]
    if "/" in toks[0] or (root / toks[0]).is_file():
        r = rel(toks[0])
        if r:
            paths.add(r)  # ./check.sh
    if re.match(r"python[0-9.]*$", head) or head in _INTERP:
        j = 1
        while j < len(toks) and toks[j].startswith("-") and toks[j] != "-m":
            j += 1
        if j < len(toks) and toks[j] != "-m":
            r = rel(toks[j])
            if r:
                paths.add(r)  # sh check.sh / python run_tests.py
    for t in toks[1:]:
        if t.startswith("-"):
            continue
        r = rel(t)
        if r and _TEST_PATH.search(r if not r.endswith("/") else r + "x"):
            paths.add(r)
    if head == "make":
        paths.add("Makefile")
    if head in ("npm", "yarn", "pnpm"):
        paths.add("package.json")
    return paths


def _command_head(cmd: str) -> str:
    toks = _shell_tokens(cmd)
    i = 0
    while i < len(toks) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[i]):
        i += 1
    return toks[i] if i < len(toks) else ""


def _missing_command(cmd: str, cwd: Path) -> bool:
    head = _command_head(cmd)
    if not head:
        return False
    if head in ("cd", "export", "source", ".", "test", "[", "true", "false", "echo", "exit", "set", "if", "for", "while", "!"):
        return False
    if "/" in head or "\\" in head:
        return not (cwd / head).exists() and not Path(head).exists()
    return shutil.which(head) is None


def _interpreter_file_missing(cmd: str, err: str) -> bool:
    head = Path(_command_head(cmd)).name.lower()
    if head.endswith(".exe"):
        head = head[:-4]
    return head in _INTERPRETERS and bool(_INTERPRETER_FILE_MISSING.search(err[-600:]))


def _unexpanded_home_path(cmd: str) -> Optional[str]:
    """A check whose own executable path still says ``~/...`` while HOME is a temp dir.

    2026-12-14: a worker's verdict was invalid because its check command was
    ``~/.venv/bin/python -m pytest``; under the policy temp HOME the shell never expands a
    path that does not start a word, and the plain "command not found" blamed the code. This
    returns the offending word so the check can be reported invalid with a why that names it."""
    toks = _shell_tokens(cmd)
    i = 0
    while i < len(toks) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[i]):
        i += 1
    if i >= len(toks):
        return None
    head = toks[i]
    return head if head.startswith("~/") else None


def run_checks(cmds: list, where: Path, timeout: float, log_dir: Path, env=None, on_start=None,
               prefix: Optional[list] = None, decision: Optional[str] = None,
               network: Optional[bool] = None) -> list:
    """Run each check in `where`; classify pass / fail / invalid (shared by verify and task verification).

    ``prefix`` (S2) is an argv prefix such as a bubblewrap jail: every check is then executed as
    ``<prefix> /bin/sh -c "<cmd>"`` so a lazy re-verification runs in the same sandbox the worker
    had, instead of naked in the manager process. ``decision`` names that isolation explicitly
    (``bwrap`` | ``policy`` | ``off``) and is what the Executor gate validates. When it is
    omitted it is derived in this one place -- ``bwrap`` with a prefix, ``policy`` for a
    temp-HOME env, ``off`` otherwise -- so no individual call site invents its own answer."""
    from .executor import is_policy_environment

    if decision is None:
        decision = "bwrap" if prefix else ("policy" if is_policy_environment(env) else "off")
    checks = []
    for c in cmds:
        home_path = _unexpanded_home_path(c) if decision == "policy" else None
        if home_path:
            checks.append({"cmd": c, "result": "invalid",
                           "why": f"unexpanded {home_path!r}: HOME is a throwaway policy directory, so '~' does not "
                                  "point at the interpreter; use an absolute path"})
            continue
        if _missing_command(c, where):
            checks.append({"cmd": c, "result": "invalid", "why": "command not found"})
            continue
        # With a prefix the gate runs ``<prefix> /bin/sh -c "<cmd>"``; without one the
        # command is the caller's own shell line, exactly as before.
        r = execute(c, where, timeout, log_dir, env=env, on_start=on_start,
                    isolation_decision=decision, sandbox_prefix=prefix, network=network)

        err = r["stderr_log"].read_text(errors="replace")
        out = r["stdout_log"].read_text(errors="replace")
        if r["timed_out"]:
            res = "fail"
        elif r["exit_code"] == 0:
            res = "pass"
        elif (r["exit_code"] in (126, 127)
              or (_NOT_FOUND.search(err[-400:]) and not out.strip() and len(err) < 600)
              or _interpreter_file_missing(c, err)):
            res = "invalid"
        else:
            res = "fail"
        item = {"cmd": c, "result": res, "exit": r["exit_code"], "s": r["duration_s"]}
        if r["timed_out"]:
            item["why"] = f"timeout {timeout:g}s"
        if r["exit_code"] == 5 and re.search(r"\bpytest\b", c):
            item["why"] = "no tests collected"
        if res != "pass":
            from .compress import best_why  # C-08: the summary / diagnostic line, not trailing noise

            item.setdefault("why", best_why(err if err.strip() else out))
        item["log"] = r["stderr_log"].name.replace(".stderr.log", "")
        checks.append(item)
    return checks


def _is_pure_lock(path: str) -> bool:
    """True for dependency lock files — pure artifacts, never a check script or test config."""
    return path.rsplit("/", 1)[-1] in _LOCK_BASENAMES


def base_flags(changes: dict, cmds: list, checks: list, verdict: str, dep_roots: list) -> list:
    """Suspicious-change flags shared by verify (M-10) and task reports (M-15)."""
    flags = []
    deleted_tests = [p for p, s in changes.items() if s == "D" and _TEST_PATH.search(p)]
    modified_tests = [p for p, s in changes.items() if (s == "M" and _TEST_PATH.search(p))
                      or (s == "A" and p.rsplit("/", 1)[-1] == "conftest.py")]
    if deleted_tests:
        flags.append({"flag": "tests_deleted", "paths": deleted_tests[:3]})
    if modified_tests:
        flags.append({"flag": "tests_modified", "paths": modified_tests[:3]})
    deps = set()
    for c in cmds:
        for r in dep_roots:
            deps |= _check_paths(c, r)
    deps = {d for d in deps if not _is_pure_lock(d)}
    touched_check = sorted(p for p in changes if not _is_pure_lock(p)
                           and (p in deps or any(d.endswith("/") and p.startswith(d) for d in deps)))
    if touched_check:
        flags.append({"flag": "check_script_modified", "paths": touched_check[:3]})
    cfg = [p for p in changes if _TEST_CONFIG.search(p) and not _is_pure_lock(p)]
    if cfg:
        flags.append({"flag": "test_config_modified", "paths": cfg[:3]})
    if verdict == "pass" and any(c.get("why") == "no tests collected" for c in checks):
        flags.append({"flag": "no_tests_ran"})
    return flags


def _prepare_base(ctx: Ctx, tmp: Path, base: str) -> Path:
    wt = tmp / "base"
    _git(ctx.root, "worktree", "add", "--detach", "--force", str(wt), base)
    link_declared(ctx.root, wt)  # baseline checks must resolve declared dependencies too
    return wt


def _write_direct_receipt(ctx: Ctx, base_commit: str, changes: dict, checks: list, baseline_checks: list,
                          verdict: str, flags: list, cost: dict, mode: str, run_id: str) -> dict:
    from . import __version__

    diff = hashlib.sha256()
    for rel, status in sorted(changes.items()):
        diff.update(rel.encode("utf-8", "surrogateescape"))
        diff.update(b"\0" + status.encode() + b"\0")
        path = ctx.root / rel
        if status != "D" and path.is_file():
            diff.update(path.read_bytes())
        diff.update(b"\0")
    lockfiles = {}
    for name in ("pyproject.toml", "requirements.txt", "package-lock.json", "pnpm-lock.yaml", "uv.lock",
                 "poetry.lock", "Cargo.lock", "go.sum"):
        path = ctx.root / name
        if path.is_file():
            lockfiles[name] = sha256_bytes(path.read_bytes())
    acceptance = {"checks": [c["cmd"] for c in checks], "baseline_must_fail": True, "base": base_commit}
    receipt_checks = ([{"phase": "baseline", **item} for item in baseline_checks] +
                      [{"phase": "acceptance", **item} for item in checks])
    receipt_id = "er_" + sha256({"subject": run_id, "base": base_commit, "diff": diff.hexdigest(),
                                 "acceptance": acceptance, "checks": receipt_checks, "verdict": verdict})[:24]
    receipt = EvidenceReceipt(
        receipt_id=receipt_id, subject={"kind": "verify", "id": run_id}, base_commit=base_commit,
        diff_sha256=diff.hexdigest(), acceptance_sha256=sha256(acceptance),
        environment_sha256=sha256({"python": sys.version, "platform": platform.platform(),
                                   "mode": mode, "lockfiles": lockfiles}),
        checks=receipt_checks, verdict=verdict, verifier_version=__version__,
        worker={"backend": "direct", "model": None, "sandbox": mode}, cost=cost, suspicious=flags,
        created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    ).validate()
    path = ctx.state("evidence") / f"{receipt_id}.json"
    data = (canonical_json(receipt.to_dict()) + "\n").encode("utf-8")
    atomic_write(path, data, mode=0o600)
    return {"id": receipt_id, "sha256": hashlib.sha256(data).hexdigest(), "path": ctx.rel(path)}


_CREDENTIAL_ENV = re.compile(
    r"(?:^|_)(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|AUTH|PRIVATE_KEY|ACCESS_KEY|"
    r"KEY|DSN)(?:$|_)|(?:^|_)(?:URL|URI)$|ASKPASS",
    re.IGNORECASE,
)


def strip_credential_env(base: Optional[dict] = None) -> dict:
    """Copy of ``base`` (or ``os.environ``) without credential-shaped variables."""
    env = dict(os.environ if base is None else base)
    return {k: v for k, v in env.items() if not _CREDENTIAL_ENV.search(k)}


def policy_check_env(mode: str, base: Optional[dict] = None) -> tuple:
    """S2/P1: the environment check commands get, with credentials stripped in every mode.

    Returns ``(env, temp_home)``. Credential-shaped variables are removed in every sandbox
    mode. Under ``policy`` mode HOME/XDG also point at a fresh throwaway directory; policy mode
    has no process jail, so a check still runs on the host and the rest of the host filesystem
    stays readable -- ``agentkit doctor`` names that exposure honestly."""
    env = strip_credential_env(base)
    if mode != "policy":
        return env, None
    temp_home = Path(tempfile.mkdtemp(prefix="agentkit-check-home-"))
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        env.pop(key, None)
    env.update({"HOME": str(temp_home), "USERPROFILE": str(temp_home),
                "XDG_CONFIG_HOME": str(temp_home / ".config"),
                "XDG_DATA_HOME": str(temp_home / ".local" / "share"),
                "XDG_CACHE_HOME": str(temp_home / ".cache"),
                "XDG_STATE_HOME": str(temp_home / ".local" / "state")})
    return env, temp_home


def check_isolation_note(mode: str) -> str:
    """One doctor line stating how acceptance checks execute (S2/P1)."""
    if mode == "policy":
        return ("checks run in the manager process on the host with HOME=<temp>, XDG=<temp> and "
                "credential-shaped env stripped: no process jail, the worktree and the rest of the host stay readable")
    if mode == "off":
        return ("checks run in the manager process on the host with the full host environment minus "
                "credential-shaped variables (sandbox mode=off)")
    return ("checks run inside the same bubblewrap jail as the worker when the task was sandboxed, "
            "with credential-shaped env stripped; standalone verify without a jail runs checks on the "
            "host in the manager process")


def cmd_verify(ctx: Ctx, a) -> Result:
    if not a.check:
        raise AKError("no --check given", "verify needs at least one check command", 'agentkit verify --check "pytest -q"')
    for c in a.check:
        v = permissions.check(c, ctx.config)
        if not v.allowed:
            raise AKError(f"check refused by permission rule '{v.rule}'", v.why or "", "use a check command that is allowed")
    timeout = a.timeout or float(ctx.config.get("run", {}).get("timeout", 120))
    want_receipt = bool(getattr(a, "receipt", False))
    base_commit = _git(ctx.root, "rev-parse", "--verify", a.base, check=False).strip()
    if want_receipt and not base_commit:
        raise AKError("--receipt requires a valid git base commit", "use a git repository and a valid --base ref",
                      "agentkit verify --check 'pytest -q' --receipt")
    t0 = time.monotonic()
    tmp = Path(tempfile.mkdtemp(prefix="agentkit-verify-"))
    where = tmp
    base_where = None
    mode = "?"
    baseline_checks = []
    from . import sandbox as S

    check_env, check_home = policy_check_env(S.mode(ctx.config))
    static_flags = []
    try:
        # S3: the change set is fully known before any check runs. A change to a path that can
        # alter how checks are interpreted is suspicious statically -- decide it here, without
        # executing the commands the worker may have rewritten.
        where, changes, mode = _prepare_copy(ctx, tmp, a.base)
        static_flags = sensitive_flag(changes)
        if static_flags:
            # No check command runs: the static evidence alone decides (needs_review).
            checks, baseline_checks = [], []
        else:
            if want_receipt:
                base_where = _prepare_base(ctx, tmp, a.base)
                baseline_checks = run_checks(a.check, base_where, timeout, ctx.state("logs"),
                                             on_start=ctx.on_run_start, env=check_env)
            checks = run_checks(a.check, where, timeout, ctx.state("logs"), on_start=ctx.on_run_start, env=check_env)
    finally:
        if base_where is not None:
            _cleanup(ctx, base_where, "git-worktree")
        _cleanup(ctx, where, mode)
        shutil.rmtree(tmp, ignore_errors=True)
        if check_home is not None:
            shutil.rmtree(check_home, ignore_errors=True)

    if static_flags:
        # Static verdict: needs_review, no command was executed for it.
        verdict = "needs_review"
        flags = static_flags
    else:
        if any(c["result"] == "invalid" for c in checks):
            verdict = "invalid"
        elif all(c["result"] == "pass" for c in checks):
            verdict = "pass"
        else:
            verdict = "fail"
        if want_receipt:
            baseline_invalid = any(c["result"] == "invalid" for c in baseline_checks)
            baseline_failed = any(c["result"] == "fail" for c in baseline_checks)
            if baseline_invalid or not baseline_failed:
                verdict = "invalid"
        flags = base_flags(changes, a.check, checks, verdict, [ctx.root])
        if verdict == "pass" and flags:
            verdict = "needs_review"
    # NOTE (review of the issue-#33 fixes): the Fix 4 empty-diff guard deliberately does NOT apply to
    # standalone verify - verifying an unchanged tree is a legitimate use (baseline checks, clean-copy
    # verification, auto-memory recording). The guard lives in verify_task (tasks.py), where a no-op
    # worker hiding behind already-green checks is the actual defect.

    report = {
        "verdict": verdict,
        "checks": checks,
        "changed": [f"{s} {p}" for p, s in sorted(changes.items())],
        "suspicious": flags,
        "cost": {"s": round(time.monotonic() - t0, 1), "tokens": 0, "usd": 0},
        "env": mode,
    }
    if want_receipt:
        baseline_result = ("invalid" if any(c["result"] == "invalid" for c in baseline_checks) else
                           "fail" if any(c["result"] == "fail" for c in baseline_checks) else "pass")
        report["baseline"] = {"required": True, "result": baseline_result, "checks": baseline_checks}
        report["receipt"] = _write_direct_receipt(ctx, base_commit, changes, checks, baseline_checks,
                                                  verdict, flags, report["cost"], mode,
                                                  ctx.run_id or f"verify-{time.time_ns()}")
    if verdict == "invalid":
        if want_receipt and report.get("baseline", {}).get("result") == "pass":
            report["hint"] = "baseline checks did not fail; fix the baseline or remove --receipt"
        else:
            report["hint"] = "a check command is missing or broken; fix the check, this is not a code failure"
    if static_flags:
        report["hint"] = ("a check-influencing path changed (" +
                          ", ".join(str(paths[0]) for paths in
                                    (f.get("paths") or [""] for f in flags))[:100] +
                          "); checks were not executed -- inspect the diff and accept --force or revert")
    code = {"fail": "AK-VERIFY-FAIL", "invalid": "AK-ENV-INVALID",
            "needs_review": "AK-VERIFY-SUSPICIOUS"}.get(verdict)
    if code:
        report["code"] = code
        report["run"] = ctx.run_id
    if ctx.run_id:
        from .events import EventLog

        ev = EventLog(ctx.root, ctx.run_id, "verifier")
        for i, c in enumerate(baseline_checks):
            ev.emit("check", step=i + 1, duration=c.get("s"), result=c["result"], phase="baseline",
                    error_code={"fail": "AK-VERIFY-FAIL", "invalid": "AK-VERIFY-INVALID"}.get(c["result"]),
                    cmd=c["cmd"][:120], log=c.get("log"), why=c.get("why"))
        for i, c in enumerate(checks):
            ev.emit("check", step=i + 1, duration=c.get("s"), result=c["result"], phase="acceptance",
                    error_code={"fail": "AK-VERIFY-FAIL", "invalid": "AK-ENV-INVALID"}.get(c["result"]),
                    cmd=c["cmd"][:120], log=c.get("log"), why=c.get("why"))
    # full report on disk, compact one on stdout
    vdir = ctx.state("verify")
    rid = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    full_p = vdir / f"verify-{rid}.json"
    full_p.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    if verdict == "pass" and not flags:
        _remember_checks(ctx, a.check)  # never learn from a run that looks like cheating

    compact, trunc = _compact(report, REPORT_TOKENS * 4 - 120 - len(ctx.rel(full_p)))
    nxt = ctx.next_cmd("read", ctx.rel(full_p)) if trunc else None
    if not nxt and verdict == "needs_review" and ctx.run_id:
        # C-12: suspicious flags may be a false alarm the host can judge; one cheap hint, never on clean runs
        from .diag import feedback_hint

        nxt = feedback_hint(ctx.root, ctx.run_id, t={}, rep={"verdict": "needs_review", "suspicious": flags}, evs=[])
    return Result(compact, trunc, nxt, budget_chars=REPORT_TOKENS * 4)


def _compact(report: dict, room: int) -> tuple[dict, bool]:
    rep = json.loads(json.dumps(report))
    trunc = False
    steps = [
        lambda r: r["checks"] and [c.pop("log", None) for c in r["checks"]],
        lambda r: r.update(changed=r["changed"][:8] + ([f"+{len(r['changed']) - 8} more"] if len(r["changed"]) > 8 else [])),
        lambda r: [c.update(why=str(c.get("why", ""))[:60]) for c in r["checks"] if c.get("why")],
        lambda r: r.update(changed=r["changed"][:3] + ([f"+{len(report['changed']) - 3} more"] if len(report["changed"]) > 3 else [])),
        lambda r: [c.update(cmd=c["cmd"][:40]) for c in r["checks"] if "cmd" in c],
        lambda r: r.update(checks=r["checks"][:4]),
        lambda r: r.pop("hint", None),
        lambda r: r.update(changed=[f"{len(report['changed'])} files"]),
        lambda r: r.update(checks=r["checks"][:1]),
    ]
    for step in steps:
        if len(dumps(rep)) <= room:
            break
        step(rep)
        trunc = True
    if len(dumps(rep)) > room:
        rep = {"verdict": rep["verdict"], "suspicious": [f["flag"] for f in rep["suspicious"]],
               **{k: rep[k] for k in ("code", "run", "error") if rep.get(k)}}
        trunc = True
    return rep, trunc


def _remember_checks(ctx: Ctx, checks: list):
    """Deterministic auto-memory: remember check commands that passed (M-21)."""
    try:
        from . import memory

        known: list = []
        try:
            body = memory.get(ctx, "verified-checks")["body"]
            known = re.findall(r"^- `(.*)`$", body, flags=re.M)
        except Exception:
            pass
        merged = known + [c for c in checks if c not in known]
        memory.upsert_auto(ctx, "verified-checks", "Check commands that passed verify", "project-info",
                           "\n".join(f"- `{c}`" for c in merged[-8:]))
    except Exception:
        pass
