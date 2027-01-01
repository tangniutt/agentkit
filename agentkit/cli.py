"""Manager CLI: `python -m agentkit` / `agentkit`.

All output is a single line of JSON on stdout.
Exit codes: 0 ok/done, 1 failed, 2 usage error, 3 environment error.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from . import dashboard as dashboard_mod
from . import doctor as doctor_mod
from . import inbox as inbox_mod
from . import runner
from . import store as st
from . import supervisor
from .store import EnvError, RunStore, UsageError, read_json

OK = 0
FAILED = 1
USAGE = 2
ENV = 3


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D401
        raise UsageError(message)

    def exit(self, status=0, message=None):
        if status:
            raise UsageError((message or "").strip() or "invalid usage")
        raise SystemExit(0)


def _finite_float(text: str) -> float:
    """argparse type that rejects NaN/Infinity with a usage error, not a crash."""
    try:
        value = float(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError("must be a number") from e
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("must be a finite number")
    return value


def _secret_fd_arg(text: str) -> int:
    """argparse type for a private inherited pipe fd.

    fd 0/1/2 are stdin/stdout/stderr and must never be read or closed, and a
    huge integer would raise OverflowError deep in os.read (issue #65).
    """
    try:
        value = int(text)
    except (TypeError, ValueError) as e:
        raise argparse.ArgumentTypeError("must be an integer file descriptor") from e
    if value < 3 or value > 2_147_483_647:
        raise argparse.ArgumentTypeError("must be an inherited pipe fd >= 3")
    return value


def emit(obj: dict) -> int:
    # One shared serializer: every command gets valid single-line JSON with
    # surrogates/line separators/bidi controls escaped.
    sys.stdout.write(runner.one_line(obj) + "\n")
    sys.stdout.flush()
    return 0


def usage_fail(msg: str) -> int:
    emit({"error": f"usage: {msg}", "reason": "env_error", "next": "agentkit --help"})
    return USAGE


def env_fail(msg: str, reason: str = "env_error", next_cmd: str = "agentkit run list") -> int:
    emit({"error": msg, "reason": reason, "next": next_cmd})
    return ENV


STATUS_LINE_LIMIT = 800
# Documented failure reason codes (README contract).  This is the exact enum:
# anything else is normalized to ``crash`` with the original kept in detail.
KNOWN_REASON_ENUMS = frozenset(runner.KNOWN_REASON_ENUMS)


def _is_contract_reason(value: str) -> bool:
    return runner.is_contract_reason(value)


def _bounded_status_view(
    view: dict,
    *,
    free_fields: tuple[str, ...] = ("detail", "reason"),
    limit: int = STATUS_LINE_LIMIT,
) -> tuple[dict, str]:
    """Normalize ``reason`` and keep the one-line view bounded.

    ``reason`` must be one of the documented contract enums: any other value
    is normalized to ``crash`` with the original retained safely (single-line
    escaped) in ``detail`` (issue #114 M5).  Contract values and executable ``next`` are
    never truncated; only non-contract free-text fields (``detail`` etc.) may
    be shortened or dropped to meet the soft *limit*.  If the contract fields
    themselves exceed *limit* the line is allowed to be longer.
    """
    def _line(obj: dict) -> str:
        return runner.one_line(obj)

    # Free-text fields must be safe before line measurement/truncation; this
    # keeps a control or surrogate from expanding inside a later JSON escape.
    for field in free_fields:
        if field == "reason":
            continue
        value = view.get(field)
        if isinstance(value, str):
            view[field] = runner.sanitize_text(value)

    state = view.get("state")
    raw_reason = view.get("reason")
    normalized, original = runner.normalize_reason(raw_reason, failed=(state == "failed"))
    if raw_reason is not None or state == "failed":
        view["reason"] = normalized
    if original is not None:
        runner._merge_reason_detail(view, original)
    elif state == "failed" and not (
        isinstance(view.get("reason"), str) and view.get("reason")
    ):
        # Every failure output is contractual: reason and next must be
        # present.  Callers normally fill this, but the bounded view itself
        # must never turn a missing reason into a null one.
        view["reason"] = "crash"

    line = _line(view)
    if len(line) <= limit:
        return view, line

    def _shrink_free_text(field: str, *, keep_nonempty: bool) -> bool:
        value = view.get(field)
        if not isinstance(value, str) or not value:
            if value is not None and not isinstance(value, str):
                view[field] = None
                return True
            return False
        if not keep_nonempty:
            # A detail-like field may be dropped to ``None`` if that is what
            # it takes to fit the rest of the line.
            base = dict(view)
            base[field] = None
            if len(_line(base)) > limit:
                view[field] = None
                return True
            lo, hi = 0, len(value)
            best = None
            while lo <= hi:
                mid = (lo + hi) // 2
                candidate = value[:mid]
                if 0 < mid < len(value):
                    candidate += "..."
                probe = dict(view)
                probe[field] = candidate
                if len(_line(probe)) <= limit:
                    best = candidate
                    lo = mid + 1
                else:
                    hi = mid - 1
            view[field] = best if best else None
            return True
        return False

    # Non-contract free-text fields first (e.g. detail).  The reason is now
    # always a contract value and is never shortened.
    for field in free_fields:
        if field == "reason":
            continue
        _shrink_free_text(field, keep_nonempty=False)
        if len(_line(view)) <= limit:
            return view, _line(view)

    return view, _line(view)

def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="agentkit", description="Thin manager wrapper over mini-SWE-agent")
    p.add_argument("--runs-dir", dest="root_runs_dir", default=None, help="runs directory (default ~/.agentkit/runs or AGENTKIT_RUNS_DIR)")
    p.add_argument("--version", action="store_true", help="show version and exit")
    sub = p.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="manage runs")
    rsub = run.add_subparsers(dest="run_cmd")

    s = rsub.add_parser("start", help="start a run")
    s.add_argument("--repo", required=True)
    s.add_argument("--task", default=None)
    s.add_argument(
        "--task-brief",
        dest="task_brief",
        default=None,
        help="read exact task text from a brief.json (used by retry commands)",
    )
    s.add_argument("--key", default=None)
    s.add_argument("--base", default=None)
    s.add_argument("--wall-minutes", type=_finite_float, default=runner.DEFAULT_WALL_MINUTES)
    s.add_argument("--model", default=None)
    s.add_argument("--target-files", default=None)
    s.add_argument(
        "--environment",
        "--environment-json",
        dest="environment",
        default=None,
        help='environment spec as JSON, e.g. \'{"class":"docker","image":"...","cwd":"/testbed"}\'',
    )
    s.add_argument("--environment-class", dest="environment_class", default=None)
    s.add_argument("--docker-image", "--image", dest="docker_image", default=None)
    s.add_argument("--docker-cwd", "--cwd", dest="docker_cwd", default=None)
    s.add_argument("--group", default=None, help="best-of-N group id; runs share it")
    s.add_argument(
        "--insecure-key-in-worker",
        dest="insecure_key_in_worker",
        action="store_true",
        default=False,
        help=(
            "explicitly opt into the legacy in-worker API key path; noisy, "
            "tainted status key_mode=insecure_in_worker (never holder)"
        ),
    )
    s.add_argument(
        "--strict-isolation",
        dest="strict_isolation",
        action="store_true",
        default=False,
        help=(
            "refuse to start when kernel.yama.ptrace_scope is 0 or cannot be "
            "read (otherwise ptrace_scope=0 only warns)"
        ),
    )
    s.add_argument("--runs-dir", default=None)

    for name in ("status", "result", "cancel"):
        c = rsub.add_parser(name, help=f"{name} of a run")
        c.add_argument("run_id")
        c.add_argument("--runs-dir", default=None)

    lst = rsub.add_parser("list", help="list runs")
    lst.add_argument("--runs-dir", default=None)

    sv = sub.add_parser("supervise", help="run deterministic duty actions once")
    sv.add_argument("--once", action="store_true", help="drain pending terminal events and exit")
    sv.add_argument(
        "--allow-unisolated-key",
        action="store_true",
        help=(
            "explicitly allow holding the API key without UID/sandbox isolation "
            "(same-UID residual risk; also AGENTKIT_ALLOW_UNISOLATED_KEY=1)"
        ),
    )
    sv.add_argument(
        "--insecure-key-in-worker",
        dest="insecure_key_in_worker",
        action="store_true",
        default=False,
        help=(
            "explicitly allow legacy in-worker key mode for retries/queue "
            "continuations launched by this supervisor pass (tainted)"
        ),
    )
    sv.add_argument(
        "--key-handoff-refused",
        dest="key_handoff_refused",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    sv.add_argument("--runs-dir", default=None)
    sv.add_argument("--inbox", default=None, help="escalation card dir (default <runs_dir>/inbox)")
    # Private inherited pipe fds (never an env var/argv value): the key is
    # written only after the child signals sealed-ready on --sealed-ready-fd.
    sv.add_argument("--api-key-fd", dest="api_key_fd", type=_secret_fd_arg, default=None, help=argparse.SUPPRESS)
    sv.add_argument("--sealed-ready-fd", dest="sealed_ready_fd", type=_secret_fd_arg, default=None, help=argparse.SUPPRESS)
    sv.add_argument("--proxy-fd", dest="proxy_fd", type=_secret_fd_arg, default=None, help=argparse.SUPPRESS)

    ib = sub.add_parser("inbox", help="drain escalation cards")
    isub = ib.add_subparsers(dest="inbox_cmd")

    il = isub.add_parser("list", help="list escalation cards")
    il.add_argument("--runs-dir", default=None)
    il.add_argument("--inbox", default=None, help="escalation card dir (default <runs_dir>/inbox)")

    ia = isub.add_parser("ack", help="ack (remove) one escalation card")
    ia.add_argument("run_id")
    ia.add_argument("--runs-dir", default=None)
    ia.add_argument("--inbox", default=None, help="escalation card dir (default <runs_dir>/inbox)")

    ish = isub.add_parser("shadow", help="report patrol run ids missing from inbox/drain set")
    ish.add_argument("--runs-dir", default=None)
    ish.add_argument("--inbox", default=None, help="escalation card dir (default <runs_dir>/inbox)")
    ish.add_argument("--patrol-file", required=True)

    db = sub.add_parser("dashboard", help="write a static state page or serve it locally")
    db.add_argument("--runs-dir", default=None)
    db.add_argument("--out", default=None, help="write one self-contained HTML snapshot")
    db.add_argument("--serve", action="store_true", help="serve the dashboard over localhost")
    db.add_argument("--port", type=int, default=None, help="port for --serve (default 8765; 0 picks a free port)")
    db.add_argument(
        "--host",
        default="127.0.0.1",
        help=(
            "bind host for --serve (default 127.0.0.1; empty and '0' are "
            "rejected; type 0.0.0.0 or :: explicitly for a wildcard bind)"
        ),
    )
    db.add_argument(
        "--allow-host",
        dest="allow_hosts",
        action="append",
        default=None,
        help="extra Host header value to accept when serving (repeatable)",
    )

    doc = sub.add_parser("doctor", help="diagnose local manager setup")
    doc.add_argument("--runs-dir", default=None)

    gate = sub.add_parser("accept-gate", help="audit a patch for test cheating (issue #56)")
    gate.add_argument("--baseline", required=True, help="baseline repository directory")
    gate.add_argument("--patch", required=True, help="unified patch file to audit")
    gate.add_argument("--brief", default=None, help="brief text/JSON file")
    gate.add_argument("--brief-text", default=None, help="inline brief text")
    gate.add_argument("--protected", action="append", default=None, help="protected glob (repeatable)")
    return p


def _store(ns) -> RunStore:
    runs_dir = getattr(ns, "runs_dir", None) or getattr(ns, "root_runs_dir", None)
    return RunStore(runs_dir)


def _run_list_next(store: RunStore) -> str:
    return "agentkit run list" + st.runs_dir_flag(store.runs_dir)


def cmd_run_start(ns) -> int:
    store = _store(ns)
    task = ns.task
    task_brief = getattr(ns, "task_brief", None)
    if task_brief:
        if task is not None:
            raise UsageError("--task and --task-brief are mutually exclusive")
        brief_path = Path(task_brief).expanduser()
        if not brief_path.is_file():
            raise EnvError(f"task brief not found: {brief_path}")
        brief = read_json(brief_path)
        if not isinstance(brief, dict) or not isinstance(brief.get("task"), str):
            raise UsageError("task brief must be a JSON object with a string task")
        task = brief["task"]
    if task is None:
        raise UsageError("--task is required")
    target_files = None
    if ns.target_files:
        target_files = [x.strip() for x in ns.target_files.split(",") if x.strip()]
    out, rc = runner.start_run(
        store,
        repo=ns.repo,
        task=task,
        key=ns.key,
        base=ns.base,
        wall_minutes=ns.wall_minutes,
        model=ns.model,
        target_files=target_files,
        environment=ns.environment,
        docker_image=ns.docker_image,
        docker_cwd=ns.docker_cwd,
        environment_class=ns.environment_class,
        group=getattr(ns, "group", None),
        insecure_key_in_worker=bool(getattr(ns, "insecure_key_in_worker", False)),
        strict_isolation=bool(getattr(ns, "strict_isolation", False)),
    )
    emit(out)
    return rc


def cmd_run_status(ns) -> int:
    store = _store(ns)
    run_dir = store.checked_run_dir(ns.run_id)
    if not run_dir.is_dir():
        return env_fail(f"unknown run: {ns.run_id}", next_cmd=_run_list_next(store))
    status = runner.recover_status(store, ns.run_id)
    if status is None:
        return env_fail(f"run {ns.run_id} has no status.json", next_cmd=_run_list_next(store))
    if status.get("state") in ("done", "failed"):
        st.scrub_run_files(run_dir)
    view = runner.status_view(store, ns.run_id, status)
    view, _line = _bounded_status_view(view)
    emit(view)
    if status.get("state") == "failed":
        return ENV if view.get("reason") == "env_error" else FAILED
    return OK


def cmd_run_result(ns) -> int:
    store = _store(ns)
    run_dir = store.checked_run_dir(ns.run_id)
    if not run_dir.is_dir():
        return env_fail(f"unknown run: {ns.run_id}", next_cmd=_run_list_next(store))
    status = runner.recover_status(store, ns.run_id)
    if status is None:
        return env_fail(f"run {ns.run_id} has no status.json", next_cmd=_run_list_next(store))
    state = status.get("state")
    if state in ("done", "failed"):
        st.scrub_run_files(run_dir)
    if state == "running":
        view = {
            "run_id": ns.run_id,
            "state": "running",
            "next": runner.next_for(store, ns.run_id, status),
        }
        for flag_key in (
            "artifact_secret_detected",
            "artifact_secret_paths",
            "artifact_secret_warning",
        ):
            if flag_key in status:
                view[flag_key] = status[flag_key]
        emit(view)
        return OK
    if state == "done":
        patch = run_dir / "patch.diff"
        patch_issue = runner.done_patch_issue(run_dir)
        if patch_issue is not None:
            # status.json alone is advisory telemetry; do not present a
            # forged/incomplete done as a done-with-patch result, and never
            # hand back ``run result`` as next (that is a non-transient loop).
            honest = dict(status)
            honest["state"] = "failed"
            honest["reason"] = "crash"
            out = runner.status_view(store, ns.run_id, honest)
            out["state"] = "failed"
            out["reason"] = "crash"
            out["detail"] = runner.sanitize_text(
                f"run {ns.run_id} claims done but patch.diff is {patch_issue}"
            )
            out["next"] = _run_list_next(store)
            out.pop("patch", None)
            out, _line = _bounded_status_view(out, free_fields=("detail", "reason"))
            emit(out)
            return FAILED
        brief = read_json(run_dir / "brief.json") or {}
        view = {
            "run_id": ns.run_id,
            "state": "done",
            "patch": str(patch.resolve()),
            "files": status.get("files", []),
            "diffstat": status.get("diffstat", ""),
            "next": f"git -C {shlex.quote(str(brief.get('repo', '.')))} apply --check {shlex.quote(str(patch.resolve()))}",
        }
        for flag_key in (
            "artifact_secret_detected",
            "artifact_secret_paths",
            "artifact_secret_warning",
        ):
            if flag_key in status:
                view[flag_key] = status[flag_key]
        emit(view)
        return OK
    # failed
    brief = read_json(run_dir / "brief.json") or {}
    if brief.get("repo"):
        nxt = runner.retry_command(str(brief["repo"]), run_dir)
    else:
        nxt = _run_list_next(store)
    out = runner.status_view(store, ns.run_id, status)
    out["state"] = "failed"
    out["next"] = nxt
    # A normalized unknown reason already carries its original value in
    # detail; otherwise preserve the capped free-text detail as before.
    if not out.get("detail") and status.get("detail"):
        out["detail"] = runner.sanitize_text(str(status["detail"])[:300])
    out, _line = _bounded_status_view(out, free_fields=("detail", "reason"))
    emit(out)
    return ENV if out.get("reason") == "env_error" else FAILED


def cmd_run_cancel(ns) -> int:
    store = _store(ns)
    store.checked_run_dir(ns.run_id)
    out, rc = runner.cancel_run(store, ns.run_id)
    emit(out)
    return rc


def cmd_run_list(ns) -> int:
    store = _store(ns)
    runs = []
    if store.runs_dir.is_dir():
        # Share ONE duty-settle budget across the list.  A per-run wait made a
        # list of N unacked terminal runs take N * 1.5 s (issue #64).
        duty_deadline = time.monotonic() + runner.DUTY_SETTLE_WAIT_S
        ignored = {"worktrees", "queue", "inbox", "groups"}
        for entry in sorted(store.runs_dir.iterdir()):
            if (
                not entry.is_dir()
                or entry.is_symlink()
                or entry.name in ignored
                or entry.name.startswith(".")
            ):
                continue
            try:
                # Do not pre-filter on status.json being a regular file: a
                # directory/symlink/missing path is exactly the corrupt case
                # recovery (and the guardian) must heal and surface (issue #99).
                status = runner.recover_status(
                    store, entry.name, duty_deadline=duty_deadline
                )
                if not isinstance(status, dict):
                    continue
                if status.get("state") not in ("running", "done", "failed"):
                    continue
                try:
                    elapsed = int(status.get("elapsed_s", 0) or 0)
                except (TypeError, ValueError, OverflowError):
                    elapsed = 0
                if status.get("state") == "running":
                    elapsed = runner.status_view(store, entry.name, status)["elapsed_s"]
                runs.append(
                    {
                        "run_id": entry.name,
                        "state": status.get("state"),
                        "elapsed_s": elapsed,
                    }
                )
            except Exception:  # noqa: BLE001 - one poisoned run must not break list
                continue
    emit({"runs": runs})
    return OK


def _supervise_clean_intermediate(ns, store: RunStore) -> int | None:
    """Replace this CLI process with a clean, isolated ``supervise --once``.

    Issue #63: ``os.execve`` avoids a key-holding parent above sealed checks.
    Issue #73: the replacement interpreter is started with ``-I -S`` and an
    explicit sys.path, never inheriting PYTHONPATH/cwd/sitecustomize from a
    worker-writable directory; and the key is only passed over a private fd
    when key_handoff_allowed() permits it (true isolation or explicit opt-in).

    Issue #112 M4: a pre-filled secret pipe before ``execve`` would reopen the
    same pre-seal fd window as K1.  When this process already legitimately
    holds an allowed key (sealed, dumpable=0), scrub the environment in place
    and continue in the same sealed process instead of exec'ing with a
    pre-filled fd.  Keyless/refused paths still exec cleanly with no fd.
    """
    key = (
        st.get_process_api_key()
        or os.environ.get("AGENTKIT_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
    )
    if key and st.key_handoff_allowed():
        clean_env = st.worker_env(
            home_parent=store.runs_dir,
            home_prefix=".supervisor-home-",
        )
        os.environ.clear()
        os.environ.update(clean_env)
        try:
            os.chdir("/")
        except OSError:
            pass
        return None
    refused = bool(key) and not st.key_handoff_allowed()
    if not st.key_handoff_allowed():
        st.clear_process_api_key()
        key = None
    args = ["supervise", "--once", "--runs-dir", str(store.runs_dir)]
    if refused:
        args.append("--key-handoff-refused")
    inbox = getattr(ns, "inbox", None)
    if inbox:
        args += ["--inbox", str(inbox)]
    if getattr(ns, "allow_unisolated_key", False):
        args.append("--allow-unisolated-key")
    if getattr(ns, "insecure_key_in_worker", False):
        args.append("--insecure-key-in-worker")
    cmd = st.isolated_python_command("agentkit.cli:main", args)
    env = st.worker_env(
        home_parent=store.runs_dir,
        home_prefix=".supervisor-home-",
    )
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 - captured stream without fileno
        pass
    try:
        os.chdir("/")
        os.execve(sys.executable, cmd, env)
    except OSError as e:
        if read_fd is not None:
            try:
                os.close(read_fd)
            except OSError:
                pass
        raise EnvError(f"cannot exec clean supervisor: {e}") from e
    return ENV  # unreachable


def cmd_supervise(ns) -> int:
    if not getattr(ns, "once", False):
        raise UsageError("supervise requires --once (no daemon)")
    # Key handed over by a worker/daemon over a private pipe fd (issue #58).
    # Validate before reading: fd 1 used to be read+closed, swallowing stdout,
    # and huge ints raised OverflowError (issue #65).
    if getattr(ns, "allow_unisolated_key", False):
        os.environ[st.UNISOLATED_KEY_OPT_IN_ENV] = "1"
    fd = getattr(ns, "api_key_fd", None)
    ready_fd = getattr(ns, "sealed_ready_fd", None)
    proxy_fd = getattr(ns, "proxy_fd", None)
    if fd is not None and not st.secret_fd_ready(fd):
        raise UsageError("--api-key-fd must be an open inherited pipe fd >= 3")
    if ready_fd is not None and not st.writable_pipe_fd_ready(ready_fd):
        raise UsageError("--sealed-ready-fd must be an open inherited writable pipe fd >= 3")
    if proxy_fd is not None and not st.secret_fd_ready(proxy_fd):
        raise UsageError("--proxy-fd must be an open inherited pipe fd >= 3")
    if fd is not None or ready_fd is not None or proxy_fd is not None:
        # Seal and verify before signalling ready or reading any secret fd.
        if not supervisor.seal_supervisor_for_key_handoff():
            for target in (fd, ready_fd, proxy_fd):
                if target is not None:
                    try:
                        os.close(target)
                    except OSError:
                        pass
            raise EnvError(
                "supervisor could not seal (dumpable=0, TracerPid=0) before key handoff"
            )
    if ready_fd is not None:
        try:
            os.write(ready_fd, supervisor.SUPERVISOR_READY_MARKER)
        except OSError as e:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise EnvError("supervisor could not signal sealed-ready") from e
        finally:
            try:
                os.close(ready_fd)
            except OSError:
                pass
    env_key_present = bool(
        os.environ.get("AGENTKIT_API_KEY") or os.environ.get("OPENAI_API_KEY")
    )
    had_key = bool(fd is not None or st.get_process_api_key() or env_key_present)
    # Refuse to even read the credential from the handoff fd when no true
    # isolation is available and the operator has not opted in.
    refused = bool(had_key and not st.key_handoff_allowed())
    if fd is not None and not st.key_handoff_allowed():
        try:
            os.close(fd)
        except OSError:
            pass
        fd = None
    api_key = st.read_secret_fd(fd)
    if proxy_fd is not None:
        proxy_creds = st.read_proxy_credentials_fd(proxy_fd)
        if proxy_creds:
            st.set_process_proxy_credentials(proxy_creds)
    if api_key:
        st.set_process_api_key(api_key)
    elif not st.key_handoff_allowed():
        st.clear_process_api_key()
    store = _store(ns)
    store.cleanup_all_status_garbage()
    if not api_key and st.env_needs_scrub():
        # This process still carries credentials (or non-whitelisted env).
        # M4: if an allowed key is already held, scrub in place and continue
        # sealed; otherwise exec a clean keyless supervisor (no secret window).
        clean_rc = _supervise_clean_intermediate(ns, store)
        if clean_rc is not None:
            return clean_rc
    refusal = bool(refused or getattr(ns, "key_handoff_refused", False))
    out, rc = supervisor.supervise_once(
        store,
        inbox=getattr(ns, "inbox", None),
        key_handoff_refused=refusal,
        insecure_key_in_worker=bool(getattr(ns, "insecure_key_in_worker", False)),
    )
    if refusal:
        out["key_handoff"] = "refused_no_isolation"
        out.setdefault("key_handoff_reason", supervisor.KEY_HANDOFF_REFUSED_REASON)
        out.setdefault("reason", supervisor.KEY_HANDOFF_REFUSED_REASON)
    emit(out)
    return rc


def cmd_inbox_list(ns) -> int:
    store = _store(ns)
    out, rc = inbox_mod.list_cards(store, inbox=getattr(ns, "inbox", None))
    emit(out)
    return rc


def cmd_inbox_ack(ns) -> int:
    st.validate_run_id(ns.run_id)
    store = _store(ns)
    out, rc = inbox_mod.ack_card(
        store, ns.run_id, inbox=getattr(ns, "inbox", None)
    )
    emit(out)
    return rc


def cmd_inbox_shadow(ns) -> int:
    store = _store(ns)
    out, rc = inbox_mod.shadow(
        store, ns.patrol_file, inbox=getattr(ns, "inbox", None)
    )
    emit(out)
    return rc


def cmd_dashboard(ns) -> int:
    if bool(ns.out) == bool(ns.serve):
        raise UsageError("dashboard requires exactly one of --out FILE or --serve")
    runs_dir = getattr(ns, "runs_dir", None) or getattr(ns, "root_runs_dir", None)
    store = RunStore(runs_dir)
    if ns.out:
        out, rc = dashboard_mod.write_static(store.runs_dir, ns.out)
        emit(out)
        return rc
    if ns.port is not None and (ns.port < 0 or ns.port > 65535):
        raise UsageError("--port must be between 0 and 65535")
    try:
        host = dashboard_mod.validate_bind_host(ns.host)
    except ValueError as e:
        raise UsageError(str(e)) from e
    allow_hosts: list[str] = []
    for raw in getattr(ns, "allow_hosts", None) or []:
        normalized = dashboard_mod._normalize_host_header(raw)
        if normalized is None:
            raise UsageError(f"invalid --allow-host: {raw!r}")
        allow_hosts.append(normalized)
    port = 8765 if ns.port is None else ns.port
    return dashboard_mod.serve_runs(
        store.runs_dir, host=host, port=port, allow_hosts=allow_hosts
    )


def cmd_accept_gate(ns) -> int:
    from agentkit_accept import cheat

    try:
        brief = cheat._read_brief(ns)
        result = cheat.audit_patch_file(
            ns.baseline, ns.patch, brief=brief, protected_paths=ns.protected
        )
    except (OSError, ValueError):
        emit(
            {
                "error": "cannot read baseline or patch",
                "reason": "env_error",
                "next": "agentkit accept-gate --baseline D --patch F",
            }
        )
        return ENV
    emit(result)
    return OK if result["ok"] else FAILED


def cmd_doctor(ns) -> int:
    runs_dir = getattr(ns, "runs_dir", None) or getattr(ns, "root_runs_dir", None)
    report = doctor_mod.run_doctor(
        runs_dir, env=getattr(ns, "_doctor_env_snapshot", None)
    )
    emit(report)
    return OK if report.get("ok") else FAILED


def _command_needs_api_key(ns) -> bool:
    """True only for commands that may legitimately start a keyed run."""
    if getattr(ns, "version", False):
        return False
    if ns.cmd == "supervise":
        return True
    return ns.cmd == "run" and getattr(ns, "run_cmd", None) == "start"


def _command_is_keyless(ns) -> bool:
    """Commands that never read or hold the API key.

    ``run cancel`` is keyless but mutating, so "keyless" is the honest
    category name; it is not a read-only command.
    """
    return not _command_needs_api_key(ns)


def _scrub_inherited_key_env() -> None:
    """Remove inherited credential variables so no child or /proc sees them."""
    for name in list(os.environ):
        if name in ("AGENTKIT_API_KEY", "OPENAI_API_KEY") or st.is_secret_env_name(name):
            os.environ.pop(name, None)


def _doctor_env_snapshot() -> dict[str, str]:
    """Presence-only env view for ``doctor`` captured before key scrubbing.

    The API-key value is replaced by a non-secret sentinel: doctor reports only
    whether required names are set and must never retain or print the key.
    """
    snapshot: dict[str, str] = {}
    for name in ("AGENTKIT_MODEL", "AGENTKIT_API_BASE", "AGENTKIT_API_KEY"):
        value = os.environ.get(name)
        if value is None:
            continue
        if name == "AGENTKIT_API_KEY" and value.strip():
            snapshot[name] = "<set>"
        else:
            snapshot[name] = value
    return snapshot


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        ns = parser.parse_args(argv)
        # K3: every CLI command seals itself (dumpable=0 when credentials are
        # inherited) BEFORE any env API-key value is read into a process key.
        # A keyless command must not leave inherited key variables in the
        # environment its children receive.
        st.harden_if_credentials()
        if _command_needs_api_key(ns):
            if not st.get_process_api_key():
                st.set_process_api_key(
                    os.environ.get("AGENTKIT_API_KEY") or os.environ.get("OPENAI_API_KEY")
                )
        elif _command_is_keyless(ns):
            if ns.cmd == "doctor":
                ns._doctor_env_snapshot = _doctor_env_snapshot()
            _scrub_inherited_key_env()
        if ns.version:
            if ns.cmd is not None:
                raise UsageError("--version cannot be combined with a command")
            sys.stdout.write(f"{__version__}\n")
            sys.stdout.flush()
            return OK
        if ns.cmd == "doctor":
            handler = cmd_doctor
        elif ns.cmd == "accept-gate":
            handler = cmd_accept_gate
        elif ns.cmd == "dashboard":
            handler = cmd_dashboard
        elif ns.cmd == "supervise":
            handler = cmd_supervise
        elif ns.cmd == "inbox" and getattr(ns, "inbox_cmd", None):
            handler = {
                "list": cmd_inbox_list,
                "ack": cmd_inbox_ack,
                "shadow": cmd_inbox_shadow,
            }[ns.inbox_cmd]
        elif ns.cmd == "run" and getattr(ns, "run_cmd", None):
            handler = {
                "start": cmd_run_start,
                "status": cmd_run_status,
                "result": cmd_run_result,
                "cancel": cmd_run_cancel,
                "list": cmd_run_list,
            }[ns.run_cmd]
        else:
            raise UsageError(
                "expected: agentkit run start|status|result|cancel|list"
                " | agentkit supervise --once"
                " | agentkit inbox list|ack|shadow"
                " | agentkit dashboard --runs-dir D --out FILE|--serve"
                " | agentkit doctor [--runs-dir D]"
                " | agentkit accept-gate --baseline D --patch F"
            )
        try:
            return handler(ns)
        except UsageError as e:
            return usage_fail(str(e))
        except EnvError as e:
            next_cmd = "agentkit run list"
            if hasattr(ns, "runs_dir") or hasattr(ns, "root_runs_dir"):
                next_cmd = _run_list_next(_store(ns))
            return env_fail(str(e), reason=e.reason, next_cmd=next_cmd)
        except OSError as e:
            next_cmd = "agentkit run list"
            if hasattr(ns, "runs_dir") or hasattr(ns, "root_runs_dir"):
                next_cmd = _run_list_next(_store(ns))
            return env_fail(str(e), next_cmd=next_cmd)
    except UsageError as e:
        return usage_fail(str(e))
    except SystemExit as e:
        return int(e.code or 0)
    except (RecursionError, UnicodeError, json.JSONDecodeError) as e:
        next_cmd = "agentkit run list"
        try:
            if "ns" in locals() and (
                hasattr(ns, "runs_dir") or hasattr(ns, "root_runs_dir")
            ):
                next_cmd = _run_list_next(_store(ns))
        except Exception:  # noqa: BLE001 - error reporting must never crash
            pass
        return env_fail(
            st.redact_text(f"malformed JSON input: {type(e).__name__}: {e}"),
            reason="env_error",
            next_cmd=next_cmd,
        )
    except Exception as e:  # noqa: BLE001 - contract: never emit a traceback
        next_cmd = "agentkit run list"
        try:
            if "ns" in locals() and (
                hasattr(ns, "runs_dir") or hasattr(ns, "root_runs_dir")
            ):
                next_cmd = _run_list_next(_store(ns))
        except Exception:  # noqa: BLE001
            pass
        return env_fail(
            st.redact_text(f"internal error: {type(e).__name__}: {e}"),
            reason="env_error",
            next_cmd=next_cmd,
        )


if __name__ == "__main__":
    raise SystemExit(main())
