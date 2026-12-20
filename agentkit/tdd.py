# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 5b: TDD evidence (red on the base for the right reason, green on the diff).

Opt-in per task (``task create --tdd``) or per project (``[tasks] tdd_evidence = true``); the
flag is frozen into the task's acceptance criteria (``acceptance.tdd``), so absent = today's
verify, byte for byte.

``tasks.verify_task`` already runs the acceptance checks on a pristine tree at the base commit
(the ``baseline_must_fail`` run). TDD evidence reuses that run and that runner
(``verify.run_checks``, same tree, env and jail) instead of a new one:

* the worker's diff touched no test file -> the baseline run itself is the red evidence (the
  manager's test already existed on the base);
* the diff adds or changes test files -> those test files alone are overlaid on the base tree
  and the same checks run once more there: "the new test is red on the old code".

A red check counts only when it failed for the RIGHT reason: its output names a targeted test
(a changed test file, or a test path / node id in the check command) together with an assertion
marker, and carries none of the wrong-reason markers (import / collection / syntax errors,
missing files, no tests collected, a missing command, a timeout). Green is every acceptance
check passing on the full diff. Anything else fails closed: a ``pass`` verdict becomes
``needs_review`` with a ``tdd_evidence`` flag. The evidence (each red check with its log id and
reason, the targets, the overlay) goes into ``report.json["tdd"]`` and the red runs into the
evidence receipt as ``phase: tdd_red`` checks with their log hashes.
"""

from __future__ import annotations

import re
from pathlib import Path

RESULTS = ("ok", "no_red", "wrong_reason", "not_green", "skipped")
_WRONG = re.compile(
    r"(ImportError|ModuleNotFoundError|SyntaxError|IndentationError|ERROR collecting|errors? during collection|"
    r"file or directory not found|no tests ran|collected 0 items|fixture '[^']+' not found|"
    r"command not found|No such file or directory|cannot find package|could not compile|"
    r"Permission denied)", re.I)
_ASSERT = re.compile(r"(AssertionError|\bassert\b|\bFAILED\b|--- FAIL|\bexpected\b|panicked at|assert_eq)", re.I)
_TEST_DIR = re.compile(r"^[\w./-]*\btests?/?$")
_TEST_TOKEN = re.compile(r"[\w./-]*test[\w./-]*\.(?:py|js|ts|go|rs)(?:::[\w\[\]-]+)*|\btest_\w+|\bTest\w+", re.I)


def enabled(t: dict) -> bool:
    return bool((t.get("acceptance") or {}).get("tdd"))


def targets(changes: dict, checks: list, test_path_re) -> list:
    """What a right-reason failure must mention: changed test files (+ their basenames) and the
    test paths / node ids / test names spelled in the check commands. Deterministic order."""
    out = []
    for rel, st in sorted(changes.items()):
        if st != "D" and test_path_re.search(rel):
            out += [rel, Path(rel).name]
    for cmd in checks:
        for tok in _TEST_TOKEN.findall(str(cmd)):
            out += [tok] + ([tok.split("::")[-1]] if "::" in tok else []) + [Path(tok.split("::")[0]).name]
        # a test directory named by the check (``pytest tests``) targets the files under it
        out += [w.rstrip("/") + "/" for w in str(cmd).split() if _TEST_DIR.match(w)]
    return [x for x in dict.fromkeys(out) if x and x not in ("tests", "test")]


def overlay_paths(changes: dict, test_path_re) -> list:
    """The changed test files to lay over the base tree for the red run (deletions excluded)."""
    return [rel for rel, st in sorted(changes.items()) if st != "D" and test_path_re.search(rel)]


def _log_text(log_dir: Path, item: dict) -> str:
    text = ""
    log = item.get("log")
    if log:
        for stream in ("stdout", "stderr"):
            p = Path(log_dir) / f"{log}.{stream}.log"
            try:
                text += p.read_text(encoding="utf-8", errors="replace")[-20000:] + "\n"
            except OSError:
                pass
    return text + str(item.get("why") or "")


def classify(item: dict, log_dir: Path, tgts: list) -> str:
    """One red-run check -> ``right`` | ``wrong`` | ``pass``. Never guesses ``right``."""
    if item.get("result") == "pass":
        return "pass"
    if item.get("result") != "fail" or item.get("timed_out") or str(item.get("why") or "").startswith("timeout "):
        return "wrong"
    if item.get("exit") in (4, 5, 126, 127):  # pytest usage / no tests collected, shell not-found
        return "wrong"
    text = _log_text(log_dir, item)
    if _WRONG.search(text):
        return "wrong"
    if _ASSERT.search(text) and any(t in text for t in tgts):
        return "right"
    return "wrong"


def evidence(red: list, green: list, log_dir: Path, tgts: list, overlay: list, reused: bool) -> dict:
    rows = []
    for item in red:
        reason = classify(item, log_dir, tgts)
        rows.append({k: item.get(k) for k in ("cmd", "result", "exit", "why", "log") if item.get(k) is not None}
                    | {"reason": reason})
    green_ok = bool(green) and all(c.get("result") == "pass" for c in green)
    if any(r["reason"] == "wrong" for r in rows):
        result = "wrong_reason"
    elif not any(r["reason"] == "right" for r in rows):
        result = "no_red"
    elif not green_ok:
        result = "not_green"
    else:
        result = "ok"
    return {"result": result, "red": rows, "green": green_ok, "targets": tgts[:12],
            "overlay": overlay, "red_run": "baseline" if reused else "baseline+tests"}


def skipped(why: str) -> dict:
    return {"result": "skipped", "why": why}
