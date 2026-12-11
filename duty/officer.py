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

C-26 WP6 slice 5 added two bounded powers, both deterministic:

  * a group watch (``state["group"]``) that reports terminal/partial and
    per-subtask deaths read-only -- an unreachable box or SSH is never a death;
  * restarts of a group job go through ``groups.request_restart``
    (RESTART_REQUESTED), never a raw relaunch: the scheduler re-prepares the
    subtask through the dispatch seam with attempt+1 and a cap from reserve.

Progress is token consumption OR log growth OR repo activity; the clock excludes
box paused/cooldown spans; an unmeasured ledger is never treated as zero.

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
# C-26 WP6 slice 5: a group-managed job is never relaunched raw. The officer writes a
# RESTART_REQUESTED entry and stands down; the group scheduler consumes it through the seam.
EXIT_RESTART_REQUESTED = 5

# Owner rules (2026-12-11) that are not configurable per job:
#   * progress = token consumption OR log growth OR repo activity; consumption alone keeps a
#     worker alive regardless of edits (a worker burning tokens slowly is alive);
#   * the progress clock excludes box paused/cooldown spans (a gap in this officer's own poll
#     cadence), for both no-progress and max_runtime;
#   * zero measured consumption AND zero log/repo activity for the hard-stop window is dead --
#     but an unmeasured ledger is never treated as zero;
#   * after a hard stop, redispatch only with a manager PRE-QUEUED steer brief.
GAP_DEFAULT = 300.0        # a pause/cooldown longer than this is excluded from every clock
CONSUMPTION_TOKEN_DEFAULT = "all"  # the gateway token name every worker line shares by default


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
                 grace_s=None, decision=None, decision_transport=None):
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
        # C-26 WP6 decision seat: a cfg dict (its [decision] table is read at completion time; a
        # bare [decision] table is accepted too), an optional injected transport (tests only) and
        # the clock used to measure latency.
        self.decision = self._decision_cfg(decision)
        self.decision_transport = decision_transport
        self.decision_clock = None
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self.state = {}

    @staticmethod
    def _decision_cfg(decision):
        """Normalise the seat config: a full config dict, a bare [decision] table, or None."""
        if not isinstance(decision, dict) or not decision:
            return None
        if isinstance(decision.get("decision"), dict):
            return decision
        if any(k in decision for k in ("enabled", "endpoint", "model", "key_env")):
            return {"decision": decision}
        return decision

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
    def launch(self, job, brief, suffix=""):
        brief = Path(brief)
        log_path = self.artefact(job, f"{suffix}.log" if suffix else "log")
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

    def report_path(self, job):
        """Where this job's seven-field completion report lives, or None.

        Checked in order (all disk reads): an explicit ``state["report"]`` path, the task id
        recorded as ``state["task_id"]``, a job name that is itself a task id, and -- for a group
        job -- the group state's subtask that names this job. Nothing is guessed beyond those
        recorded links: no report means the seat records ``unavailable`` and today's behaviour
        (the generative screen) runs unchanged."""
        explicit = self.state.get("report")
        if explicit and Path(explicit).is_file():
            return Path(explicit)
        repo = self.repo_dir
        tid = self.state.get("task_id") or (job if re.match(r"^t[0-9a-f]{6,12}$", str(job or "")) else None)
        if not tid and self.state.get("group"):
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
                from agentkit import groups as G

                gstate = G.load_state(self.state["group"])
                for sid, sub in (gstate.get("subtasks") or {}).items():
                    if sub.get("task_id") == job or sid == job or str(job).endswith(sid):
                        tid = sub.get("task_id")
                        break
            except Exception:  # noqa: BLE001 - a missing group is not a decision failure
                tid = None
            finally:
                try:
                    sys.path.pop(0)
                except (IndexError, ValueError):
                    pass
        if not tid:
            return None
        p = repo / ".agentkit" / "tasks" / str(tid) / "report.json"
        return p if p.is_file() else None

    def read_report(self, job):
        """The worker's seven-field report (``report.json["handover"]``), or None."""
        path = self.report_path(job)
        if path is None:
            return None, None
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, None
        hand = rep.get("handover") if isinstance(rep, dict) else None
        return (hand if isinstance(hand, dict) else None), rep

    @staticmethod
    def _report_text(job, hand):
        """One compact text block for the decision question: the seven fields, nothing invented."""
        if not isinstance(hand, dict):
            return ""
        lines = [f"job: {job}"]
        for key in ("status", "next_step"):
            value = hand.get(key)
            if value:
                lines.append(f"{key}: {' '.join(str(value).split())[:600]}")
        for key in ("changed_files", "dead_ends", "open_questions"):
            values = hand.get(key)
            if isinstance(values, list) and values:
                lines.append(f"{key}: " + "; ".join(" ".join(str(x).split())[:200] for x in values[:12]))
        cmds = hand.get("commands_run")
        if isinstance(cmds, list) and cmds:
            lines.append("commands_run: " + "; ".join(
                f"{' '.join(str(c.get('cmd') or '').split())[:80]} -> exit {c.get('exit')}"
                for c in cmds[:12] if isinstance(c, dict)))
        checks = hand.get("checks")
        if isinstance(checks, list) and checks:
            lines.append("checks: " + "; ".join(
                f"{c.get('name') or c.get('cmd') or '?'} {c.get('verdict') or c.get('status') or ''}".strip()
                for c in checks[:12] if isinstance(c, dict)))
        return "\n".join(lines)

    def decision_seat(self, job):
        """The officer's decision pre-screen (C-26 WP6): ADVISORY, preliminary, never acceptance.

        Reads the worker's seven-field report and asks one structured question with two noul
        sub-questions -- is it complete, and what should the next step be. The verdict is
        recorded in the handover log and (when a state file is present) on the state as
        ``decision``, labelled preliminary. It never replaces the generative screen and never
        declares acceptance: a high-confidence "complete" still gets the screen, and a
        low-confidence answer or a ``send_back`` is recorded as an ESCALATION for the manager.

        Disabled, unconfigured, no key, transport error or malformed answer -> one
        ``DECISION unavailable`` line with the reason and unchanged behaviour. Never raises.
        """
        from agentkit import decision as D

        cfg = self.decision
        s = D.decision_settings(cfg or {})
        if not s.get("enabled"):
            # Byte-identical rule: a disabled seat does not even read the report or log a line.
            return None
        hand, _rep = self.read_report(job)
        if not isinstance(hand, dict):
            result = D.unavailable("no seven-field report found for this job", s)
            self.log("DECISION", f"unavailable — {result['reason']}")
            return result
        text = ("Duty-officer preliminary screen. The manager, not you, decides acceptance.\n\n"
                + self._report_text(job, hand))
        questions = {
            # A `noul` question may answer with free text or a probability; the officer reads a
            # probability when one is present and records the text otherwise.
            "complete": {"type": "noul", "instructions":
                         "Is this worker's report evidence that the stated work is complete, with "
                         "its checks run and no unresolved blocker? Answer with a calibrated "
                         "probability that it is complete."},
            "next_step": {"type": "noul", "instructions":
                          "Should the next step be to ACCEPT for manager review, continue, or SEND "
                          "BACK to the worker? If answering with probabilities, use the labels "
                          "accept, continue, send_back."},
        }
        result = D.decide(text, questions, cfg=cfg, settings=s, transport=self.decision_transport,
                          clock=self.decision_clock)
        record = D.labelled(result)
        record["job"] = job
        nexts = (result.get("answers") or {}).get("next_step") or {}
        # A "send_back" top choice and a below-threshold answer are both escalations: the manager
        # must look. A confidence at/above the threshold is recorded (never acted on by this seat).
        escalate = False
        if result.get("status") == "answered":
            if record.get("action") == "escalated":
                escalate = True
            if str(nexts.get("top") or "").strip().lower() in ("send_back", "send back", "sendback"):
                escalate = True
        record["action"] = "escalated" if escalate else record.get("action")
        record["escalated"] = escalate
        if escalate:
            record["why_escalated"] = {
                "send_back": bool(str(nexts.get("top") or "").strip().lower()
                                  in ("send_back", "send back", "sendback")),
                "probability": nexts.get("confidence"),
                "threshold": result.get("threshold"),
            }
        st = self.state
        st["decision"] = record
        try:
            self.save_state()
        except (OSError, ValueError):
            pass  # a read-only drill state must not break the watch
        if result.get("status") != "answered":
            self.log("DECISION", f"unavailable — {record.get('reason')}")
            return result
        summary = (f"preliminary top={nexts.get('top')} p={nexts.get('confidence')} "
                   f"threshold={result.get('threshold')} model={result.get('model')} "
                   f"latency_ms={result.get('latency_ms')}")
        if escalate:
            # One line the manager greps for: the probability that triggered the escalation.
            self.log("DECISION-ESCALATE", f"{summary} — escalated to the existing path "
                                          f"(manager review; the generative screen still runs)")
        else:
            self.log("DECISION", f"{summary} — recorded only; the generative screen still runs")
        return result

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
        gap_s = float(st.get("gap_s", GAP_DEFAULT))
        job = st.get("active_job")
        # C-26 WP6 slice 5: clock state. ``elapsed`` is WALL time minus every excluded pause span;
        # ``last_beat`` is the last progress beat (log growth, repo change or MEASURED token
        # consumption). ``dead_since`` only starts once the worker is seen dead, unchanged.
        clock = {"last_tick": start, "elapsed": 0.0}
        last_log, last_mark = self.job_log_size(job), self.repo_activity_marker()
        beat = {"at": start, "tokens": self.consumption(job)}
        dead_since = None
        self.log("START", f"brief={Path(st['brief']).name} "
                          f"max_restarts={st.get('max_restarts')} "
                          f"queue={len(st.get('queue') or [])}"
                          + (f" group={st['group']}" if st.get("group") else ""))
        # If the manager has not launched the active job yet, launch it once.
        # (When run-job.sh already started it, the pid/done artefacts exist.)
        if not self.job_done(job) and not self.artefact(job, "pid").exists():
            pid = self.launch(job, st["brief"])
            self.log("START", f"launched brief={Path(st['brief']).name} pid={pid}")
        self.save_state()

        while True:
            now = self._clock()
            # Advance the pause-aware clock first: a clock jump means the box was suspended or
            # unreachable while we were not polling, and that span never counts against the job.
            tick = self.tick(clock, now, gap_s)
            if tick is not None:
                self.log("PAUSE", f"excluded {tick:.0f}s (box was not reachable; "
                                  "clock paused, no-progress untouched)")
            if clock["elapsed"] > max_runtime:
                self.log("TIMEOUT", f"max_runtime_s={max_runtime:g} elapsed; standing down")
                self.save_state()
                return EXIT_TIMEOUT

            self.drain_inbox()
            self.watch_group()

            if self.job_done(job):
                self.log("COMPLETE", self.run_tests(job))
                self.decision_seat(job)   # C-26 WP6: advisory pre-screen first; never blocks
                self.screen(job)
                if self._feed_next():
                    job, clock = st["active_job"], {"last_tick": now, "elapsed": clock["elapsed"]}
                    last_log, last_mark = self.job_log_size(job), self.repo_activity_marker()
                    beat = {"at": now, "tokens": self.consumption(job)}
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
                used, cap = int(st.get("restarts_used", 0)), int(st.get("max_restarts", 0))
                if used < cap:
                    if st.get("group"):
                        # Owner rule: never relaunch a group job raw -- the scheduler re-prepares
                        # it through the seam on RESTART_REQUESTED (attempt+1, cap from reserve).
                        self.request_group_restart(st["group"], job, "process died")
                        self.log("RESTART-REQUESTED", f"count={used + 1}/{cap} "
                                                      f"group={st['group']} job={job}; "
                                                      "scheduler re-prepares through the seam")
                        st["restarts_used"] = used + 1
                        self.save_state()
                        return EXIT_RESTART_REQUESTED
                    new_pid = self.launch(job, st["brief"])
                    st["restarts_used"] = used + 1
                    self.save_state()
                    self.log("RESTART", f"count={used + 1}/{cap} "
                                        f"brief={Path(st['brief']).name} pid={new_pid}")
                    last_log, last_mark = self.job_log_size(job), self.repo_activity_marker()
                    beat = {"at": self._clock(), "tokens": self.consumption(job)}
                    dead_since = None
                    self._sleep(self.poll_s)
                    continue
                self.log("CAP-REACHED", f"restarts_used={used} max_restarts={cap}; "
                                        f"cap reached, standing down")
                self.save_state()
                return EXIT_CAP
            dead_since = None

            size, mark = self.job_log_size(job), self.repo_activity_marker()
            if size > last_log or mark > last_mark:
                last_log, last_mark = size, mark
                beat = {"at": now, "tokens": beat.get("tokens")}
            tokens = self.consumption(job)
            if self.consumption_grew(tokens, beat.get("tokens")):
                # A worker that spends tokens is ALIVE even with zero edits (WP4 lesson: ~2 h
                # with no file output then a complete delivery). Only MEASURED growth counts.
                beat = {"at": now, "tokens": tokens}
            window = float(st.get("progress_timeout_s", PROGRESS_TIMEOUT_DEFAULT))
            # The hard stop needs BOTH signals quiet for the window: zero MEASURED consumption
            # and no log/repo beat. With no readable ledger nothing here is "zero", so a worker
            # that writes no log cannot be judged by consumption -- the pre-slice-5 no-log rule
            # (a log/repo stale for the window) still applies, never the other way round.
            if tokens.get("source") == "gateway":
                idle = self.measured_zero(tokens) and now - beat["at"] >= window
            else:
                # No ledger: the pre-slice-5 rule (no log/repo beat for the window). It can only
                # ever stop a worker that is silent in both observables the officer can read --
                # an unmeasured ledger is never itself evidence of death.
                idle = now - max(beat["at"], 0) >= window
            hard_stop = idle and clock["elapsed"] >= window
            if hard_stop:
                kill_group(pid, signal.SIGTERM)
                self._sleep(1.0)
                if self.alive(pid):
                    kill_group(pid, signal.SIGKILL)
                note = self.duty_dir / f"note-{job}.txt"
                note.parent.mkdir(parents=True, exist_ok=True)
                note.write_text(
                    f"stopped {job} at {iso()}: zero consumption and no log/repo activity for "
                    f"{window:g}s\n", encoding="utf-8")
                steer = self.take_steer(job)
                measured = tokens.get("source") == "gateway"
                why = ("zero token consumption and no log/repo change" if measured
                       else "no log growth or repo activity (ledger unmeasured)")
                detail = f"{why} for {window:g}s; killed pid={pid}; "
                if st.get("group"):
                    # A group job's relaunch ALWAYS goes through the scheduler (never raw), even
                    # when a steer brief is queued: the request carries the steer brief forward.
                    self.request_group_restart(st["group"], job, f"hard stop: {why}"
                                               + (f"; steer brief {Path(steer).name}" if steer else ""))
                    detail += f"RESTART-REQUESTED group={st['group']} (scheduler re-prepares"
                    detail += f" with steer brief {Path(steer).name})" if steer else ")"
                elif steer:
                    # Queue semantics: a steer-on-stall entry is distinct from a
                    # feed-next-after-completion entry, and it is only used here.
                    next_pid = self.launch(job, steer, suffix="steer")
                    detail += f"redispatched with pre-queued steer brief={Path(steer).name} pid={next_pid}"
                else:
                    detail += "not relaunched (no pre-queued steer brief)"
                detail += f" (note: {note.name})"
                self.log("STOPPED-NO-PROGRESS", detail)
                self.save_state()
                return EXIT_NO_PROGRESS
            if (tokens or {}).get("source") != "gateway":
                # Unmeasured is never zero: say the ledger could not speak, once per job, so the
                # log never claims a consumption check that did not happen.
                self._note_unmeasured(job, tokens)

            self.save_state()
            self._sleep(self.poll_s)

    # ---- clocks and signals --------------------------------------------
    def tick(self, clock, now, gap_s):
        """Advance the pause-aware clock. Returns the excluded span in seconds, or None.

        A gap longer than ``gap_s`` between two polls means this officer was not running (the box
        was suspended, frozen or unreachable). That span is EXCLUDED from both the no-progress
        clock and ``max_runtime`` -- never counted as the worker idling. A short poll is normal
        and adds its delta. Pure arithmetic on ``clock``; the caller logs the exclusion."""
        delta = max(0.0, float(now) - float(clock["last_tick"]))
        clock["last_tick"] = now
        if delta > float(gap_s):
            return delta
        clock["elapsed"] += delta
        return None

    def consumption(self, job):
        """Measured token consumption for one job window, or ``{"source": "unmeasured"}``.

        Read from the WP0 gateway ledger (read-only): ``usage.consumption`` over the job's own
        token name (``state["usage_token"]``, default ``all``) and window (its log/start time to
        now). Never inferred from the log; an unreadable ledger says so and is never zero."""
        cfg = self.state.get("usage") if isinstance(self.state.get("usage"), dict) else {}
        if not cfg.get("gateway_db"):
            return {"source": "unmeasured", "reason": "no gateway ledger configured ([usage] gateway_db)"}
        token = str(self.state.get("usage_token") or CONSUMPTION_TOKEN_DEFAULT)
        start = self.job_window(job)
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            from agentkit import usage as U  # the WP0 reader; read-only by construction

            return U.consumption(cfg["gateway_db"], token_name=token,
                                 start_epoch=int(start), end_epoch=int(self._clock()))
        except Exception as exc:  # noqa: BLE001 - accounting must never stop the watch
            return {"source": "unmeasured", "reason": f"ledger read failed ({type(exc).__name__})"}
        finally:
            try:
                sys.path.pop(0)
            except (IndexError, ValueError):
                pass

    def job_window(self, job):
        """Start epoch of this job's window: its log's mtime, else now (never invented).

        The steer redispatch appends to a separate ``<job>.steer.log``; the original ``<job>.log``
        keeps its creation time, so the window of every run (initial + steer) stays covered."""
        for name in ("log", "steer.log"):
            p = self.work_dir / f"{job}.{name}"
            try:
                return os.stat(p).st_mtime
            except OSError:
                continue
        return self._clock()

    @staticmethod
    def consumption_grew(now_tokens, before):
        """Did MEASURED consumption grow? Two unmeasured readings never count as growth."""
        if not isinstance(now_tokens, dict) or now_tokens.get("source") != "gateway":
            return False
        if not isinstance(before, dict) or before.get("source") != "gateway":
            return True  # first measured reading after an unmeasured one is progress
        return int(now_tokens.get("tokens") or 0) > int(before.get("tokens") or 0)

    @staticmethod
    def measured_zero(tokens):
        """True only when the ledger says this job consumed nothing. Unmeasured is NOT zero."""
        return (isinstance(tokens, dict) and tokens.get("source") == "gateway"
                and int(tokens.get("tokens") or 0) == 0)

    def _note_unmeasured(self, job, tokens):
        seen = self.state.setdefault("_unmeasured_noted", {})
        if seen.get(job):
            return
        seen[job] = True
        self.log("CONSUMPTION", f"unmeasured: {tokens.get('reason')}; progress falls back to "
                                "log growth and repo activity")

    # ---- steer queue + restart requests --------------------------------
    def take_steer(self, job):
        """Pop the manager's PRE-QUEUED steer brief for this job, or None.

        Distinct from ``queue``: ``queue`` is feed-next-after-completion (started only when the
        active job finishes); ``steer`` is steer-on-stall (used only after a hard stop). Both
        entries are plain brief paths; this is the documented shape."""
        steer = self.state.get("steer") if isinstance(self.state.get("steer"), dict) else {}
        brief = steer.pop(job, None)
        if brief and Path(brief).exists():
            return brief
        if brief:
            self.log("REFUSED", f"queued steer brief missing: {Path(brief).name}")
        return None

    def request_group_restart(self, gid, job, reason):
        """Write RESTART_REQUESTED into a group's state (the officer's only group restart path).

        Shape and rules live in ``agentkit.groups.request_restart``; the write takes the group's
        own lock so a scheduler round never sees a half-written state."""
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            from agentkit import groups as G

            gdir = G.group_dir(gid)
            with G.locked(gdir):
                state = G.load_state(gid)
                sid = None
                for sub_id, sub in state["subtasks"].items():
                    if sub.get("task_id") == job or sub_id == job or job.endswith(sub_id):
                        sid = sub_id
                        break
                if sid is None:
                    sid = next((s for s, x in state["subtasks"].items()
                                if x.get("status") == "running"), None)
                if sid is None:
                    self.log("RESTART-REQUESTED", f"group={gid}: no running subtask to restart")
                    return None
                entry = G.request_restart(state, sid, reason=reason)
                G.save_state(gdir, state)
                G._event(gdir, "restart_requested", subtask=sid, attempt=entry["attempt"],
                         reason=entry["reason"])
                return entry
        except Exception as exc:  # noqa: BLE001 - a failed request must never crash the watch
            self.log("RESTART-REQUESTED", f"group={gid}: could not write request "
                                          f"({type(exc).__name__})")
            return None
        finally:
            try:
                sys.path.pop(0)
            except (IndexError, ValueError):
                pass

    def watch_group(self):
        """Read-only group watch: report terminal/partial and per-subtask deaths once each.

        SSH/box unreachable is never a death (``tick`` excludes the gap; this method only reads
        disk and never launches). A group whose subtasks are all terminal logs one ``GROUP`` line.
        """
        gid = self.state.get("group")
        if not gid:
            return
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            from agentkit import groups as G

            state = G.load_state(gid)
        except Exception:  # noqa: BLE001 - an unreadable group is reported once, never fatal
            self._note_group(gid, {"status": "unreadable"})
            return
        finally:
            try:
                sys.path.pop(0)
            except (IndexError, ValueError):
                pass
        deaths = {sid: sub.get("reason") for sid, sub in state["subtasks"].items()
                  if sub.get("status") == "failed"}
        seen = self.state.setdefault("_group_deaths", {})
        for sid, why in deaths.items():
            if sid not in seen:
                seen[sid] = True
                self.log("GROUP-DEATH", f"group={gid} subtask={sid} {str(why or '')[:120]}")
        status = state.get("status")
        if status in ("done", "partial", "failed"):
            self._note_group(gid, {"status": status,
                                   "counts": G._counts({s: x.get("status")
                                                        for s, x in state["subtasks"].items()})})

    def _note_group(self, gid, summary):
        seen = self.state.setdefault("_group_seen", {})
        if seen.get(gid) == summary:
            return
        seen[gid] = summary
        self.log("GROUP", f"group={gid} status={summary.get('status')} "
                          f"counts={summary.get('counts') or {}}")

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
    # C-26 WP6 decision seat: configured in the project's .agentkit/config.toml [decision] table.
    # Read here only; the seat stays off unless the table enables it.
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from agentkit.config import load_config

        officer.decision = load_config(Path(args.repo))
    except Exception:  # noqa: BLE001 - an unreadable config means "no seat", never a crash
        officer.decision = None
    finally:
        try:
            sys.path.pop(0)
        except (IndexError, ValueError):
            pass
    if not args.no_screen:
        st = officer.load_state()
        officer.screen_runner = make_screen_runner(
            st.get("officer_model") or OFFICER_MODEL_DEFAULT,
            st.get("worker_model", "DeepSeek-V4.1-Flash-TR"))
    return officer.run()


if __name__ == "__main__":
    sys.exit(main())
