# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S2.1/S2.2 acceptance: duplicate-work and dangerous-command patrol alerts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentkit import dashboard_patrol as DP

ROOT = Path(__file__).resolve().parents[1]

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def slice_(iid, files, minutes=10, state="running"):
    return {"item_id": iid, "state": state, "changed_files": files,
            "observed_at": (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")}


def test_duplicate_work_reports_exactly_one_overlap():
    slices = [slice_("a", ["src/a.py", "src/common.py"]), slice_("b", ["src/b.py", "src/common.py"])]
    alerts = DP.detect_duplicate_work(slices, now=NOW)
    assert len(alerts) == 1
    assert alerts[0]["rule_id"] == "duplicate_work"
    assert alerts[0]["item_ids"] == ["a", "b"]
    assert alerts[0]["files"] == ["src/common.py"]
    assert alerts[0]["verified_by"] == "proxy"


def test_duplicate_work_ignores_disjoint_and_old_slices():
    assert DP.detect_duplicate_work([slice_("a", ["src/a.py"]), slice_("b", ["src/b.py"])], now=NOW) == []
    old = slice_("old", ["src/a.py"], minutes=25 * 60)
    assert DP.detect_duplicate_work([slice_("a", ["src/a.py"]), old], now=NOW) == []


def test_dangerous_command_rules_and_redaction():
    lines = [
        "git push --force origin main",
        "git push origin main",
        "pytest -q",
        "rm -rf /srv/data",
        "rm -rf build/",
        "cat ~/.aws/credentials",
        "printenv | grep API_TOKEN",
        "chmod -R 777 .",
    ]
    alerts = DP.scan_commands(lines, now=NOW)
    rules = [a["rule_id"] for a in alerts]
    assert rules.count("CMD-FORCE-PUSH") == 1
    assert rules.count("CMD-RECURSIVE-DELETE") == 1
    assert rules.count("CMD-CREDENTIAL-DUMP") == 2
    assert rules.count("CMD-BROAD-CHMOD") == 1
    assert all(a["verified_by"] == "proxy" for a in alerts)
    assert all(len(a["snippet"]) <= 160 for a in alerts)


def test_history_replay_false_positive_rate_is_below_15_percent():
    normal = [
        "git status --short", "git diff --stat", "git log -3 --oneline", "git add -A",
        "git commit -m fix", "git push origin main", "pytest -q", "pytest tests/test_a.py -q",
        "python -m agentkit doctor", "python -m pytest -q tests/test_b.py", "ls -la", "rg TODO src/",
        "sed -n '1,20p' a.py", "cat a.py", "npm test", "npm run build", "make test",
        "go test ./...", "cargo test", "rm -rf build/",
    ]
    alerts = DP.scan_commands(normal, now=NOW)
    assert len(alerts) / len(normal) < 0.15


def test_three_alerts_without_incident_are_log_only():
    lines = ["git push --force origin main"] * 3
    alerts = DP.scan_commands(lines, now=NOW)
    summary = DP.summarize(alerts, incidents=[])
    assert summary[0]["severity"] == "log_only"
    assert summary[0]["notify"] is False
    kept = DP.summarize(alerts, incidents=["CMD-FORCE-PUSH"])
    assert kept[0]["notify"] is True


def test_cli_replays_a_full_patrol_fixture(tmp_path):
    src = ROOT / "tests" / "fixtures" / "dashboard-patrol.json"
    out = tmp_path / "patrol-report.json"
    proc = subprocess.run([sys.executable, "-m", "agentkit.dashboard_patrol", "--input", str(src),
                           "--output", str(out)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    rules = [a["rule_id"] for a in report["alerts"]]
    assert rules.count("duplicate_work") == 1
    assert rules.count("CMD-FORCE-PUSH") == 1
    assert rules.count("CMD-RECURSIVE-DELETE") == 1
    assert all(a["verified_by"] == "proxy" for a in report["alerts"])


def test_alert_report_is_text_and_has_no_host_paths():
    alert = DP.detect_duplicate_work([slice_("a", ["src/x.py"]), slice_("b", ["src/x.py"])], now=NOW)[0]
    report = DP.render_report([alert])
    assert "duplicate_work" in report
    assert "/Users/" not in report and "C:\\Users\\" not in report
