# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S1.3 acceptance: a portable static dashboard with explicit age and verified_by."""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from agentkit import owner_dashboard as OD

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
FILES = ("index.html", "style.css", "app.js", "config.js", "dashboard-snapshot.json", "status.json", "README.md")


def test_dashboard_is_a_build_free_static_site():
    for name in FILES:
        assert (DASH / name).is_file(), name
    html = (DASH / "index.html").read_text(encoding="utf-8")
    assert 'name="viewport"' in html and "width=device-width" in html
    assert "http://" not in html.replace("http://www.w3.org", "")
    assert "<script" in html and "src=\"./app.js\"" in html
    assert all(x not in html for x in ("build/", "node_modules", "cdn.", "unpkg", "jsdelivr"))
    app = (DASH / "app.js").read_text(encoding="utf-8")
    assert "if (typeof document !== \"undefined\") load();" in app


def test_fixture_snapshot_has_three_badge_tiers_and_verified_by():
    snap = json.loads((DASH / "dashboard-snapshot.json").read_text(encoding="utf-8"))
    assert snap["schema_version"] == OD.SCHEMA_VERSION
    tiers = {i["item_id"]: i["staleness"] for i in snap["needs_you"]}
    assert tiers["fresh-10m"] == "fresh"
    assert tiers["aging-50m"] == "aging"
    assert tiers["stale-3h"] == "stale"
    assert all(i["verified_by"] in OD.VERIFIED_BY for i in snap["needs_you"])
    assert snap["landed"] and snap["landed"][0]["state"] == "done"
    OD.assert_host_neutral(snap)


def test_static_files_carry_no_host_runtime_identifiers():
    blob = "\n".join((DASH / n).read_text(encoding="utf-8") for n in FILES)
    for needle in ("/Users/", "C:\\Users\\", "/home/", "chat_id", "goal_id", "conversation_id"):
        assert needle not in blob, needle
    css = (DASH / "style.css").read_text(encoding="utf-8")
    for cls in ("badge-fresh", "badge-aging", "badge-stale"):
        assert cls in css
    assert "@keyframes" not in css and "animation" not in css


def test_js_payload_and_badge_contract():
    assert shutil.which("node"), "node is required to execute the static-site unit check"
    script = """
const d = require(process.argv[1]);
const item = { item_id: 'x-1', verified_by: 'gate', age_sec: 600,
               context: 'c'.repeat(500), staleness: 'aging' };
const p = d.payloadFor(item);
const keys = Object.keys(p).join(',');
if (keys !== 'item_id,verified_by,age_sec,context') throw new Error('payload keys: ' + keys);
if (p.item_id !== 'x-1' || p.verified_by !== 'gate' || p.age_sec !== 600) throw new Error('payload values');
if (p.context.length !== 240) throw new Error('context not compact');
if (d.badgeClass(item) !== 'badge-aging') throw new Error('badge class');
if (d.humanAge(600) !== '10m') throw new Error('age label');
console.log(JSON.stringify(p));
"""
    proc = subprocess.run([shutil.which("node"), "-e", script, str(DASH / "app.js")],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["item_id"] == "x-1"


def test_portable_http_server_serves_dashboard_from_a_clean_directory(tmp_path):
    clean = tmp_path / "portable-dashboard"
    shutil.copytree(DASH, clean)
    assert not (clean / ".agentkit").exists()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
                            cwd=str(clean), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = f"http://127.0.0.1:{port}/"
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "index.html", timeout=1).read()
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("local static server did not start")
        for name in FILES:
            with urllib.request.urlopen(base + name, timeout=3) as resp:
                assert resp.status == 200, name
        with urllib.request.urlopen(base + "dashboard-snapshot.json", timeout=3) as resp:
            snap = json.loads(resp.read().decode("utf-8"))
        assert snap["schema_version"] == OD.SCHEMA_VERSION
    finally:
        proc.terminate()
        proc.wait(timeout=10)
