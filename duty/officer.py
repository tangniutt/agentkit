#!/usr/bin/env python3
# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Duty officer: bounded, deterministic watch over box worker jobs.

This is the enforcement core. Every hard limit lives here, in code, and is
never delegated to a model's discretion. The officer may:

  * restart a dead job, up to the cap written in the state file;
  * feed the next brief that the manager queued in advance;
  * run the test command and capture evidence;
  * stop a job that makes no progress;
  * append to the handover log.

It may not raise its own cap, write briefs/contracts, merge, tag, release,
push, or declare acceptance passed. An inbox request for any of those is
refused and logged. Screening by a different-company model is optional, is
never required, and never counts as a pass.

Standard library only. On-demand process, never a daemon.
"""

import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

WORK_DIR_DEFAULT = Path.home() / "agentkit-work"
REPO_DEFAULT = Path.home() / "repos" / "agentkit"
BRIEF_DEFAULT = Path(__file__).resolve().parent / "officer-brief.md"
POLL_DEFAULT = 30.0
MAX_RUNTIME_DEFAULT = 14400.0
SCREEN_TIMEOUT_DEFAULT = 120.0
# Default officer model for the preliminary screen: a different company from
# the DeepSeek worker line, on a free quota large enough for one call per
# completed job. (GLM-5.3 was the first choice, but its RunCrate free tier
# closed in Dec 2026 — "Free requests are off. Add credit" — and this project
# never pays. gemini-3.5-flash-lite verified on the box 2026-12-09: a real
# officer-shaped call answered in ~2 s with a SCREEN-VERDICT line.)
OFFICER_MODEL_DEFAULT = "gemini-3.5-flash-lite"
DEAD_GRACE_DEFAULT = 3.0
PROGRESS_TIMEOUT_DEFAULT = 900.0
TAIL_CHARS = 3000

# Exit codes, part of the contract with the manager.
EXIT_DONE = 0
EXIT_CAP = 2
EXIT_TIMEOUT = 3
EXIT_NO_PROGRESS = 4


def utc_now():
    return datetime.now(timezone.utc)


def iso(ts=None):
    return (ts or utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def kill_group(pid, sig=signal.SIGTERM):
    """Signal the whole process group led by `pid`."""
    if not pid:
        return False
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return False
    # Never take down our own process group: if run-job.sh did not detach the
    # worker, fall back to signalling the worker pid alone.
    if pgid == os.getpgid(0):
        try:
            os.kill(pid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


class Officer:
    def __init__(self, state_path, work_dir=None, repo_dir=None, poll_s=None,
                 fake_runner=None, screen_runner=None, clock=None, sleep=None,
                 grace_s=None):
        self.state_path = Path(state_path)
        self.work_dir = Path(work_dir) if work_dir else WORK_DIR_DEFAULT
        self.repo_dir = Path(repo_dir) if repo_dir else REPO_DEFAULT
        self.duty_dir = self.work_dir / "duty"
        self.inbox_dir = self.duty_dir / "inbox"
        self.log_path = self.duty_dir / "handover.log"
        self.poll_s = POLL_DEFAULT if poll_s is None else float(poll_s)
        self.grace_s = DEAD_GRACE_DEFAULT if grace_s is None else float(grace_s)
        self.fake_runner = Path(fake_runner) if fake_runner else None
        self.screen_runner = screen_runner  # callable(evidence) -> str | None
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self.state = {}

    # ---- state / log ---------------------------------------------------
    def load_state(self):
        with open(self.state_path, encoding="utf-8") as fh:
            self.state = json.load(fh)
        return self.state

    def save_state(self):
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, indent=2)
        os.replace(tmp, self.state_path)

    def log(self, event, details="", job=None):
        job = job or self.state.get("active_job") or "-"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        line = f"[{iso()}] {event} job={job} {details}".rstrip() + "\n"
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(line)
        return line

    # ---- job artefacts -------------------------------------------------
    def artefact(self, job, suffix):
        return self.work_dir / f"{job}.{suffix}"

    def read_pid(self, job):
        try:
            return int(self.artefact(job, "pid").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    @staticmethod
    def alive(pid):
        if not pid:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        # A zombie still answers signal 0; treat it as dead.
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as fh:
                fields = fh.read().split()
            if len(fields) > 2 and fields[2] == "Z":
                return False
        except OSError:
            pass
        return True

    def job_done(self, job):
        return self.artefact(job, "done").exists()

    def job_log_size(self, job):
        try:
            return self.artefact(job, "log").stat().st_size
        except OSError:
            return 0

    def repo_activity_marker(self):
        """Latest mtime under the repo, excluding .git. 0.0 when absent."""
        newest = 0.0
        try:
            for root, dirs, files in os.walk(self.repo_dir):
                dirs[:] = [d for d in dirs if d != ".git"]
                for name in files:
                    try:
                        m = os.stat(os.path.join(root, name)).st_mtime
                    except OSError:
                        continue
                    if m > newest:
                        newest = m
        except OSError:
            return 0.0
        return newest

    # ---- launches ------------------------------------------------------
    def launch(self, job, brief):
        brief = Path(brief)
        log_path = self.artefact(job, "log")
        if self.fake_runner:
            argv = [str(self.fake_runner), job, str(brief)]
        else:
            argv = [str(self.work_dir / "run-job.sh"), job, str(brief)]
        env = dict(os.environ)
        env["DUTY_WORK_DIR"] = str(self.work_dir)
        with open(log_path, "ab") as out:
            proc = subprocess.Popen(
                argv, cwd=str(self.repo_dir), stdout=out, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True,
                env=env,
            )
        self.artefact(job, "pid").write_text(f"{proc.pid}\n", encoding="utf-8")
        return proc.pid

    # ---- inbox ---------------------------------------------------------
    def drain_inbox(self):
        if not self.inbox_dir.is_dir():
            return
        for path in sorted(self.inbox_dir.iterdir()):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rtype, req = "", None
            try:
                req = json.loads(text)
                if isinstance(req, dict):
                    rtype = str(req.get("type", "")).strip().lower()
            except ValueError:
                req = None
            if rtype == "status":
                self.log("STATUS", self.state_summary())
            else:
                summary = rtype or (text.strip().splitlines() or ["unreadable request"])[0][:120]
                detail = ""
                if isinstance(req, dict) and req.get("detail"):
                    detail = f" ({' '.join(str(req['detail']).split())[:160]})"
                self.log("REFUSED", f"request={summary}{detail}")
            try:
                path.unlink()
            except OSError:
                pass

    def state_summary(self):
        st = self.state
        return (f"active={st.get('active_job')} "
                f"restarts={st.get('restarts_used')}/{st.get('max_restarts')} "
                f"queue={len(st.get('queue') or [])}")

    # ---- screening -----------------------------------------------------
    @staticmethod
    def read_tail(path):
        try:
            return path.read_text(encoding="utf-8", errors="replace")[-TAIL_CHARS:]
        except OSError:
            return ""

    def screen(self, job):
        """Optional preliminary screen. Any failure logs `SCREEN unavailable`
        and returns None; a missing screen never blocks and never passes."""
        if self.screen_runner is None:
            self.log("SCREEN", "unavailable — preliminary screen skipped")
            return None
        try:
            verdict = self.screen_runner({
                "job": job,
                "log_tail": self.read_tail(self.artefact(job, "log")),
                "test_tail": self.read_tail(self.artefact(job, "test-evidence")),
            })
        except Exception as exc:  # noqa: BLE001 - screening must never block
            self.log("SCREEN", f"unavailable — preliminary screen skipped ({type(exc).__name__})")
            return None
        if not verdict:
            self.log("SCREEN", "unavailable — preliminary screen skipped")
            return None
        self.log("SCREEN", " ".join(str(verdict).split())[:600])
        return verdict

    # ---- tests ---------------------------------------------------------
    def run_tests(self, job):
        cmd = self.state.get("test_cmd")
        if not cmd:
            return "no test_cmd"
        out_path = self.artefact(job, "test-evidence")
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=str(self.repo_dir), capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=3600,
            )
            code, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as exc:
            code = "timeout"
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
        body = (f"$ {cmd}\nexit={code}\n--- stdout ---\n{stdout}\n"
                f"--- stderr ---\n{stderr}\n")
        out_path.write_text(body, encoding="utf-8")
        if code == 0:
            return f"tests ok (exit=0; evidence: {out_path.name})"
        first = ""
        for line in body.splitlines():
            if re.search(r"FAILED|Error|error:|assert", line):
                first = " - " + line.strip()[:120]
                break
        return f"tests FAILED (exit={code}; evidence: {out_path.name}){first}"

    # ---- core loop -----------------------------------------------------
    def run(self):
        self.load_state()
        st = self.state
        start = self._clock()
        max_runtime = float(st.get("max_runtime_s", MAX_RUNTIME_DEFAULT))
        job = st.get("active_job")
        self.log("START", f"brief={Path(st['brief']).name} "
                          f"max_restarts={st.get('max_restarts')} "
                          f"queue={len(st.get('queue') or [])}")
        # If the manager has not launched the active job yet, launch it once.
        # (When run-job.sh already started it, the pid/done artefacts exist.)
        if not self.job_done(job) and not self.artefact(job, "pid").exists():
            pid = self.launch(job, st["brief"])
            self.log("START", f"launched brief={Path(st['brief']).name} pid={pid}")
        self.save_state()

        last_log = self.job_log_size(job)
        last_mark = self.repo_activity_marker()
        last_progress = start
        dead_since = None

        while True:
            now = self._clock()
            if now - start > max_runtime:
                self.log("TIMEOUT", f"max_runtime_s={max_runtime:g} elapsed; standing down")
                self.save_state()
                return EXIT_TIMEOUT

            self.drain_inbox()

            if self.job_done(job):
                self.log("COMPLETE", self.run_tests(job))
                self.screen(job)
                if self._feed_next():
                    job = st["active_job"]
                    last_log = self.job_log_size(job)
                    last_mark = self.repo_activity_marker()
                    last_progress = self._clock()
                    dead_since = None
                    self.save_state()
                    continue
                self.log("DONE", "queue empty; standing down")
                self.save_state()
                return EXIT_DONE

            pid = self.read_pid(job)
            if not self.alive(pid):
                if dead_since is None:
                    dead_since = now
                if now - dead_since < self.grace_s:
                    self._sleep(min(self.poll_s, max(0.02, self.grace_s)))
                    continue
                if self.job_done(job):  # wrote .done during the grace window
                    dead_since = None
                    continue
                used = int(st.get("restarts_used", 0))
                cap = int(st.get("max_restarts", 0))
                if used < cap:
                    new_pid = self.launch(job, st["brief"])
                    st["restarts_used"] = used + 1
                    self.save_state()
                    self.log("RESTART", f"count={used + 1}/{cap} "
                                        f"brief={Path(st['brief']).name} pid={new_pid}")
                    last_log = self.job_log_size(job)
                    last_mark = self.repo_activity_marker()
                    last_progress = self._clock()
                    dead_since = None
                    self._sleep(self.poll_s)
                    continue
                self.log("CAP-REACHED", f"restarts_used={used} max_restarts={cap}; "
                                        f"cap reached, standing down")
                self.save_state()
                return EXIT_CAP
            dead_since = None

            size = self.job_log_size(job)
            mark = self.repo_activity_marker()
            if size > last_log or mark > last_mark:
                last_log, last_mark = size, mark
                last_progress = now
            elif now - last_progress >= float(
                    st.get("progress_timeout_s", PROGRESS_TIMEOUT_DEFAULT)):
                kill_group(pid, signal.SIGTERM)
                self._sleep(1.0)
                if self.alive(pid):
                    kill_group(pid, signal.SIGKILL)
                note = self.duty_dir / f"note-{job}.txt"
                note.parent.mkdir(parents=True, exist_ok=True)
                note.write_text(
                    f"stopped {job} at {iso()}: no progress for "
                    f"{st.get('progress_timeout_s')}s\n", encoding="utf-8")
                self.log("STOPPED-NO-PROGRESS",
                         f"no log growth or repo change for "
                         f"{st.get('progress_timeout_s')}s; killed pid={pid}; "
                         f"not relaunched (note: {note.name})")
                self.save_state()
                return EXIT_NO_PROGRESS

            self.save_state()
            self._sleep(self.poll_s)

    def _feed_next(self):
        st = self.state
        queue = list(st.get("queue") or [])
        while queue:
            brief = queue.pop(0)
            if not Path(brief).exists():
                self.log("REFUSED", f"queued brief missing: {Path(brief).name}")
                continue
            next_job = Path(brief).stem
            st["active_job"] = next_job
            st["brief"] = brief
            st["restarts_used"] = 0
            st["queue"] = queue
            self.save_state()
            pid = self.launch(next_job, brief)
            self.log("FED-NEXT", f"brief={Path(brief).name} pid={pid}", job=next_job)
            return True
        return False


# ---- screening via the box gateway ------------------------------------

def make_screen_runner(officer_model, worker_model="DeepSeek-V4.1-Flash-TR",
                       brief_path=None, timeout_s=SCREEN_TIMEOUT_DEFAULT):
    """Build the one-shot claude-gw screen call, or None when the officer model
    is not a different company from the worker (the rule is enforced here)."""
    if not officer_model:
        return None
    a, b = officer_model.lower(), worker_model.lower()
    if a == b:
        return None
    # DeepSeek is the worker vendor; a DeepSeek officer breaks reviewer != worker.
    if "deepseek" in a and "deepseek" in b:
        return None
    brief = Path(brief_path or BRIEF_DEFAULT)

    def runner(evidence):
        prompt = (brief.read_text(encoding="utf-8") if brief.exists() else
                  "You are a duty officer. Preliminary screen only.\n")
        prompt += ("\n\n--- worker log tail ---\n" + evidence["log_tail"] +
                   "\n--- test output tail ---\n" + evidence["test_tail"] +
                   "\n\nReply with one line: SCREEN-VERDICT: plausible|doubtful"
                   " followed by up to 3 short reasons.\n")
        env = dict(os.environ)
        env["CLAUDE_GW_MODEL"] = officer_model
        gw = Path.home() / "new-api-local" / "claude-gw"
        if not gw.exists():
            return None
        try:
            proc = subprocess.run(
                [str(gw), "-p", prompt], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout_s, env=env,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        out = (proc.stdout or "").strip()
        return out if proc.returncode == 0 and "SCREEN-VERDICT" in out else None

    return runner


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(
        description="Duty officer: bounded watch over box worker jobs.")
    ap.add_argument("--state", default=str(WORK_DIR_DEFAULT / "duty" / "state.json"))
    ap.add_argument("--work-dir", default=str(WORK_DIR_DEFAULT))
    ap.add_argument("--repo", default=str(REPO_DEFAULT))
    ap.add_argument("--poll", type=float, default=POLL_DEFAULT)
    ap.add_argument("--fake-runner", default=None, help="drills only: replace run-job.sh")
    ap.add_argument("--no-screen", action="store_true",
                    help="skip model screening (logs it as unavailable)")
    args = ap.parse_args(argv)
    officer = Officer(args.state, work_dir=args.work_dir, repo_dir=args.repo,
                      poll_s=args.poll, fake_runner=args.fake_runner)
    if not args.no_screen:
        st = officer.load_state()
        officer.screen_runner = make_screen_runner(
            st.get("officer_model") or OFFICER_MODEL_DEFAULT,
            st.get("worker_model", "DeepSeek-V4.1-Flash-TR"))
    return officer.run()


if __name__ == "__main__":
    sys.exit(main())
