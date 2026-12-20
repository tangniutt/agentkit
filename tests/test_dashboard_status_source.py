# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S4.2 acceptance: panel reads status --json with unchanged order and badges."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"


def seed_status_repo(repo):
    now = datetime.now(timezone.utc)
    rows = [("t-fresh", "done", "pass", 10), ("t-aging", "paused", None, 50),
            ("t-stale", "done", "pass", 180), ("t-running", "running", None, 5)]
    for tid, status, verdict, minutes in rows:
        d = repo / ".agentkit" / "tasks" / tid
        d.mkdir(parents=True, exist_ok=True)
        task = {"id": tid, "status": status, "verdict": verdict,
                "created": (now - timedelta(minutes=minutes)).timestamp(),
                "checks": ["pytest -q"], "allow": [], "acceptance": {"baseline_must_fail": True}}
        (d / "task.json").write_text(json.dumps(task), encoding="utf-8")


def _rows(env):
    return [(i["item_id"], i["staleness"]) for i in env["needs_you"]]


def test_cli_and_panel_status_fixture_agree(repo):
    seed_status_repo(repo)
    proc = subprocess.run([sys.executable, "-m", "agentkit", "status", "--json"], cwd=repo,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    cli = json.loads(proc.stdout)["data"]
    panel = json.loads((DASH / "status.json").read_text(encoding="utf-8"))
    assert cli["schema_version"] == panel["schema_version"] == "status/v1"
    assert _rows(cli) == _rows(panel)
    assert "t-running" not in [i["item_id"] for i in cli["needs_you"]]
    assert all(i["verified_by"] in ("gate", "receipt", "proxy") for i in panel["needs_you"])


def test_panel_source_is_configurable_without_host_values():
    node = shutil.which("node")
    assert node, "node is required to execute the static-site source check"
    script = r"""
globalThis.location = { search: '?source=status' };
const d = require(process.argv[1]);
if (d.source() !== 'status') throw new Error('status source not selected');
if (d.dataUrl() !== './status.json') throw new Error('status default drift');
if (d.snapshotUrl() !== './dashboard-snapshot.json') throw new Error('snapshot default drift');
console.log(JSON.stringify({ source: d.source(), url: d.dataUrl() }));
"""
    proc = subprocess.run([node, "-e", script, str(DASH / "app.js")], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["url"] == "./status.json"
