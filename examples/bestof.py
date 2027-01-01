#!/usr/bin/env python3
"""Best-of-N manager driver for agentkit.

Starts N independent agentkit runs for the same task, polls them to terminal
state, judges every finished patch with the outer acceptance runner, and picks
the lowest-index attempt whose verdict is ``pass``.

Output is a single line of JSON on stdout.  Exit codes follow the main CLI:
0 winner selected, 1 no passing patch, 2 usage error, 3 environment error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

# Make the checkout importable when invoked as `python examples/bestof.py`
# without an editable install / PYTHONPATH.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if (_REPO_ROOT / "agentkit_accept" / "__init__.py").is_file() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentkit_accept.accept import verify  # noqa: E402
from agentkit_accept.cheat import DEFAULT_PROTECTED  # noqa: E402

OK = 0
FAILED = 1
USAGE = 2
ENV = 3
TERMINAL_STATES = {"done", "failed"}
DEFAULT_POLL_SECONDS = 20.0


# Upper bound for --n: enough for practical best-of runs without allowing
# accidental huge fan-out (e.g. --n 99999999999999999999).
MAX_BESTOF_N = 64


class UsageError(Exception):
    """Bad command line arguments."""


class EnvError(Exception):
    """Environment/CLI invocation problem."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D401 - mimic agentkit.cli._Parser
        raise UsageError(message)

    def exit(self, status=0, message=None):
        if status:
            raise UsageError((message or "").strip() or "invalid usage")
        raise SystemExit(0)


def emit(obj: dict) -> int:
    sys.stdout.write(json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def usage_fail(msg: str) -> int:
    emit(
        {
            "error": f"usage: {msg}",
            "reason": "env_error",
            "next": "python examples/bestof.py --help",
        }
    )
    return USAGE


def env_fail(msg: str, next_cmd: str = "agentkit run list") -> int:
    emit({"error": msg, "reason": "env_error", "next": next_cmd})
    return ENV


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(
        prog="bestof",
        description="Run N agentkit attempts, judge each patch, pick the first pass",
    )
    p.add_argument("--repo", required=True, help="git repository to work in")
    p.add_argument("--task", required=True, help="task text passed to every attempt")
    p.add_argument(
        "--n",
        type=int,
        required=True,
        help=f"number of parallel attempts (1-{MAX_BESTOF_N})",
    )
    p.add_argument(
        "--check",
        dest="checks",
        action="append",
        required=True,
        help=(
            "acceptance shell command (repeatable); a JSON object such as "
            "'{\"cmd\":\"...\",\"result_format\":\"exit\"}' is also accepted"
        ),
    )
    p.add_argument(
        "--allow-skips",
        "--allow-skip",
        "--allow_skips",
        dest="allow_skips",
        action="store_true",
        default=False,
        help="permit skipped tests in structured pytest reports",
    )
    p.add_argument(
        "--allow-skipped",
        "--allow_skipped",
        dest="allow_skipped",
        action="store_true",
        default=False,
        help="alias for --allow-skips",
    )
    p.add_argument(
        "--allow-xfails",
        "--allow_xfails",
        dest="allow_xfails",
        action="store_true",
        default=True,
        help="permit expected-failure (xfail) outcomes (default: permitted)",
    )
    p.add_argument(
        "--forbid-xfails",
        dest="forbid_xfails",
        action="store_true",
        default=False,
        help="treat xfail outcomes as failures",
    )
    p.add_argument(
        "--result-format",
        "--result_format",
        dest="result_format",
        default=None,
        help="default result_format for checks (auto, exit, junit, pytest)",
    )
    p.add_argument(
        "--check-format",
        "--check_format",
        "--check-result-format",
        "--check_result_format",
        dest="check_formats",
        action="append",
        default=None,
        help="result_format for the corresponding --check (one value applies to all)",
    )
    p.add_argument(
        "--collection-timeout",
        "--collection_timeout",
        dest="collection_timeout",
        type=float,
        default=None,
        help="independent pytest collection timeout in seconds (default: derived)",
    )
    p.add_argument(
        "--protected",
        dest="protected",
        action="append",
        default=list(DEFAULT_PROTECTED),
        help="protected path glob for acceptance (repeatable; defaults to built-in protected paths)",
    )
    p.add_argument(
        "--acceptance-in-worktree",
        dest="acceptance_in_worktree",
        action="store_true",
        default=False,
        help=(
            "run acceptance checks directly in the worktree instead of the "
            "default ephemeral copy (opt-in; untracked worktree files become visible)"
        ),
    )
    p.add_argument("--base", default=None, help="base commit-ish (default: repo HEAD)")
    p.add_argument("--wall-minutes", type=float, default=None, help="per-run wall limit")
    p.add_argument("--runs-dir", default=None, help="agentkit runs directory")
    p.add_argument("--key-prefix", default=None, help="idempotency key prefix")
    p.add_argument(
        "--poll-seconds",
        type=float,
        default=DEFAULT_POLL_SECONDS,
        help="seconds between status polls (default 20)",
    )
    p.add_argument(
        "--environment",
        default=None,
        help='environment JSON passed through to run start, e.g. \'{"class":"docker","image":"..."}\'',
    )
    return p


def _validate_positive_finite(value: object, name: str) -> float:
    """Validate one numeric option before any run is started."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UsageError(f"{name} must be a finite number > 0")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as e:
        raise UsageError(f"{name} must be a finite number > 0") from e
    if not math.isfinite(number) or number <= 0:
        raise UsageError(f"{name} must be a finite number > 0")
    return number


def _normalize_check_args(raw: list[str]) -> list:
    """Allow plain shell strings or JSON check mappings on the CLI."""
    checks: list = []
    for item in raw:
        if isinstance(item, dict):
            checks.append(item)
            continue
        if not isinstance(item, str):
            checks.append(item)
            continue
        stripped = item.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError as e:
                raise UsageError(f"invalid JSON --check mapping: {e}") from e
            if not isinstance(parsed, dict):
                raise UsageError("--check JSON must be an object")
            checks.append(parsed)
        else:
            checks.append(item)
    return checks


def _prepare_checks(ns) -> list:
    """Attach per-check formats from --check-format, if any."""
    checks = list(ns.checks)
    formats = list(ns.check_formats or [])
    if not formats:
        return checks
    if len(formats) == 1:
        formats = formats * len(checks)
    prepared: list = []
    for check, fmt in zip(checks, formats):
        if isinstance(check, dict):
            item = dict(check)
            item.setdefault("result_format", fmt)
            prepared.append(item)
        else:
            prepared.append({"cmd": check, "result_format": fmt})
    return prepared


def _validate(ns) -> None:
    if not isinstance(ns.repo, str) or not ns.repo.strip():
        raise UsageError("--repo must be non-empty")
    if not isinstance(ns.task, str) or not ns.task.strip():
        raise UsageError("--task must be non-empty")
    if isinstance(ns.n, bool) or not isinstance(ns.n, int) or ns.n < 1:
        raise UsageError("--n must be a positive integer")
    if ns.n > MAX_BESTOF_N:
        raise UsageError(f"--n is too large: maximum is {MAX_BESTOF_N}")
    _validate_positive_finite(ns.poll_seconds, "--poll-seconds")
    if ns.wall_minutes is not None:
        wall = _validate_positive_finite(ns.wall_minutes, "--wall-minutes")
        if not math.isfinite(wall * 60.0):
            raise UsageError("--wall-minutes is too large")
    known_formats = {
        "auto", "exit", "exit_code", "exit_codes", "returncode",
        "junit", "pytest",
    }
    ns.checks = _normalize_check_args(ns.checks)
    for check in ns.checks:
        if isinstance(check, str):
            if not check.strip():
                raise UsageError("--check must be non-empty")
        elif isinstance(check, dict):
            cmd = check.get("cmd")
            if not isinstance(cmd, str) or not cmd.strip():
                raise UsageError("--check mapping must contain a non-empty cmd")
            fmt = check.get("result_format", check.get("format"))
            if fmt is not None and str(fmt).strip().lower() not in known_formats:
                raise UsageError(f"unsupported result_format: {fmt!r}")
        else:
            raise UsageError("--check must be non-empty")
    if ns.result_format is not None:
        if str(ns.result_format).strip().lower() not in known_formats:
            raise UsageError(f"unsupported --result-format: {ns.result_format!r}")
    if ns.check_formats:
        if len(ns.check_formats) not in (1, len(ns.checks)):
            raise UsageError(
                "--check-format must be given once or once per --check"
            )
        for fmt in ns.check_formats:
            if str(fmt).strip().lower() not in known_formats:
                raise UsageError(f"unsupported --check-format: {fmt!r}")
    if ns.collection_timeout is not None:
        _validate_positive_finite(ns.collection_timeout, "--collection-timeout")
    if ns.key_prefix is not None and not str(ns.key_prefix).strip():
        raise UsageError("--key-prefix must be non-empty")
    if ns.environment is not None:
        try:
            parsed = json.loads(ns.environment)
        except ValueError as e:
            raise UsageError(f"invalid --environment JSON: {e}") from e
        if not isinstance(parsed, dict):
            raise UsageError("--environment must be a JSON object")


def _resolve_head(repo: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise EnvError(f"cannot resolve repo HEAD: {e}") from e
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:300]
        raise EnvError(f"cannot resolve repo HEAD for {repo}: {detail}")
    sha = proc.stdout.strip()
    if not sha:
        raise EnvError(f"cannot resolve repo HEAD for {repo}")
    return sha


def _child_env() -> dict[str, str]:
    """Environment for agentkit subprocesses; preserves caller env (stubs/docker)."""
    env = dict(os.environ)
    if (_REPO_ROOT / "agentkit" / "__init__.py").is_file():
        parts = [str(_REPO_ROOT), str(_REPO_ROOT / "vendor")]
        existing = env.get("PYTHONPATH", "")
        if existing:
            parts.extend(existing.split(os.pathsep))
        seen: set[str] = set()
        final: list[str] = []
        for part in parts:
            if part and part not in seen:
                seen.add(part)
                final.append(part)
        env["PYTHONPATH"] = os.pathsep.join(final)
    return env


def _run_json(cmd: list[str], env: dict[str, str], timeout: float = 120.0) -> tuple[dict | None, str | None]:
    """Run a manager CLI command and parse its single JSON line."""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"cannot execute agentkit CLI: {e}"

    text = (proc.stdout or "").strip()
    obj = None
    if text:
        try:
            obj = json.loads(text)
        except ValueError:
            lines = [line for line in text.splitlines() if line.strip()]
            if lines:
                try:
                    obj = json.loads(lines[-1])
                except ValueError:
                    obj = None
    if not isinstance(obj, dict):
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        return None, f"agentkit exited {proc.returncode} without JSON: {detail}"
    return {"rc": proc.returncode, "json": obj}, None


def _cli_prefix(runs_dir: str | None) -> list[str]:
    cmd = [sys.executable, "-m", "agentkit"]
    if runs_dir:
        cmd += ["--runs-dir", str(runs_dir)]
    return cmd


def _canonical_repo_path(repo: str) -> str:
    """Return the realpath of *repo* so ``--repo .`` and an absolute path agree."""
    try:
        return os.path.realpath(os.path.expanduser(str(repo)))
    except (OSError, TypeError, ValueError):
        return str(repo)


def _resolve_commit(repo: str, base: str | None) -> str:
    """Resolve *base* (default HEAD) to a commit id, failing closed."""
    ref = "HEAD" if base in (None, "") else str(base)
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise EnvError(f"cannot resolve base commit for {repo}: {e}") from e
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or proc.stdout).strip()[:300]
        raise EnvError(f"cannot resolve base commit {ref!r} for {repo}: {detail}")
    return proc.stdout.strip()


def _default_key_prefix(repo: str, base: str, task: str) -> str:
    """Derive a stable idempotency prefix for one repo/base/task triple.

    The repository is canonicalised with realpath and the base ref is resolved
    to its commit id, so ``--repo .``/``--base main`` and an absolute
    path/commit pair produce the same key.
    """
    repo_norm = _canonical_repo_path(repo)
    base_norm = "HEAD" if base in (None, "") else str(base)
    try:
        proc = subprocess.run(
            ["git", "-C", repo_norm, "rev-parse", "--verify", f"{base_norm}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            base_norm = proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    payload = "\0".join((repo_norm, base_norm, str(task))).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:12]
    return f"bestof-{digest}"


def _effective_runs_dir(runs_dir: str | None) -> Path:
    if runs_dir:
        return Path(runs_dir).expanduser().resolve()
    env = os.environ.get("AGENTKIT_RUNS_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".agentkit" / "runs").resolve()


def _reused_run_matches(run_id: str, runs_dir: str | None, repo: str, base: str) -> bool:
    """Verify a reused run's stored repo/base match the requested identity."""
    try:
        brief_path = _effective_runs_dir(runs_dir) / run_id / "brief.json"
        if not brief_path.is_file():
            # A reused run without stored identity cannot be shown to match
            # the requested repo/base; fail closed rather than skipping.
            return False
        brief = json.loads(brief_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(brief, dict):
        return False
    try:
        brief_repo = Path(str(brief.get("repo", ""))).expanduser().resolve()
        want_repo = Path(str(repo)).expanduser().resolve()
    except (OSError, ValueError):
        return False
    if brief_repo != want_repo:
        return False
    base_sha = brief.get("base_sha")
    if base_sha is None:
        return str(brief.get("base") or "") == str(base)
    return str(base_sha) == str(base)


def _start_attempt(
    i: int,
    *,
    base_cmd: list[str],
    repo: str,
    task: str,
    key: str,
    base: str | None,
    wall_minutes: float | None,
    environment: str | None,
    env: dict[str, str],
    runs_dir: str | None = None,
) -> tuple[dict, str | None]:
    cmd = base_cmd + [
        "run",
        "start",
        "--repo",
        repo,
        "--task",
        task,
        "--key",
        key,
    ]
    if base:
        cmd += ["--base", base]
    if wall_minutes is not None:
        cmd += ["--wall-minutes", str(wall_minutes)]
    if environment is not None:
        cmd += ["--environment", environment]

    res, err = _run_json(cmd, env, timeout=120.0)
    if err is not None:
        return {
            "i": i,
            "run_id": None,
            "state": "failed",
            "reason": "env_error",
            "verdict": None,
            "launch_failed": True,
            "patch": None,
        }, err
    data = res["json"]
    run_id = data.get("run_id")
    if res["rc"] != 0 or not isinstance(run_id, str) or not run_id:
        detail = data.get("error") or data.get("reason") or f"exit {res['rc']}"
        return {
            "i": i,
            "run_id": run_id if isinstance(run_id, str) and run_id else None,
            "state": "failed",
            "reason": data.get("reason") or "env_error",
            "verdict": None,
            "launch_failed": True,
            "patch": None,
        }, str(detail)
    if base is not None and not _reused_run_matches(run_id, runs_dir, repo, base):
        return {
            "i": i,
            "run_id": run_id,
            "state": "failed",
            "reason": "env_error",
            "verdict": None,
            "launch_failed": True,
            "patch": None,
        }, "reused run repo/base does not match requested identity"
    return {
        "i": i,
        "run_id": run_id,
        "state": "running",
        "reason": None,
        "verdict": None,
        "launch_failed": False,
        "patch": None,
    }, None


def _poll_until_terminal(attempts: list[dict], base_cmd: list[str], env: dict[str, str], poll_seconds: float) -> None:
    """Poll `run status` until every launched attempt is done or failed."""
    pending = [a for a in attempts if a.get("run_id") and not a.get("launch_failed")]
    while pending:
        still_pending: list[dict] = []
        for attempt in pending:
            run_id = str(attempt["run_id"])
            res, err = _run_json(base_cmd + ["run", "status", run_id], env, timeout=30.0)
            if res is None:
                # A status read failure is terminal for this attempt.
                attempt["state"] = "failed"
                attempt["reason"] = "env_error"
                attempt["verdict"] = None
                continue
            data = res["json"]
            state = data.get("state")
            if state in TERMINAL_STATES:
                attempt["state"] = state
                attempt["reason"] = data.get("reason")
            elif state == "running":
                still_pending.append(attempt)
            elif res["rc"] != 0:
                attempt["state"] = "failed"
                attempt["reason"] = data.get("reason") or "env_error"
                attempt["verdict"] = None
            else:
                still_pending.append(attempt)
        pending = still_pending
        if pending:
            try:
                time.sleep(poll_seconds)
            except OverflowError:
                # Valid finite but platform-unrepresentable sleep duration:
                # fall back to a short poll instead of crashing with no JSON.
                time.sleep(0.1)


def _fetch_patch(base_cmd: list[str], run_id: str, env: dict[str, str], runs_dir: str | None) -> str | None:
    res, _ = _run_json(base_cmd + ["run", "result", run_id], env, timeout=60.0)
    if res is not None and res["rc"] == 0:
        patch = res["json"].get("patch")
        if isinstance(patch, str) and patch:
            return patch
    # Defensive fallback: the run result contract puts the patch at this path.
    if runs_dir:
        candidate = Path(runs_dir).expanduser() / run_id / "patch.diff"
        if candidate.is_file():
            return str(candidate.resolve())
    return None


def _judge_attempts(
    attempts: list[dict],
    *,
    repo: str,
    base: str | None,
    checks: list,
    protected: list[str],
    base_cmd: list[str],
    env: dict[str, str],
    runs_dir: str | None,
    task: str = "",
    allow_skips: bool = False,
    allow_skipped: bool | None = None,
    allow_xfails: bool = True,
    result_format: str | None = None,
    collection_timeout_s: float | None = None,
    acceptance_in_worktree: bool = False,
) -> dict | None:
    effective_skips = allow_skips if allow_skipped is None else bool(allow_skipped)
    winner: dict | None = None
    for attempt in attempts:
        attempt["verdict"] = None
        if attempt.get("state") != "done":
            # Failed and empty runs are recorded, never judged.
            continue
        patch_path = _fetch_patch(base_cmd, str(attempt["run_id"]), env, runs_dir)
        if not patch_path:
            attempt["verdict"] = "fail"
            continue
        attempt["patch"] = patch_path
        try:
            result = verify(
                str(repo),
                base,
                patch_path,
                list(checks),
                list(protected),
                brief=task,
                allow_skips=effective_skips,
                allow_xfails=allow_xfails,
                result_format=result_format,
                collection_timeout_s=collection_timeout_s,
                acceptance_in_worktree=bool(acceptance_in_worktree),
            )
            verdict = result.get("verdict") if isinstance(result, dict) else None
        except Exception:  # noqa: BLE001 - manager must still emit one JSON line
            verdict = None
        if verdict not in ("pass", "fail"):
            verdict = "fail"
        attempt["verdict"] = verdict
        if verdict == "pass" and winner is None:
            winner = attempt
    return winner


def _next_command(winner: dict | None, repo: str, runs_dir: str | None, attempts: list[dict]) -> str:
    if winner and winner.get("patch"):
        return f"git -C {shlex.quote(str(repo))} apply --check {shlex.quote(str(winner['patch']))}"
    for attempt in attempts:
        if attempt.get("run_id"):
            cmd = f"agentkit run result {shlex.quote(str(attempt['run_id']))}"
            if runs_dir:
                cmd += f" --runs-dir {shlex.quote(str(runs_dir))}"
            return cmd
    cmd = "agentkit run list"
    if runs_dir:
        cmd += f" --runs-dir {shlex.quote(str(runs_dir))}"
    return cmd


def _run(ns) -> int:
    repo_real = _canonical_repo_path(ns.repo)
    base = _resolve_commit(ns.repo, ns.base)
    checks = _prepare_checks(ns)
    allow_skips = bool(ns.allow_skips or ns.allow_skipped)
    allow_xfails = bool(ns.allow_xfails) and not bool(ns.forbid_xfails)

    prefix = (
        ns.key_prefix
        if ns.key_prefix is not None
        else _default_key_prefix(repo_real, base, ns.task)
    )
    env = _child_env()
    base_cmd = _cli_prefix(ns.runs_dir)

    attempts: list[dict] = []
    launch_errors: list[str] = []
    for i in range(ns.n):
        attempt, err = _start_attempt(
            i,
            base_cmd=base_cmd,
            repo=repo_real,
            task=ns.task,
            key=f"{prefix}-{i}",
            base=base,
            wall_minutes=ns.wall_minutes,
            environment=ns.environment,
            env=env,
            runs_dir=ns.runs_dir,
        )
        attempts.append(attempt)
        if err:
            launch_errors.append(err)

    if not any(not a.get("launch_failed") for a in attempts):
        detail = launch_errors[0] if launch_errors else "all run start invocations failed"
        nxt = "agentkit run list"
        if ns.runs_dir:
            nxt += f" --runs-dir {shlex.quote(str(ns.runs_dir))}"
        return env_fail(f"failed to start any attempt: {detail}", next_cmd=nxt)

    _poll_until_terminal(attempts, base_cmd, env, ns.poll_seconds)

    winner = _judge_attempts(
        attempts,
        repo=ns.repo,
        base=base,
        checks=checks,
        protected=ns.protected,
        base_cmd=base_cmd,
        env=env,
        runs_dir=ns.runs_dir,
        task=ns.task,
        allow_skips=allow_skips,
        allow_xfails=allow_xfails,
        result_format=ns.result_format,
        collection_timeout_s=ns.collection_timeout,
        acceptance_in_worktree=bool(ns.acceptance_in_worktree),
    )

    out_attempts = [
        {
            "run_id": a.get("run_id"),
            "state": a.get("state"),
            "reason": a.get("reason"),
            "verdict": a.get("verdict"),
        }
        for a in attempts
    ]
    emit(
        {
            "winner_run_id": winner.get("run_id") if winner else None,
            "patch": winner.get("patch") if winner else None,
            "attempts": out_attempts,
            "next": _next_command(winner, ns.repo, ns.runs_dir, attempts),
        }
    )
    return OK if winner else FAILED


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        ns = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
        _validate(ns)
    except UsageError as e:
        return usage_fail(str(e))
    except SystemExit as e:
        return int(e.code or 0)

    try:
        return _run(ns)
    except UsageError as e:
        return usage_fail(str(e))
    except EnvError as e:
        return env_fail(str(e))
    except OSError as e:
        return env_fail(str(e))


if __name__ == "__main__":
    raise SystemExit(main())
