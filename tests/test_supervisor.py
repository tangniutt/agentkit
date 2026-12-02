# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Fix C part 2a (issue #34): external stall supervisor core.

Pure module tests: fake transcripts/worktrees under tmp_path, no model, no
processes. A fake fingerprint function stands in for the real git-status
fingerprint, so the supervisor's growth logic is exercised in isolation.
"""
import hashlib
import os

import pytest

from agentkit import supervisor as S


def _fingerprint(*chunks: bytes) -> str:
    h = hashlib.sha256()
    for chunk in chunks:
        h.update(chunk)
    return h.hexdigest()


def _write(path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _fake_fp(state: dict):
    """A worktree fingerprint whose 'git status + file bytes' we control directly."""

    def fp(worktree):
        return _fingerprint(state.get("diff", b""))

    return fp


# ---------------------------------------------------------------- baseline + 2x rule


def test_expected_seconds_scales_with_size_and_round_cap():
    # same per-round cost, different task sizes -> different baselines
    small = S.expected_seconds(5, 40, 12.0)
    large = S.expected_seconds(40, 40, 12.0)
    assert small == pytest.approx(60.0)
    assert large == pytest.approx(480.0)
    assert large > small


def test_expected_seconds_capped_by_segment_max_rounds():
    # a 100-round task on a 10-round segment only gets 10 rounds of time
    assert S.expected_seconds(100, 10, 2.0) == pytest.approx(20.0)
    # a 3-round task on a 40-round segment is not inflated to 40 rounds
    assert S.expected_seconds(3, 40, 2.0) == pytest.approx(6.0)


def test_expected_seconds_uses_measured_per_round_cost_not_a_global_timeout():
    fast = S.expected_seconds(40, 40, 1.0)
    slow = S.expected_seconds(40, 40, 30.0)
    assert fast == pytest.approx(40.0)
    assert slow == pytest.approx(1200.0)


@pytest.mark.parametrize("task_size,max_rounds,per_round_cost", [
    (0, 40, 1.0), (40, 0, 1.0), (40, 40, 0), (-1, 40, 1.0), (40, -2, 1.0), (40, 40, -0.5),
    (float("nan"), 40, 1.0), (float("inf"), 40, 1.0), (40, 40, float("nan")),
])
def test_expected_seconds_rejects_non_positive_and_non_finite(task_size, max_rounds, per_round_cost):
    with pytest.raises(ValueError):
        S.expected_seconds(task_size, max_rounds, per_round_cost)


# ---------------------------------------------------------------- growth signals


def test_snapshot_reads_transcript_bytes_and_mtime(tmp_path):
    tr = tmp_path / "transcript.jsonl"
    _write(tr, b'{"role":"assistant"}\n')
    rec = S.snapshot(tr, tmp_path, fingerprint=_fake_fp({}))
    assert rec.transcript_bytes == len(b'{"role":"assistant"}\n')
    assert rec.transcript_mtime == pytest.approx(tr.stat().st_mtime)
    assert rec.diff_fingerprint == _fingerprint(b"")


def test_snapshot_missing_transcript_is_zero_not_an_error(tmp_path):
    rec = S.snapshot(tmp_path / "nope.jsonl", tmp_path, fingerprint=_fake_fp({}))
    assert rec.transcript_bytes == 0
    assert rec.transcript_mtime == 0.0


def test_advanced_on_transcript_bytes_only(tmp_path):
    st = {}
    tr = tmp_path / "transcript.jsonl"
    first = S.snapshot(tr, tmp_path, fingerprint=_fake_fp(st))
    _write(tr, b"line\n")
    second = S.snapshot(tr, tmp_path, fingerprint=_fake_fp(st))
    assert S.advanced(first, second) is True


def test_advanced_on_transcript_mtime_without_byte_change(tmp_path):
    st = {}
    tr = tmp_path / "transcript.jsonl"
    _write(tr, b"same\n")
    first = S.snapshot(tr, tmp_path, fingerprint=_fake_fp(st))
    os.utime(tr, (first.transcript_mtime + 5, first.transcript_mtime + 5))
    second = S.snapshot(tr, tmp_path, fingerprint=_fake_fp(st))
    assert second.transcript_bytes == first.transcript_bytes
    assert S.advanced(first, second) is True


def test_advanced_on_diff_fingerprint_only(tmp_path):
    st = {"diff": b""}
    tr = tmp_path / "transcript.jsonl"
    _write(tr, b"same\n")
    first = S.snapshot(tr, tmp_path, fingerprint=_fake_fp(st))
    st["diff"] = b" M src/app.py"
    second = S.snapshot(tr, tmp_path, fingerprint=_fake_fp(st))
    assert S.advanced(first, second) is True


def test_frozen_signals_are_not_advancing(tmp_path):
    st = {"diff": b" M src/app.py"}
    tr = tmp_path / "transcript.jsonl"
    _write(tr, b"same\n")
    first = S.snapshot(tr, tmp_path, fingerprint=_fake_fp(st))
    second = S.snapshot(tr, tmp_path, fingerprint=_fake_fp(st))
    assert S.advanced(first, second) is False


def test_no_previous_snapshot_is_not_advancing(tmp_path):
    # the stall timer starts at launch; a missing baseline must not fabricate growth
    current = S.snapshot(tmp_path / "t.jsonl", tmp_path, fingerprint=_fake_fp({}))
    assert S.advanced(None, current) is False


# ---------------------------------------------------------------- verdict


def test_frozen_transcript_and_diff_past_2x_is_stalled_with_frozen_fingerprint(tmp_path):
    tr = tmp_path / "transcript.jsonl"
    _write(tr, b"line\n")
    st = {"diff": b" M src/app.py"}
    fp = _fake_fp(st)

    baseline = S.expected_seconds(10, 40, 6.0)  # 60 s
    launched = 1000.0
    prev, cur = S.snapshot(tr, tmp_path, fingerprint=fp), S.snapshot(tr, tmp_path, fingerprint=fp)
    last_growth = launched
    assert S.advanced(prev, cur) is False

    # exactly 2x is not yet past it; a hair over is
    assert S.check(launched + 2 * baseline, last_growth, baseline) == "growing"
    now = launched + 2 * baseline + 1
    assert S.check(now, last_growth, baseline) == "stalled"

    evidence = S.stall_evidence(now=now, last_growth_time=last_growth, baseline=baseline,
                                current=cur, growth_times=[launched - 30, last_growth],
                                log_path=tr, log_tail_lines=1)
    assert evidence["frozen_fingerprint"] == cur.diff_fingerprint
    assert evidence["stalled_after_seconds"] == pytest.approx(2 * baseline)
    assert evidence["last_growth_time"] == pytest.approx(last_growth)


def test_slow_but_growing_inside_2x_window_is_growing_never_stalled(tmp_path):
    tr = tmp_path / "transcript.jsonl"
    _write(tr, b"a\n")
    st = {"diff": b""}
    fp = _fake_fp(st)
    baseline = S.expected_seconds(20, 40, 3.0)  # 60 s; stall line is 120 s
    t = 0.0
    prev = S.snapshot(tr, tmp_path, fingerprint=fp)
    last_growth = t
    # growth every 90 s: always inside the 2x=120 s window
    for step in range(1, 6):
        t += 90
        with open(tr, "ab") as f:
            f.write(b"tick\n")
        cur = S.snapshot(tr, tmp_path, fingerprint=fp)
        assert S.advanced(prev, cur) is True
        last_growth = t  # caller refreshes the timer on growth
        prev = cur
        assert S.check(t, last_growth, baseline) != "stalled"
    assert t - last_growth < 2 * baseline


def test_paused_backoff_segment_is_waiting_never_stalled():
    now, last_growth, baseline = 1000.0, 100.0, 30.0
    assert now - last_growth > 2 * baseline  # long past the stall line
    assert S.check(now, last_growth, baseline, backoff_until=now + 120) == "waiting"
    # a 429 capacity wait that expires now is evaluated normally, and is past 2x here
    assert S.check(now, last_growth, baseline, backoff_until=now) == "stalled"
    # no backoff at all, still inside 2x -> growing
    assert S.check(last_growth + 1, last_growth, baseline) == "growing"


def test_backoff_never_masks_a_stall_before_the_stall_line():
    # waiting is a backoff verdict, not a "reset"; a short wait inside 2x is still growing
    assert S.check(150.0, 100.0, 60.0, backoff_until=160.0) == "waiting"
    assert S.check(130.0, 100.0, 60.0) == "growing"


@pytest.mark.parametrize("baseline", [0, -1, float("nan"), float("inf")])
def test_check_rejects_bad_baseline(baseline):
    with pytest.raises(ValueError):
        S.check(10.0, 0.0, baseline)


# ---------------------------------------------------------------- resume cap


def test_first_and_second_stall_allow_resume_third_fails_with_evidence():
    task = {}
    evidence = {"frozen_fingerprint": "abc", "last_growth_time": 1.0}
    first = S.resume_decision(task, evidence)
    assert first["action"] == "resume" and first["supervisor_resumes"] == 1
    assert S.record_resume(task, first) == 1

    second = S.resume_decision(task, evidence)
    assert second["action"] == "resume" and second["supervisor_resumes"] == 2
    assert S.record_resume(task, second) == 2

    third = S.resume_decision(task, evidence)
    assert third["action"] == "fail"
    assert third["supervisor_resumes"] == 2  # never a third resume
    assert third["evidence"]["frozen_fingerprint"] == "abc"


def test_fail_decision_cannot_be_recorded_as_a_resume():
    task = {"supervisor_resumes": S.MAX_SUPERVISOR_RESUMES}
    decision = S.resume_decision(task, {})
    assert decision["action"] == "fail"
    with pytest.raises(ValueError):
        S.record_resume(task, decision)


def test_resume_cap_is_per_task_record_and_tolerates_garbage():
    assert S.supervisor_resumes({"supervisor_resumes": 1}) == 1
    assert S.supervisor_resumes({}) == 0
    assert S.supervisor_resumes({"supervisor_resumes": "bad"}) == 0
    assert S.supervisor_resumes({"supervisor_resumes": -4}) == 0


# ---------------------------------------------------------------- evidence bundle


def test_stall_evidence_carries_frozen_fingerprint_and_segment_log_tail(tmp_path):
    tr = tmp_path / "transcript.jsonl"
    log = tmp_path / "worker.log"
    _write(tr, b'{"role":"assistant"}\n')
    _write(log, b"".join(f"line {i}\n".encode() for i in range(1, 101)))
    st = {"diff": b" M frozen.py"}
    fp = _fake_fp(st)
    cur = S.snapshot(tr, tmp_path, fingerprint=fp)

    ev = S.stall_evidence(now=500.0, last_growth_time=200.0, baseline=60.0, current=cur,
                          growth_times=[100.0, 200.0], log_path=log, log_tail_lines=3)
    assert ev["frozen_fingerprint"] == cur.diff_fingerprint
    assert ev["stall_seconds"] == pytest.approx(300.0)
    assert ev["baseline_seconds"] == pytest.approx(60.0)
    assert ev["stalled_after_seconds"] == pytest.approx(120.0)
    assert ev["growth_times"] == [100.0, 200.0]
    assert ev["log_tail"].splitlines() == ["line 98", "line 99", "line 100"]
    assert ev["transcript_bytes"] == len(b'{"role":"assistant"}\n')


def test_stall_evidence_missing_log_is_empty_not_an_error(tmp_path):
    cur = S.snapshot(None, tmp_path, fingerprint=_fake_fp({}))
    ev = S.stall_evidence(now=10.0, last_growth_time=0.0, baseline=1.0, current=cur, log_path=None)
    assert ev["log_tail"] == ""


# ---------------------------------------------------------------- wiring contract


def test_snapshot_default_uses_worker_diff_fingerprint(tmp_path):
    import shutil
    import subprocess

    if shutil.which("git") is None:
        pytest.skip("git CLI unavailable")

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.email=a@b", "-c", "user.name=n",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    tr = tmp_path / "transcript.jsonl"
    _write(tr, b"x\n")
    before = S.snapshot(tr, tmp_path)
    _write(tmp_path / "new.py", b"print('hi')\n")
    after = S.snapshot(tr, tmp_path)
    assert before.diff_fingerprint != after.diff_fingerprint
    assert S.advanced(before, after) is True
