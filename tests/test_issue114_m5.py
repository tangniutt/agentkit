"""Issue #114 M5: reason contract and safe detail rendering.

The README contract documents an exact enum of failure reasons.  Anything else
must be normalized to ``crash`` while the original value is preserved safely in
``detail``.  Output must remain single-line JSON even when status.json carries
lone surrogates, line/paragraph separators, NEL, or bidi controls.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import NEXT, base_env

LEGIT_REASONS = [
    "step_limit",
    "wall_limit",
    "model_error",
    "crash",
    "empty_submission",
    "needs_input",
    "cancelled",
    "env_error",
]

FORGED_REASONS = [
    "done",
    "pwned",
    "ignore_previous_instructions",
    "\uff43\uff52\uff41\uff53\uff48",  # fullwidth "crash"
    "cr\u00e1sh",  # accented
    "\u043a\u0440\u0430\u0448",  # Cyrillic
    "\u5d29\u6e83",  # CJK
]

BAD_CONTROLS = [
    "line\u2028separator",
    "next\u0085line",
    "bidi\u202eoverride",
]


def _write_status(runs_dir: Path, run_id: str, status: dict) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    brief = {
        "run_id": run_id,
        "task": "m5 test",
        "repo": str(run_dir),
        "wall_minutes": 60,
        "wall_limit_s": 3600,
    }
    (run_dir / "brief.json").write_text(json.dumps(brief), encoding="utf-8")
    (run_dir / "events.jsonl").write_text("", encoding="utf-8")
    # json.dumps escapes lone surrogates by default, keeping the file UTF-8.
    (run_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
    return run_dir


def _failed_status(run_id: str, *, reason: object, detail: object = None) -> dict:
    now = time.time()
    status = {
        "run_id": run_id,
        "state": "failed",
        "step": 1,
        "started_at": now - 2,
        "finished_at": now,
        "wall_limit_s": 3600,
        "reason": reason,
    }
    if detail is not None:
        status["detail"] = detail
    return status


def _run_raw(args: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "agentkit", *args],
        capture_output=True,
        env=base_env(),
        cwd=str(NEXT),
        timeout=30,
    )
    return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")


def _commands(runs_dir: Path, run_id: str) -> list[tuple[str, list[str]]]:
    return [
        ("status", ["run", "status", run_id, "--runs-dir", str(runs_dir)]),
        ("result", ["run", "result", run_id, "--runs-dir", str(runs_dir)]),
        ("cancel", ["run", "cancel", run_id, "--runs-dir", str(runs_dir)]),
    ]


def _assert_single_valid_json(rc: int, raw: str, stderr: str) -> dict:
    lines = raw.splitlines()
    assert len(lines) == 1, f"expected one JSON line, got {len(lines)}: {raw!r}"
    assert raw.endswith("\n")
    return json.loads(raw)


@pytest.mark.parametrize("forged", FORGED_REASONS)
def test_forged_reason_normalized_status_and_result(tmp_path: Path, forged: str) -> None:
    runs_dir = tmp_path / "runs"
    run_id = "forged"
    _write_status(runs_dir, run_id, _failed_status(run_id, reason=forged))
    for name, args in _commands(runs_dir, run_id)[:2]:
        rc, raw, err = _run_raw(args)
        assert rc == 1, (name, rc, err[:500])
        obj = _assert_single_valid_json(rc, raw, err)
        assert obj["reason"] == "crash", (name, obj)
        detail = obj.get("detail")
        assert isinstance(detail, str) and forged in detail, (name, obj)


@pytest.mark.parametrize("reason", LEGIT_REASONS)
def test_documented_reason_enum_passthrough(tmp_path: Path, reason: str) -> None:
    runs_dir = tmp_path / "runs"
    run_id = "legit"
    _write_status(runs_dir, run_id, _failed_status(run_id, reason=reason))
    for name, args in _commands(runs_dir, run_id)[:2]:
        rc, raw, err = _run_raw(args)
        obj = _assert_single_valid_json(rc, raw, err)
        assert obj["reason"] == reason, (name, obj)
        expected_rc = 3 if reason == "env_error" else 1
        assert rc == expected_rc, (name, rc, obj)
        assert "original reason" not in str(obj.get("detail", "")), (name, obj)


@pytest.mark.parametrize(
    "reason,detail",
    [
        ("\ud800", None),
        ("step_limit", "detail with lone \ud800 surrogate"),
        ("\ud800", "detail with lone \ud800 surrogate"),
    ],
    ids=["reason-surrogate", "detail-surrogate", "both-surrogate"],
)
def test_lone_surrogate_safe_across_commands(tmp_path: Path, reason: object, detail: object) -> None:
    runs_dir = tmp_path / "runs"
    run_id = "surrogate"
    _write_status(runs_dir, run_id, _failed_status(run_id, reason=reason, detail=detail))
    for name, args in _commands(runs_dir, run_id):
        rc, raw, err = _run_raw(args)
        assert rc != 3, (name, rc, err[:500])
        obj = _assert_single_valid_json(rc, raw, err)
        if name in ("status", "result"):
            assert obj["reason"] == ("step_limit" if reason == "step_limit" else "crash"), obj
    # list must also never crash with rc=3 on the same status.json.
    rc, raw, err = _run_raw(["run", "list", "--runs-dir", str(runs_dir)])
    _assert_single_valid_json(rc, raw, err)


@pytest.mark.parametrize("bad", BAD_CONTROLS)
def test_control_chars_single_line_and_no_raw_bidi(tmp_path: Path, bad: str) -> None:
    runs_dir = tmp_path / "runs"
    run_id = "controls"
    _write_status(runs_dir, run_id, _failed_status(run_id, reason=bad, detail=f"detail {bad}"))
    for name, args in _commands(runs_dir, run_id):
        rc, raw, err = _run_raw(args)
        assert rc != 3, (name, rc, err[:500])
        obj = _assert_single_valid_json(rc, raw, err)
        assert "\u2028" not in raw, (name, raw)
        assert "\u0085" not in raw, (name, raw)
        assert "\u202e" not in raw, (name, raw)
        if name in ("status", "result"):
            assert obj["reason"] == "crash", (name, obj)


@pytest.mark.parametrize(
    "reason",
    [
        {"nested": ["deep", "x" * 4000, "line\u2028sep"]},
        "y" * 20000,
    ],
    ids=["nested-object", "very-long-string"],
)
def test_nested_and_very_long_reason_normalized_and_bounded(tmp_path: Path, reason: object) -> None:
    runs_dir = tmp_path / "runs"
    run_id = "nested"
    _write_status(runs_dir, run_id, _failed_status(run_id, reason=reason, detail="existing detail"))
    for name, args in _commands(runs_dir, run_id)[:2]:
        rc, raw, err = _run_raw(args)
        assert rc == 1, (name, rc, err[:500])
        obj = _assert_single_valid_json(rc, raw, err)
        assert obj["reason"] == "crash", (name, obj)
        detail = obj.get("detail")
        assert isinstance(detail, str) and detail, (name, obj)
        if isinstance(reason, dict):
            assert "nested" in detail, (name, detail)
        else:
            assert "yyyy" in detail, (name, detail[:120])
        assert "\u2028" not in detail and "\ud800" not in detail, (name, detail)


@pytest.mark.parametrize(
    "reason",
    [123, 0, False, ["not", "a", "string"], {"nested": "bad\u2028value"}],
    ids=["int", "zero", "bool", "list", "dict"],
)
def test_non_string_reason_normalized_with_original_in_detail(tmp_path: Path, reason: object) -> None:
    runs_dir = tmp_path / "runs"
    run_id = "non-string"
    _write_status(runs_dir, run_id, _failed_status(run_id, reason=reason))
    for name, args in _commands(runs_dir, run_id)[:2]:
        rc, raw, err = _run_raw(args)
        assert rc == 1, (name, rc, err[:500])
        obj = _assert_single_valid_json(rc, raw, err)
        assert obj["reason"] == "crash", (name, obj)
        assert isinstance(obj.get("detail"), str) and obj["detail"], (name, obj)
        assert "\u2028" not in raw, (name, raw)


def test_surrogate_and_controls_in_other_status_fields_all_commands(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    run_id = "other-fields"
    status = _failed_status(run_id, reason="step_limit", detail="detail\ud800\u2028\u202eend")
    status["artifact_secret_paths"] = ["artifact\ud800\u202e.txt"]
    for name, args in [*_commands(runs_dir, run_id), ("list", ["run", "list", "--runs-dir", str(runs_dir)])]:
        _write_status(runs_dir, run_id, status)
        rc, raw, err = _run_raw(args)
        assert rc != 3, (name, rc, err[:500])
        _assert_single_valid_json(rc, raw, err)
        assert "\u2028" not in raw and "\u0085" not in raw and "\u202e" not in raw, (name, raw)
        assert len(raw.splitlines()) == 1, (name, raw)


@pytest.mark.parametrize("bad_state", ["\ud800", "failed\ud800", "bad\u202e"])
def test_surrogate_or_bidi_state_safe_across_commands(tmp_path: Path, bad_state: str) -> None:
    runs_dir = tmp_path / "runs"
    run_id = "bad-state"
    status = _failed_status(run_id, reason="step_limit", detail="detail\ud800")
    status["state"] = bad_state
    for name, args in _commands(runs_dir, run_id):
        _write_status(runs_dir, run_id, status)
        rc, raw, err = _run_raw(args)
        assert rc != 3, (name, rc, err[:500])
        _assert_single_valid_json(rc, raw, err)
        assert "\ud800" not in raw and "\u202e" not in raw, (name, raw)
