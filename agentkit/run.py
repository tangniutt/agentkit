# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
#
# _spawn/_kill_group adapt the process-group handling of mini-swe-agent
#   src/minisweagent/environments/local.py  (https://github.com/SWE-agent/mini-swe-agent)
#   Copyright (c) 2025 Kilian A. Lieret and Carlos E. Jimenez, MIT License (see NOTICE).
"""M-08 run: timeout, process-group kill, exit code + duration, stderr tail first, full log on disk."""

from __future__ import annotations

import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

from . import permissions
from .compress import SEVERITY, is_severe
from .core import AKError, Ctx, Result, dumps, envelope, room_for
from .redact import redact, redact_stream

DEFAULT_TIMEOUT = 120
RUN_FILTER_MAX_BYTES = 2 << 20
RUN_FILTER_HEAD_BYTES = 64 << 10
RUN_FILTER_TAIL_BYTES = RUN_FILTER_MAX_BYTES
RUN_FILTER_MAX_SEVERE_LINES = 64
RUN_FILTER_MAX_SEVERE_CHARS = 4096
RUN_READ_TAIL_LINES = 2000
_IO_CHUNK_BYTES = 1 << 20
_SEVERE_BYTES = re.compile(SEVERITY.pattern.encode("utf-8"), re.MULTILINE)
_SEVERE_SCAN_OVERLAP = 256
_SEVERE_HINTS = (
    b"err", b"fail", b"exception", b"traceback", b"assert", b"panic", b"fatal", b"critical", b"severe",
    b"denied", b"refused", b"timed out", b"timeout", b"abort", b"segmentation fault", b"oomkilled",
    b"out of memory", b"unreachable", b"corrupt", b"deadlock", b"\xe2\x9c\x96", b"\xe2\x9c\x97",
    b"\xe2\x9c\x98", b"\ne", b"\n>", *(f"ts{i}".encode() for i in range(10)),
)
_SEVERE_HINT_GROUPS = tuple(
    (first, tuple(h for h in _SEVERE_HINTS if h[0] == first))
    for first in dict.fromkeys(h[0] for h in _SEVERE_HINTS)
)
ACTIVE: set = set()  # running Popen objects; the task watchdog kills their groups on budget/cancel
_ACTIVE_JOBS: dict = {}


class RunInterrupted(KeyboardInterrupt):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _windows_job(proc: subprocess.Popen):
    import ctypes

    kernel = ctypes.windll.kernel32
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise OSError("CreateJobObjectW failed")
    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32)]
    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [("ReadOperationCount", ctypes.c_uint64), ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64), ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64), ("OtherTransferCount", ctypes.c_uint64)]
    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", IO_COUNTERS)]
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        kernel.CloseHandle(job)
        raise OSError("SetInformationJobObject failed")
    if not kernel.AssignProcessToJobObject(job, int(proc._handle)):
        kernel.CloseHandle(job)
        raise OSError("AssignProcessToJobObject failed")
    return job


def _close_windows_job(proc: subprocess.Popen):
    import ctypes

    job = _ACTIVE_JOBS.pop(proc, None)
    if job:
        ctypes.windll.kernel32.CloseHandle(job)


def kill_active(reason=None):
    for proc in list(ACTIVE):
        if reason and not getattr(proc, "_agentkit_interrupt", None):
            proc._agentkit_interrupt = reason
        try:
            _kill_group(proc)
        except Exception:
            pass


def _kill_group(proc: subprocess.Popen):
    if os.name != "posix":
        job = _ACTIVE_JOBS.get(proc)
        if job:
            import ctypes

            ctypes.windll.kernel32.TerminateJobObject(job, 1)
        else:
            proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=2)
            # leader gone; still SIGKILL the group to catch stragglers
        except subprocess.TimeoutExpired:
            continue
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def execute(command: str, cwd: Path, timeout: float, log_dir: Path, env: Optional[dict] = None,
            on_start=None) -> dict:
    """Run a shell command; stdout/stderr go to files (no pipe deadlocks). Returns raw facts."""
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}-{int(time.time() * 1000) % 100000}"
    out_p = log_dir / f"run-{stamp}.stdout.log"
    err_p = log_dir / f"run-{stamp}.stderr.log"
    t0 = time.monotonic()
    timed_out = False
    with open(out_p, "wb") as fo, open(err_p, "wb") as fe:
        windows_path = bool(re.search(r"[A-Za-z]:[\\/]", command))
        bash = shutil.which("bash") if os.name == "nt" and not windows_path else None
        if bash:
            proc = subprocess.Popen([bash, "-c", command], cwd=str(cwd), stdout=fo, stderr=fe,
                                    stdin=subprocess.DEVNULL, env=env)
        else:
            proc = subprocess.Popen(
                command, shell=True, cwd=str(cwd), stdout=fo, stderr=fe, stdin=subprocess.DEVNULL,
                start_new_session=os.name == "posix", env=env,
            )
        ACTIVE.add(proc)
        if os.name == "nt":
            try:
                _ACTIVE_JOBS[proc] = _windows_job(proc)
            except OSError:
                pass
        if on_start is not None:
            on_start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(proc)
            proc.wait()
        except KeyboardInterrupt as e:
            proc._agentkit_interrupt = getattr(e, "reason", "SIGINT")
            _kill_group(proc)
            proc.wait()
        else:
            # leader exited: reap any background children left in its group/job
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            else:
                _kill_group(proc)
        finally:
            ACTIVE.discard(proc)
            if os.name == "nt":
                _close_windows_job(proc)
    dur = time.monotonic() - t0
    if os.name == "nt" and bash:
        for p in (out_p, err_p):
            data = p.read_bytes()
            if b"\r\n" in data:
                p.write_bytes(data.replace(b"\r\n", b"\n"))
    for p in (out_p, err_p):
        _redact_file(p)
    reason = getattr(proc, "_agentkit_interrupt", None)
    if reason:
        raise RunInterrupted(reason)
    return {"exit_code": proc.returncode, "timed_out": timed_out, "duration_s": round(dur, 2),
            "stdout_log": out_p, "stderr_log": err_p}


def _redact_file(p: Path):
    try:
        src = p.open("rb")
    except OSError:
        return
    try:
        fd, name = tempfile.mkstemp(prefix=f".{p.name}.", dir=p.parent)
    except OSError:
        src.close()
        raise
    tmp = Path(name)
    try:
        with src, os.fdopen(fd, "wb") as dst:
            changed = redact_stream(src, dst)
        if changed:
            os.chmod(tmp, stat.S_IMODE(p.stat().st_mode))
            os.replace(tmp, p)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _text_lines(text: str) -> int:
    return text.count("\n") + (0 if text.endswith("\n") or not text else 1)


def _path_sample(p: Path, max_chars: int, head_first: bool) -> tuple[str, int, bool]:
    size = p.stat().st_size
    if size <= RUN_FILTER_MAX_BYTES:
        text = p.read_bytes().decode("utf-8", "replace")
        return text, _text_lines(text), False
    byte_limit = max(1, max_chars) * 4 + 4
    with p.open("rb") as f:
        if head_first:
            data = f.read(byte_limit)
        else:
            f.seek(max(0, size - byte_limit))
            data = f.read(byte_limit)
    limited = len(data) < size
    if not head_first and limited:
        while data and data[0] & 0xC0 == 0x80:
            data = data[1:]
    return data.decode("utf-8", "replace"), _lines(p), limited


def tail(p: Path, max_chars: int) -> tuple[str, bool, int]:
    """Last max_chars of a log (aligned to a line). Returns (text, cut, total_lines)."""
    text, total, limited = _path_sample(p, max_chars, False)
    if not limited and len(text) <= max_chars:
        return text, False, total
    t = text[-max_chars:] if max_chars > 0 else ""
    nl = t.find("\n")
    if 0 <= nl < len(t) // 3:
        t = t[nl + 1:]
    return "…" + t, True, total


def fit_tails(err_p, out_p, room: int, head_first: bool = False) -> tuple[str, str, bool, bool, int, int]:
    """Split room between stderr (priority) and stdout. Sizes are measured as JSON-escaped chars.
    err_p / out_p: log paths or already-filtered text."""
    room = max(0, room)
    if isinstance(err_p, str):
        err_raw, err_total, err_limited = err_p, None, False
    else:
        err_raw, err_total, err_limited = _path_sample(err_p, room, head_first)
    if isinstance(out_p, str):
        out_raw, out_total, out_limited = out_p, None, False
    else:
        out_raw, out_total, out_limited = _path_sample(out_p, room, head_first)

    def jlen(s):
        return len(dumps(s))

    e_need, o_need = jlen(err_raw), jlen(out_raw)
    if err_limited:
        e_need = max(e_need, room + 1)
    if out_limited:
        o_need = max(o_need, room + 1)
    e_room = min(e_need, max(room // 2, room - o_need))
    o_room = max(0, room - min(e_need, e_room))

    def cut(raw, r, total, limited):
        r = max(0, r)
        if not raw:
            return "", False, 0
        if total is None:
            total = _text_lines(raw)

        if jlen(raw) <= r:
            return raw, limited, total
        lo = max(0, r - 10)
        if head_first:
            t = raw[:lo] if lo else ""
            while t and jlen(t) + 3 > r:
                t = t[: len(t) - len(t) // 8 - 1]
            return (t + "…") if t else "", True, total
        t = raw[-lo:] if lo else ""
        while t and jlen(t) + 3 > r:
            t = t[len(t) // 8 + 1:]
        return ("…" + t) if t else "", True, total

    e, e_cut, e_total = cut(err_raw, e_room, err_total, err_limited)
    o, o_cut, o_total = cut(out_raw, o_room, out_total, out_limited)
    return e, o, e_cut, o_cut, e_total, o_total


def cmd_run(ctx: Ctx, a) -> Result:
    v = permissions.check(a.command, ctx.config)
    if not v.allowed:
        raise AKError(
            f"refused by permission rule '{v.rule}'",
            f"{v.why} (segment: {(v.segment or '')[:120]})",
            "ask the human to run it, or allow it in .agentkit/config.toml [run] allow=[...]",
            data={"rule": v.rule, "denied": True},
        )
    timeout = a.timeout or float(ctx.config.get("run", {}).get("timeout", DEFAULT_TIMEOUT))
    cwd = ctx.resolve(a.cwd) if a.cwd else ctx.cwd
    r = execute(a.command, cwd, timeout, ctx.state("logs"), on_start=ctx.on_run_start)
    so, se = ctx.rel(r["stdout_log"]), ctx.rel(r["stderr_log"])
    data = {
        "exit_code": r["exit_code"],
        "timed_out": r["timed_out"],
        "duration_s": r["duration_s"],
        "stderr_tail": "",
        "stdout_tail": "",
        "logs": {"stderr": se, "stdout": so},
    }
    if r["timed_out"]:
        data["note"] = f"killed process group after {timeout:g}s"
    err_txt, out_txt, filt = filter_streams(a.command, r["stderr_log"], r["stdout_log"],
                                            enabled=compression_on(ctx.config, "run_filters") and not getattr(a, "raw", False))
    if filt:
        # C-08: command-aware filter; the raw output stays in the logs (agentkit logs ID --raw)
        data["filtered"] = filt
    room = room_for(ctx, data, reserve=len(ctx.next_cmd("read", f"{so}:1-999999")) + 60)
    e, o, e_cut, o_cut, e_total, o_total = fit_tails(err_txt, out_txt, room, head_first=bool(filt and filt.pop("_head", False)))
    data["stderr_tail"], data["stdout_tail"] = e, o
    if e_cut:
        e_total = _lines(r["stderr_log"])
    if o_cut:
        o_total = _lines(r["stdout_log"])
    truncated = e_cut or o_cut
    log = None
    total = 0
    if e_cut and e_total > 0:
        log, total = r["stderr_log"], e_total
    elif o_cut and o_total > 0:
        log, total = r["stdout_log"], o_total
    nxt = read_next(ctx, log, total) if log else None

    def fits(payload, is_truncated, next_cmd):
        env = envelope(True, payload, None, is_truncated, next_cmd)
        return len(dumps(redact(env))) <= ctx.budget_chars

    if fits(data, truncated, nxt):
        return Result(data, truncated, nxt)
    compact = {key: data[key] for key in ("exit_code", "timed_out", "duration_s")}
    essential = {key: compact[key] for key in ("exit_code", "timed_out")}
    candidates = [nxt] if nxt else []
    if log:
        candidates.append(ctx.next_cmd("read", ctx.rel(log)))
    candidates.append(ctx.with_args({"--budget": ctx.budget * 2}))
    for payload in (compact, essential):
        for candidate in candidates:
            if fits(payload, True, candidate):
                return Result(payload, True, candidate)
    raise AKError("output budget too small", "raise --budget to retain run results", None, code="AK-BUDGET")


def _lines(p: Path) -> int:
    count, last = 0, b""
    with p.open("rb") as f:
        while chunk := f.read(_IO_CHUNK_BYTES):
            count += chunk.count(b"\n")
            last = chunk[-1:]
    return count + (1 if last and last != b"\n" else 0)


def read_next(ctx: Ctx, p: Path, total: int) -> str:
    rel = ctx.rel(p)
    if p.stat().st_size > RUN_FILTER_MAX_BYTES:
        start = max(1, total - RUN_READ_TAIL_LINES + 1)
        return ctx.next_cmd("read", f"{rel}:{start}-{total}")
    return ctx.next_cmd("read", f"{rel}:1-{total}")


def compression_on(config: dict, part: str) -> bool:
    c = config.get("compress") or {}
    return bool(c.get("enabled", True)) and bool(c.get(part, True))


def _severe_excerpt(p: Path, offset: int) -> tuple[str, int, int]:
    with p.open("rb") as f:
        start, pos = 0, offset
        while pos:
            size = min(_IO_CHUNK_BYTES, pos)
            f.seek(pos - size)
            block = f.read(size)
            nl = block.rfind(b"\n")
            if nl >= 0:
                start = pos - size + nl + 1
                break
            pos -= size
        pos, end = offset, p.stat().st_size
        while pos < end:
            f.seek(pos)
            block = f.read(_IO_CHUNK_BYTES)
            nl = block.find(b"\n")
            if nl >= 0:
                end = pos + nl
                break
            pos += len(block)
        max_bytes = RUN_FILTER_MAX_SEVERE_CHARS * 4 + 4
        excerpt_start = start
        if offset - start > max_bytes // 2:
            excerpt_start = max(start, offset - 1024)
        f.seek(excerpt_start)
        raw = f.read(min(end - excerpt_start, max_bytes))
    text = raw.decode("utf-8", "replace").rstrip("\r")
    if excerpt_start > start:
        text = "…" + text
    if excerpt_start + len(raw) < end:
        text += "…"
    if len(text) > RUN_FILTER_MAX_SEVERE_CHARS:
        text = text[:RUN_FILTER_MAX_SEVERE_CHARS - 1] + "…"
    return text, start, end


def _severe_candidates(data: bytes, base: int):
    if not data.isascii():
        pos = 0
        for line in data.split(b"\n"):
            if is_severe(line.decode("utf-8", "replace")):
                yield base + pos
            pos += len(line) + 1
        return
    lowered = data.lower()
    if not any(first in lowered and any(h in lowered for h in hints)
               for first, hints in _SEVERE_HINT_GROUPS):
        return
    for match in _SEVERE_BYTES.finditer(data):
        yield base + match.start()


def _bounded_view(p: Path, keep_severe: bool = True) -> tuple[str, int]:
    size = p.stat().st_size
    head, tail = bytearray(), bytearray()
    tail_limit = min(RUN_FILTER_TAIL_BYTES, max(0, size - RUN_FILTER_HEAD_BYTES))
    tail_start = size - tail_limit
    total, offset, last = 0, 0, b""
    severe, skip_until, overlap = [], 0, b""
    with p.open("rb") as f:
        while chunk := f.read(_IO_CHUNK_BYTES):
            start = offset
            offset += len(chunk)
            total += chunk.count(b"\n")
            last = chunk[-1:]
            if len(head) < RUN_FILTER_HEAD_BYTES:
                head.extend(chunk[:RUN_FILTER_HEAD_BYTES - len(head)])
            tail.extend(chunk)
            if len(tail) > tail_limit:
                del tail[:len(tail) - tail_limit]
            if keep_severe and len(severe) < RUN_FILTER_MAX_SEVERE_LINES:
                data = overlap + chunk
                base = start - len(overlap)
                for at in _severe_candidates(data, base):
                    if at < skip_until or at < RUN_FILTER_HEAD_BYTES or at >= tail_start:
                        continue
                    text, _, line_end = _severe_excerpt(p, at)
                    skip_until = line_end
                    if is_severe(text):
                        severe.append(text)
                        if len(severe) == RUN_FILTER_MAX_SEVERE_LINES:
                            break
                overlap = data[-_SEVERE_SCAN_OVERLAP:]
    total += 1 if last and last != b"\n" else 0
    head_raw, tail_raw = bytes(head), bytes(tail)
    base_lines = sum(
        data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        for data in (head_raw, tail_raw)
    )
    omitted = max(0, total - base_lines - len(severe))
    marker = f"… [{omitted} lines omitted; {len(severe)} severe lines kept] …"
    parts = []

    def add(text):
        if not text:
            return
        if parts and not parts[-1].endswith("\n"):
            parts[-1] += "\n"
        parts.append(text)

    add(head_raw.decode("utf-8", "replace"))
    if severe:
        add(tail_raw.decode("utf-8", "replace"))
    add(marker)
    if severe:
        for text in severe:
            add(text)
    else:
        add(tail_raw.decode("utf-8", "replace"))
    return "".join(parts), total


def filter_streams(command: str, err_p: Path, out_p: Path, enabled: bool = True):
    """C-08: apply the command-aware filter to stderr and stdout. Returns (err, out, info|None)."""
    err_big = err_p.stat().st_size > RUN_FILTER_MAX_BYTES
    out_big = out_p.stat().st_size > RUN_FILTER_MAX_BYTES
    if err_big or out_big:
        if err_big:
            err, e_total = _bounded_view(err_p, keep_severe=enabled)
        else:
            err = err_p.read_bytes().decode("utf-8", "replace")
            e_total = _text_lines(err)
        if out_big:
            out, o_total = _bounded_view(out_p, keep_severe=enabled)
        else:
            out = out_p.read_bytes().decode("utf-8", "replace")
            o_total = _text_lines(out)
        if not enabled:
            return err, out, None
        from .compress import compress, select_filter

        sample = "\n".join(
            text[:RUN_FILTER_HEAD_BYTES] + "\n" + text[-RUN_FILTER_HEAD_BYTES:]
            for text in (out, err) if text
        )
        f = select_filter(command, sample)
        e2, ei = compress(command, err, filt=f)
        o2, oi = compress(command, out, filt=f)
        if not (ei["applied"] or oi["applied"]):
            return err, out, None
        shown = ei["lines"] + oi["lines"]
        run_id = err_p.name.replace(".stderr.log", "")
        info = {"filter": f["id"], "lines": f"{shown}/{e_total + o_total}",
                "raw": f"agentkit logs {run_id} --raw"}
        if f.get("fit") == "head":
            info["_head"] = True
        return e2, o2, info

    err = err_p.read_bytes().decode("utf-8", "replace")
    out = out_p.read_bytes().decode("utf-8", "replace")
    if not enabled:
        return err, out, None
    from .compress import compress, select_filter

    f = select_filter(command, out + "\n" + err)
    e2, ei = compress(command, err, filt=f)
    o2, oi = compress(command, out, filt=f)
    if not (ei["applied"] or oi["applied"]):
        return err, out, None
    raw = ei["raw_lines"] + oi["raw_lines"]
    shown = (ei["lines"] if ei["applied"] else ei["raw_lines"]) + (oi["lines"] if oi["applied"] else oi["raw_lines"])
    run_id = err_p.name.replace(".stderr.log", "")
    info = {"filter": f["id"], "lines": f"{shown}/{raw}", "raw": f"agentkit logs {run_id} --raw"}
    if f.get("fit") == "head":
        info["_head"] = True
    return e2, o2, info


_ = tail
