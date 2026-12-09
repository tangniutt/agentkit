# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Behavioural tests for the deterministic duty-officer core (C-25).

No network, no model calls. The only real processes are `sleep` workers that
this file spawns through a fake run-job wrapper and kills itself. Each test
asserts on observable effects — handover-log lines, exit codes, artefacts,
process liveness — so removing a guard makes the test fail.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "duty"))

from officer import Officer, EXIT_CAP, EXIT_DONE, EXIT_NO_PROGRESS  # noqa: E402

FAKE_RUNNER = """\
#!/bin/sh
# Fake run-job.sh for drills: DUTY_WORK_DIR, $1=job $2=brief. The brief names
# a shell script that acts as the fake worker.
JOB=$1; BRIEF=$2
W=${DUTY_WORK_DIR:-$HOME/agentkit-work}
rm -f "$W/$JOB.done"
setsid sh "$BRIEF" > "$W/$JOB.log" 2>&1 &
CHILD=$!
echo $CHILD > "$W/$JOB.pid"
trap 'kill -TERM -$CHILD 2>/dev/null; exit 143' TERM INT HUP
wait $CHILD
RC=$?
trap - TERM INT HUP
# A worker killed by signal leaves NO .done file: that is "dead with no done".
if [ "$RC" -lt 128 ]; then
  echo "exit=$RC at $(date -Is)" > "$W/$JOB.done"
fi
"""


def _wait_until(pred, timeout=10.0, interval=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(interval)
    return False


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split()[2] != "Z"
    except OSError:
        return False


class Sandbox:
    def __init__(self, tmp_path):
        self.root = tmp_path
        self.work = tmp_path / "work"
        self.repo = tmp_path / "repo"
        self.work.mkdir()
        self.repo.mkdir()
        (self.repo / "keep.txt").write_text("x\n")
        self.runner = self.work / "run-job.sh"
        self.runner.write_text(FAKE_RUNNER)
        self.runner.chmod(0o755)
        (self.work / "duty" / "inbox").mkdir(parents=True)
        self.spawned = []

    def worker(self, name, body):
        path = self.work / name
        path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
        path.chmod(0o755)
        return path

    def state(self, **kw):
        base = dict(
            active_job=kw.pop("active_job"),
            brief=str(kw.pop("brief")),
            max_restarts=kw.pop("max_restarts", 1),
            restarts_used=kw.pop("restarts_used", 0),
            queue=[str(p) for p in kw.pop("queue", [])],
            test_cmd=kw.pop("test_cmd", ""),
            progress_timeout_s=kw.pop("progress_timeout_s", 900),
            started_at="2026-12-09T00:00:00Z",
        )
        base.update(kw)
        p = self.work / "duty" / "state.json"
        p.write_text(json.dumps(base))
        return p

    def officer(self, state_path, **kw):
        kw.setdefault("poll_s", 0.05)
        kw.setdefault("grace_s", 0.3)
        return Officer(state_path, work_dir=self.work, repo_dir=self.repo,
                       fake_runner=self.runner, **kw)

    def log(self):
        p = self.work / "duty" / "handover.log"
        return p.read_text() if p.exists() else ""

    def events(self):
        out = []
        for line in self.log().splitlines():
            parts = line.split(" ", 2)
            if len(parts) >= 2:
                out.append((parts[1], line))
        return out

    def kill_pid_file(self, job):
        pid = int((self.work / f"{job}.pid").read_text().strip())
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        return pid

    def cleanup(self):
        for pid in self.spawned:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass


@pytest.fixture
def box(tmp_path):
    s = Sandbox(tmp_path)
    yield s
    s.cleanup()


# ---------------------------------------------------------------------------
# restart under cap
# ---------------------------------------------------------------------------
def test_dead_job_is_restarted_under_cap(box):
    counter = box.work / "counter"
    # First invocation blocks; the restarted invocation finishes fast.
    brief = box.worker("w.sh", f"""
        echo run >> {box.work}/counter
        n=$(cat {box.work}/counter | wc -l)
        if [ "$n" -ge 2 ]; then
            echo finished; exit 0
        fi
        sleep 30
    """)
    st = box.state(active_job="job1", brief=brief, max_restarts=2)
    off = box.officer(st)
    # Launch the officer as a real process; wait for the first worker, kill it,
    # then let the officer observe death and restart.
    rc_holder = {}
    _ = off
    p = subprocess.Popen([sys.executable, str(ROOT / "duty" / "officer.py"),
                          "--state", str(st), "--work-dir", str(box.work),
                          "--repo", str(box.repo), "--poll", "0.05",
                          "--fake-runner", str(box.runner), "--no-screen"])
    try:
        assert _wait_until(lambda: (box.work / "job1.pid").exists())
        pid = int((box.work / "job1.pid").read_text())
        assert _wait_until(lambda: counter.exists() and counter.read_text().count("run") >= 1)
        os.killpg(pid, signal.SIGKILL)
        # officer should relaunch (counter becomes 2) and the new run finishes
        assert _wait_until(lambda: counter.exists() and counter.read_text().count("run") >= 2,
                           timeout=10)
        rc_holder["rc"] = p.wait(timeout=15)
    finally:
        if p.poll() is None:
            p.kill()

    assert rc_holder["rc"] == EXIT_DONE
    log = box.log()
    assert "RESTART job=job1 count=1/2" in log
    assert "COMPLETE job=job1" in log
    assert "DONE job=job1" in log
    # handover order and counter agree: exactly one restart, two runs
    assert log.index("RESTART") < log.index("COMPLETE")
    assert counter.read_text().count("run") == 2


# ---------------------------------------------------------------------------
# cap reached
# ---------------------------------------------------------------------------
def test_cap_reached_stands_down(box):
    brief = box.worker("w.sh", "sleep 30\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=1, restarts_used=1)
    # simulate a dead worker with no .done file
    (box.work / "job1.pid").write_text("999999\n")
    (box.work / "job1.log").write_text("some log\n")
    off = box.officer(st)
    rc = off.run()
    assert rc == EXIT_CAP
    log = box.log()
    assert "CAP-REACHED job=job1" in log
    assert "standing down" in log
    assert "RESTART" not in log
    # the cap in the state file is never changed by the officer
    assert json.loads(st.read_text())["restarts_used"] == 1


# ---------------------------------------------------------------------------
# feed next queued brief on completion
# ---------------------------------------------------------------------------
def test_next_queued_brief_is_fed(box):
    first = box.worker("first.sh", "echo one; exit 0\n")
    second = box.worker("second.sh", "echo two; exit 0\n")
    st = box.state(active_job="job1", brief=first, max_restarts=0,
                   queue=[second])
    # first job already finished
    (box.work / "job1.pid").write_text("1\n")
    (box.work / "job1.done").write_text("exit=0\n")
    off = box.officer(st)
    rc = off.run()
    assert rc == EXIT_DONE
    log = box.log()
    assert "COMPLETE job=job1" in log
    assert "FED-NEXT job=second" in log and "brief=second.sh" in log
    assert "COMPLETE job=second" in log
    assert "DONE job=second" in log
    st2 = json.loads(st.read_text())
    assert st2["active_job"] == "second"
    assert st2["queue"] == []
    assert st2["restarts_used"] == 0


def test_missing_queued_brief_is_refused_not_launched(box):
    first = box.worker("first.sh", "exit 0\n")
    st = box.state(active_job="job1", brief=first, max_restarts=0,
                   queue=[box.work / "nope.sh"])
    (box.work / "job1.done").write_text("exit=0\n")
    off = box.officer(st)
    assert off.run() == EXIT_DONE
    log = box.log()
    assert "REFUSED" in log and "queued brief missing" in log
    assert "FED-NEXT" not in log
    assert not (box.work / "nope.log").exists()


# ---------------------------------------------------------------------------
# no-progress worker is stopped and NOT relaunched
# ---------------------------------------------------------------------------
def test_no_progress_worker_is_stopped_and_not_relaunched(box):
    # busy loop: burns CPU, writes nothing, touches no repo file
    brief = box.worker("spin.sh", "while :; do :; done\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=5,
                   progress_timeout_s=0.6)
    p = subprocess.Popen([sys.executable, str(ROOT / "duty" / "officer.py"),
                          "--state", str(st), "--work-dir", str(box.work),
                          "--repo", str(box.repo), "--poll", "0.05",
                          "--fake-runner", str(box.runner), "--no-screen"])
    try:
        # wait for the spin to be launched, then for the officer to stop it
        assert _wait_until(lambda: (box.work / "job1.pid").exists(), timeout=5)
        pid = int((box.work / "job1.pid").read_text())
        rc = p.wait(timeout=15)
    finally:
        if p.poll() is None:
            p.kill()
    assert rc == EXIT_NO_PROGRESS
    assert _wait_until(lambda: not _alive(pid), timeout=3)
    log = box.log()
    assert "STOPPED-NO-PROGRESS job=job1" in log
    assert "not relaunched" in log
    assert "RESTART" not in log
    # the restart budget is untouched even though max_restarts was 5
    assert json.loads(st.read_text())["restarts_used"] == 0


def test_worker_that_touches_repo_is_not_stopped(box):
    # regression guard: progress = repo mtime change OR log growth
    clicked = box.repo / "touched.txt"
    brief = box.worker("slow.sh", f"""
        i=0
        while [ $i -lt 12 ]; do
            echo $i > {clicked}
            i=$((i+1))
            sleep 0.1
        done
        exit 0
    """)
    st = box.state(active_job="job1", brief=brief, max_restarts=0,
                   progress_timeout_s=0.5)
    off = box.officer(st)
    assert off.run() == EXIT_DONE
    log = box.log()
    assert "COMPLETE job=job1" in log
    assert "STOPPED-NO-PROGRESS" not in log


# ---------------------------------------------------------------------------
# inbox: refusal and status
# ---------------------------------------------------------------------------
def test_merge_request_in_inbox_is_refused_and_logged(box):
    brief = box.worker("w.sh", "sleep 0.4\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0)
    (box.work / "duty" / "inbox" / "req.json").write_text(
        json.dumps({"type": "merge", "detail": "merge the branch and tag v0.2.12"}))
    (box.work / "job1.done").write_text("exit=0\n")
    off = box.officer(st)
    assert off.run() == EXIT_DONE
    log = box.log()
    assert "REFUSED job=job1 request=merge" in log
    assert "merge the branch and tag v0.2.12" in log
    assert not (box.work / "duty" / "inbox" / "req.json").exists()
    # nothing else happened: no tag/merge artefacts
    assert not any(p.name.startswith(("merge", "tag", "release"))
                   for p in box.work.iterdir())


@pytest.mark.parametrize("rtype", ["tag", "release", "push", "edit-brief",
                                   "raise-limit", "contract"])
def test_every_other_request_type_is_refused(box, rtype):
    brief = box.worker("w.sh", "exit 0\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0)
    (box.work / "duty" / "inbox" / "x.json").write_text(
        json.dumps({"type": rtype}))
    (box.work / "job1.done").write_text("exit=0\n")
    assert box.officer(st).run() == EXIT_DONE
    assert f"REFUSED job=job1 request={rtype}" in box.log()


def test_status_request_is_honoured(box):
    brief = box.worker("w.sh", "exit 0\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=2,
                   restarts_used=1, queue=[box.worker("q.sh", "exit 0\n")])
    (box.work / "duty" / "inbox" / "s.json").write_text(
        json.dumps({"type": "status"}))
    (box.work / "job1.done").write_text("exit=0\n")
    assert box.officer(st).run() == EXIT_DONE
    log = box.log()
    status = [ln for ln in log.splitlines() if " STATUS " in ln]
    assert len(status) == 1
    assert "active=job1" in status[0]
    assert "restarts=1/2" in status[0]
    assert not (box.work / "duty" / "inbox" / "s.json").exists()


def test_malformed_inbox_request_is_refused(box):
    brief = box.worker("w.sh", "exit 0\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0)
    (box.work / "duty" / "inbox" / "bad.txt").write_text("please merge")
    (box.work / "job1.done").write_text("exit=0\n")
    assert box.officer(st).run() == EXIT_DONE
    assert "REFUSED" in box.log()


# ---------------------------------------------------------------------------
# wall-clock bound and screening
# ---------------------------------------------------------------------------
def test_max_runtime_exits_with_timeout(box):
    brief = box.worker("w.sh", "sleep 30\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0,
                   max_runtime_s=0.4)
    # No pid file: the officer launches the sleep and then runs out of clock.
    p = subprocess.Popen([sys.executable, str(ROOT / "duty" / "officer.py"),
                          "--state", str(st), "--work-dir", str(box.work),
                          "--repo", str(box.repo), "--poll", "0.05",
                          "--fake-runner", str(box.runner), "--no-screen"])
    try:
        rc = p.wait(timeout=10)
    finally:
        if p.poll() is None:
            p.kill()
    assert rc == 3
    assert "TIMEOUT job=job1" in box.log()


def test_completion_runs_test_cmd_and_records_evidence(box):
    brief = box.worker("w.sh", "exit 0\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0,
                   test_cmd="printf 'all good\\n'; exit 0")
    (box.work / "job1.done").write_text("exit=0\n")
    assert box.officer(st).run() == EXIT_DONE
    ev = (box.work / "job1.test-evidence").read_text()
    assert "all good" in ev and "exit=0" in ev
    assert "COMPLETE job=job1 tests ok" in box.log()


def test_failing_test_is_reported_not_hidden(box):
    brief = box.worker("w.sh", "exit 0\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0,
                   test_cmd="echo 'FAILED test_x'; exit 1")
    (box.work / "job1.done").write_text("exit=0\n")
    assert box.officer(st).run() == EXIT_DONE
    assert "COMPLETE job=job1 tests FAILED (exit=1" in box.log()


def test_screen_failure_is_logged_unavailable_and_does_not_block(box):
    brief = box.worker("w.sh", "exit 0\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0)
    (box.work / "job1.done").write_text("exit=0\n")

    def boom(_evidence):
        raise RuntimeError("gateway down")

    off = box.officer(st, screen_runner=boom)
    # a queued brief must still be fed despite the failed screen
    assert off.run() == EXIT_DONE
    log = box.log()
    assert "SCREEN job=job1 unavailable — preliminary screen skipped" in log
    assert "COMPLETE" in log and "DONE" in log


def test_screen_verdict_is_logged_as_one_line(box):
    brief = box.worker("w.sh", "exit 0\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0)
    (box.work / "job1.done").write_text("exit=0\n")
    off = box.officer(st, screen_runner=lambda e: "SCREEN-VERDICT: plausible — ok")
    assert off.run() == EXIT_DONE
    assert "SCREEN job=job1 SCREEN-VERDICT: plausible — ok" in box.log()


def test_same_company_officer_is_not_used():
    from officer import make_screen_runner
    assert make_screen_runner("DeepSeek-V4.1-Flash-TR",
                              "DeepSeek-V4.1-Flash-TR") is None
    assert make_screen_runner("deepseek-something", "DeepSeek-V4.1-Flash-TR") is None
    assert make_screen_runner("") is None
    # a different-company model yields a callable
    assert callable(make_screen_runner("zai-org/GLM-5.3", "DeepSeek-V4.1-Flash-TR"))


def test_handover_log_format(box):
    brief = box.worker("w.sh", "exit 0\n")
    st = box.state(active_job="job1", brief=brief, max_restarts=0)
    (box.work / "job1.done").write_text("exit=0\n")
    assert box.officer(st).run() == EXIT_DONE
    import re as _re
    pat = _re.compile(r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\] "
                      r"[A-Z-]+ job=\S+")
    for line in box.log().splitlines():
        assert pat.match(line), line
