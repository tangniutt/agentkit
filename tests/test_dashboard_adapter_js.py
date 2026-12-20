# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S1.4 browser-side contract: duplicate-click guard and failure feedback."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

DASH = Path(__file__).resolve().parents[1] / "dashboard"


def test_static_adapter_blocks_duplicates_and_reports_failure():
    node = shutil.which("node")
    assert node, "node is required to execute the static-site adapter check"
    script = r"""
globalThis.DASHBOARD_CONFIG = {
  snapshotUrl: './dashboard-snapshot.json',
  defaultAdapter: 'webhook',
  adapters: { webhook: { url: 'http://127.0.0.1:1/hook' } }
};
globalThis.location = { search: '?adapter=webhook' };
const d = require(process.argv[1]);
let calls = 0, fail = false;
globalThis.fetch = async function () {
  calls++;
  if (fail) throw new Error('offline');
  return { ok: true, status: 200 };
};
const status = { textContent: '' };
global.document = { getElementById: function (id) { return id === 'status' ? status : null; } };
const item = { item_id: 'slice-1', verified_by: 'gate', age_sec: 600, context: 'gate red' };
const button = { disabled: false };
(async function () {
  await d.callManager(item, button);
  await d.callManager(item, button);
  if (calls !== 1) throw new Error('duplicate click sent ' + calls + ' requests');
  if (!status.textContent.includes('已送达')) throw new Error('success feedback missing');
  const retry = { disabled: false };
  fail = true;
  await d.callManager(item, retry);
  if (retry.disabled !== false) throw new Error('button stayed disabled after failure');
  if (!status.textContent.includes('送达失败')) throw new Error('failure feedback missing');
  console.log(JSON.stringify({ calls: calls, status: status.textContent }));
})().catch(function (e) { console.error(e); process.exit(1); });
"""
    proc = subprocess.run([node, "-e", script, str(DASH / "app.js")], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    # one success delivery + one deliberate failure retry; the duplicate second click added none
    assert out["calls"] == 2
    assert "送达失败" in out["status"]
