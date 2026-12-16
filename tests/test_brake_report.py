# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline stall-brake effectiveness report (eval/brake_report.py).

Inventory intent:
- synthetic task records aggregate to the right per-task brake counts and round medians;
- a task with no brake event lands in the "without" bucket, never in both;
- small samples are flagged, not silently averaged;
- the report is plain JSON-serialisable data (no model, no network).
On pristine 0.3.31 ``eval.brake_report`` does not exist, so collection fails.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.brake_report import main, median, scan, summarize  # noqa: E402


def _task(log_root: Path, tid: str, rounds: int, *, status: str = "done",
          verdict: str | None = "pass", events: list[str] | None = None) -> None:
    tdir = log_root / "tasks" / tid
    tdir.mkdir(parents=True)
    rec = {"id": tid, "rounds": rounds, "status": status}
    (tdir / "task.json").write_text(json.dumps(rec), encoding="utf-8")
    if verdict is not None:
        (tdir / "report.json").write_text(json.dumps({"verdict": verdict}), encoding="utf-8")
    ev = [{"ts": 1.0, "run_id": tid, "step": i, "component": "worker", "event": name}
          for i, name in enumerate(events or [])]
    (log_root / "logs").mkdir(exist_ok=True)
    (log_root / "logs" / f"events-{tid}.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in ev), encoding="utf-8")


def _fixture(root: Path) -> Path:
    ak = root / ".agentkit"
    _task(ak, "t001", 30, events=["core_edit_brake", "core_edit_brake", "zero_edit_brake"])
    _task(ak, "t002", 10, events=[])
    _task(ak, "t003", 250, status="cancelled", verdict=None, events=["readonly_steer"] * 5)
    _task(ak, "t004", 40, verdict="fail", events=["core_edit_stop"])
    return ak


def test_per_task_brake_counts(tmp_path):
    ak = _fixture(tmp_path)
    rep = scan(ak)
    by_id = {t["id"]: t for t in rep["tasks"]}
    assert set(by_id) == {"t001", "t002", "t003", "t004"}

    assert by_id["t001"]["brakes"]["core_edit_steer"] == 2
    assert by_id["t001"]["brakes"]["zero_edit"] == 1
    assert by_id["t001"]["brakes"]["readonly"] == 0
    assert by_id["t002"]["brakes"] == {"core_edit_steer": 0, "core_edit_stop": 0,
                                       "readonly": 0, "zero_edit": 0}
    assert by_id["t003"]["brakes"]["readonly"] == 5
    assert by_id["t004"]["brakes"]["core_edit_stop"] == 1


def test_outcome_and_rounds(tmp_path):
    ak = _fixture(tmp_path)
    by_id = {t["id"]: t for t in scan(ak)["tasks"]}
    assert by_id["t001"]["outcome"] == "pass"
    assert by_id["t004"]["outcome"] == "fail"
    # no report.json -> the task status is the outcome
    assert by_id["t003"]["outcome"] == "cancelled"
    assert by_id["t003"]["rounds"] == 250


def test_median_rounds_with_and_without_brake(tmp_path):
    ak = _fixture(tmp_path)
    agg = summarize(scan(ak)["tasks"])
    # fired: 30, 250, 40 -> 40 ; not fired: 10
    assert agg["fired"]["n"] == 3
    assert agg["fired"]["median_rounds"] == 40
    assert agg["clean"]["n"] == 1
    assert agg["clean"]["median_rounds"] == 10
    assert agg["tasks"] == 4


def test_task_with_no_brake_is_only_in_clean_bucket(tmp_path):
    agg = summarize(scan(_fixture(tmp_path))["tasks"])
    assert agg["clean"]["ids"] == ["t002"]
    assert "t002" not in agg["fired"]["ids"]


def test_counts_per_brake_and_small_n_caveat(tmp_path):
    rep = scan(_fixture(tmp_path))
    counts = rep["brake_counts"]
    assert counts["core_edit_steer"] == 2
    assert counts["core_edit_stop"] == 1
    assert counts["readonly"] == 5
    assert counts["zero_edit"] == 1
    # most-fired brake is readable off the aggregate
    assert rep["most_fired"] == "readonly"
    # 4 tasks is below the caveat floor
    assert rep["small_n"] is True
    assert any("small" in c.lower() or "n=" in c.lower() for c in rep["caveats"])


def test_clean_report_has_no_small_n_claim(tmp_path):
    ak = tmp_path / ".agentkit"
    for i in range(12):
        _task(ak, f"t1{i:02d}", 20 + i, events=["zero_edit_brake"] if i % 2 else [])
    rep = scan(ak)
    assert rep["small_n"] is False
    assert not any("<" in c for c in rep["caveats"])


def test_median_helper():
    assert median([]) is None
    assert median([5]) == 5
    assert median([1, 9]) == 5
    assert median([3, 1, 2]) == 2


def test_report_is_json_serialisable(tmp_path, capsys):
    ak = _fixture(tmp_path)
    rc = main(["--agentkit", str(ak)])
    assert rc == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["schema_version"]
    assert len(data["tasks"]) == 4


def test_external_backend_zero_counts_are_called_out(tmp_path):
    """A non-builtin backend emits no brake events; zero must not read as 'never fired'."""
    ak = tmp_path / ".agentkit"
    _task(ak, "t001", 50, events=[])
    rep = scan(ak)
    assert rep["most_fired"] is None
    assert any("backend" in c.lower() for c in rep["caveats"])


def test_long_task_is_listed(tmp_path):
    ak = _fixture(tmp_path)
    rep = scan(ak)
    assert rep["long_tasks"][0]["id"] == "t003"
    assert rep["long_tasks"][0]["rounds"] == 250
