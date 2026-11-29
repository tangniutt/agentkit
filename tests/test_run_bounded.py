# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Bounded processing for large run logs, with normal-output compatibility."""
import filecmp
import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from agentkit import compress, redact, run
from agentkit.read import parse_spec


def _bounded_log(path: Path, errors: int = 12) -> int:
    line = b"ordinary output line\n"
    ordinary = line * 180000
    middle = b"".join(f"ERROR: bounded-{i}\n".encode() for i in range(errors))
    offset = len(line) * 70000
    path.write_bytes(ordinary[:offset] + middle + ordinary[offset:])
    return 180000 + errors


def test_redact_stream_handles_boundaries_and_multiline_pem(monkeypatch):
    monkeypatch.setattr(redact, "REDACT_CHUNK_BYTES", 64)
    token = "".join(["sk", "-proj-", "AbCdEfGhIjKlMnOpQrStUvWx1234"])
    extra = "".join(["cred", "-", "Z" * 40])
    monkeypatch.setattr(redact, "_EXTRA", {extra})
    pem = ("-----BEGIN PRIVATE KEY-----\n" + "ABCDEFGHIJKLMNOP" * 40 +
           "\n-----END PRIVATE KEY-----\n")
    text = ("x" * 55 + " " + token + "\nregistered=" + extra + "\n" + pem + "suffix")
    src, dst = io.BytesIO(text.encode()), io.BytesIO()

    changed = redact.redact_stream(src, dst)

    assert changed
    assert dst.getvalue().decode() == redact.redact_text(text)
    assert token not in dst.getvalue().decode()
    assert extra not in dst.getvalue().decode()
    assert redact.PRIVATE_KEY_MASK in dst.getvalue().decode()


def test_redaction_fast_path_keeps_unicode_casefold_matches():
    for sample in ("client_ſecret = " + "A" * 20, "paſſword = " + "B" * 20,
                   "Authorİzatİon: Bearer " + "C" * 20):
        assert redact.MASK in redact.redact_text(sample)


def test_redact_file_replaces_only_changed_logs_and_preserves_mode(tmp_path):
    p = tmp_path / "run.stdout.log"
    p.write_bytes(b"ordinary output\n")
    os.chmod(p, 0o640)
    before = p.stat().st_ino
    run._redact_file(p)
    assert p.stat().st_ino == before
    if os.name == "posix":
        assert p.stat().st_mode & 0o777 == 0o640

    token = "".join(["gh", "p_", "aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789"])
    p.write_bytes(f"token {token}\n".encode())
    run._redact_file(p)
    text = p.read_text(encoding="utf-8")
    assert token not in text and redact.MASK in text
    if os.name == "posix":
        assert p.stat().st_mode & 0o777 == 0o640
    assert not list(tmp_path.glob(".run.stdout.log.*"))


def test_lines_counts_bytes_without_reading_the_whole_file(tmp_path, monkeypatch):
    p = tmp_path / "lines.log"
    p.write_bytes(b"first\n\nlast")

    def forbidden(_self):
        raise AssertionError("line counting must not call read_bytes")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    assert run._lines(p) == 3
    p.write_bytes(b"")
    assert run._lines(p) == 0


def test_bounded_view_caps_middle_severe_lines(tmp_path, monkeypatch):
    p = tmp_path / "large.log"
    total = _bounded_log(p)
    monkeypatch.setattr(run, "RUN_FILTER_MAX_SEVERE_LINES", 5)

    view, counted = run._bounded_view(p)

    assert counted == total
    assert view.count("ERROR: bounded-") == 5
    assert "5 severe lines kept" in view
    assert len(view) < run.RUN_FILTER_HEAD_BYTES + run.RUN_FILTER_TAIL_BYTES + 4096


def test_bounded_view_preserves_unicode_severity(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "RUN_FILTER_MAX_BYTES", 512)
    monkeypatch.setattr(run, "RUN_FILTER_HEAD_BYTES", 64)
    monkeypatch.setattr(run, "RUN_FILTER_TAIL_BYTES", 512)
    monkeypatch.setattr(run, "_IO_CHUNK_BYTES", 128)
    severe = "ſevere unicode\nE\u00a0\u00a0x\nfaıl unicode\n"
    p = tmp_path / "unicode.log"
    p.write_text("ordinary\n" * 20 + severe + "ordinary\n" * 200, encoding="utf-8")

    view, _ = run._bounded_view(p)

    for line in severe.splitlines():
        assert line in view


def test_large_filter_selection_uses_only_bounded_samples(tmp_path, monkeypatch):
    p = tmp_path / "large.log"
    _bounded_log(p)
    empty = tmp_path / "empty.log"
    empty.write_bytes(b"")
    samples = []
    select_filter = compress.select_filter

    def record_sample(command, text):
        samples.append(text)
        return select_filter(command, text)

    monkeypatch.setattr(compress, "select_filter", record_sample)
    monkeypatch.setattr(compress, "compress", lambda command, text, filt=None: (text, {"applied": False}))

    err, out, info = run.filter_streams("cat", empty, p)

    assert not err and info is None
    assert samples and len(samples[0]) <= 4 * run.RUN_FILTER_HEAD_BYTES + 3
    assert len(out) < run.RUN_FILTER_HEAD_BYTES + run.RUN_FILTER_TAIL_BYTES + 4096


def test_fit_tails_measures_only_a_bounded_path_slice(tmp_path, monkeypatch):
    p = tmp_path / "large.log"
    p.write_bytes(b"x" * (run.RUN_FILTER_MAX_BYTES + 100))
    measured = []
    dumps = run.dumps

    def forbidden(_self):
        raise AssertionError("large path sampling must not call read_bytes")

    def record_dumps(value):
        measured.append(len(value))
        return dumps(value)

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(run, "dumps", record_dumps)

    err, out, e_cut, o_cut, e_total, o_total = run.fit_tails("", p, 200)

    assert not err and out.endswith("x") and e_cut is False and o_cut is True
    assert (e_total, o_total) == (0, 1)
    assert measured and max(measured) <= 200 * 4 + 4
    assert len(dumps(out)) <= 200


_SUPERVISOR = r"""
import json, resource, subprocess, sys, time
started = time.monotonic()
p = subprocess.run([sys.executable, "-m", "agentkit", *sys.argv[1:]],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
print(json.dumps({"code": p.returncode, "stdout": p.stdout, "stderr": p.stderr,
                  "wall_s": time.monotonic() - started,
                  "maxrss": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss}))
"""


def _write_benchmark_log(path: Path, count: int = 300000) -> None:
    line = b"x" * 72 + b"\n"
    middle = count // 2
    with path.open("wb") as f:
        for start in range(0, count, 10000):
            block = b"".join(f"{i:06d} ".encode() + line for i in range(start, start + 10000))
            if start <= middle < start + 10000:
                block = block.replace(f"{middle:06d} ".encode() + line, b"ERROR: boom-marker\n", 1)
            f.write(block)


def _next_spec(result: dict) -> tuple[str, int, int]:
    parts = shlex.split(result["next"])
    assert parts[:2] == ["agentkit", "read"]
    path, start, end, symbol = parse_spec(parts[2])
    assert symbol is None and start is not None and end is not None
    return path, start, end


@pytest.mark.skipif(os.name != "posix", reason="peak child RSS measurement requires POSIX")
def test_large_run_is_bounded_keeps_middle_error_and_raw_log(ak, repo):
    big = repo / "big.log"
    _write_benchmark_log(big)
    count = 300000
    report = subprocess.run(
        [sys.executable, "-c", _SUPERVISOR, "run", "cat big.log", "--budget", "4000"],
        cwd=repo, env=ak.env, capture_output=True, text=True, timeout=20, check=True,
    )
    measured = json.loads(report.stdout)
    assert measured["code"] == 0, measured["stderr"]
    assert measured["stdout"].count("\n") == 1
    result = json.loads(measured["stdout"])
    assert set(result) == {"ok", "data", "error", "truncated", "next"}
    assert result["ok"] and result["error"] is None and result["truncated"]
    assert result["data"]["exit_code"] == 0 and not result["data"]["timed_out"]
    assert "ERROR: boom-marker" in result["data"]["stdout_tail"]
    assert measured["wall_s"] < 15
    assert measured["wall_s"] - result["data"]["duration_s"] < 12
    rss = measured["maxrss"] * (1024 if sys.platform.startswith("linux") else 1)
    assert rss < 250 * 1024 * 1024

    log_rel = result["data"]["logs"]["stdout"]
    log = repo / log_rel
    assert filecmp.cmp(big, log, shallow=False)
    path, start, end = _next_spec(result)
    assert path == log_rel and start > 1 and end == count
    page = ak.next(result, budget=4000)
    assert page["ok"] and page["data"]["total_lines"] == count
    assert page["data"]["content"].startswith(f"{start}|")

    run_id = log.name.removesuffix(".stdout.log")
    raw = ak("logs", run_id, "--raw", budget=4000)
    assert raw["ok"] and raw["truncated"]
    raw_path, raw_start, raw_end = _next_spec(raw)
    assert raw_path == log_rel and raw_start > 1 and raw_end == count
    assert raw["data"]["stdout"].endswith("299999 " + "x" * 72 + "\n")

    unfiltered = ak("run", "cat big.log", "--raw", budget=4000)
    assert unfiltered["ok"] and "filtered" not in unfiltered["data"]
    assert "boom-marker" not in unfiltered["data"]["stdout_tail"]
    assert unfiltered["data"]["stdout_tail"].endswith("299999 " + "x" * 72 + "\n")
