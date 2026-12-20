# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S1.4 acceptance: fixed-payload call-manager adapters and a local mock webhook."""
from __future__ import annotations

import json
import socket
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentkit import dashboard_adapter as DA
from agentkit.core import AKError

PAYLOAD = {"item_id": "slice-1", "verified_by": "gate", "age_sec": 600, "context": "tests/test_pack_unit.py is red"}
RECEIVED = []


class MockWebhook(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        RECEIVED.append(json.loads(self.rfile.read(length).decode("utf-8")))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def webhook():
    RECEIVED.clear()
    server = ThreadingHTTPServer(("127.0.0.1", free_port()), MockWebhook)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/hook"
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_payload_allowlist_is_exact():
    assert DA.validate_payload(PAYLOAD) == PAYLOAD
    for bad in ({**PAYLOAD, "chat_id": "x"}, {k: v for k, v in PAYLOAD.items() if k != "context"},
                {**PAYLOAD, "verified_by": "worker"}, {**PAYLOAD, "context": "x" * 241}):
        with pytest.raises(AKError):
            DA.validate_payload(bad)


def test_payload_rejects_host_material():
    with pytest.raises(AKError, match="host material"):
        DA.validate_payload({**PAYLOAD, "context": "C:\\Users\\Muse\\workspace\\state.txt"})


def test_webhook_adapter_receives_exact_payload(webhook):
    assert DA.WebhookAdapter(webhook).send(PAYLOAD)["status"] == 200
    assert RECEIVED == [PAYLOAD]


def test_muse_adapter_writes_outbox_and_can_fan_out(webhook, tmp_path):
    outbox = tmp_path / "bridge" / "muse-outbox.jsonl"
    result = DA.MuseAdapter(outbox, webhook).send(PAYLOAD)
    assert result["outbox"] == str(outbox)
    lines = outbox.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1 and json.loads(lines[0]) == PAYLOAD
    assert RECEIVED == [PAYLOAD]


def test_bridge_endpoint_dispatches_once(tmp_path, webhook):
    outbox = tmp_path / "muse-outbox.jsonl"
    server = ThreadingHTTPServer(("127.0.0.1", free_port()), DA.BridgeHandler)
    server.adapter_mode, server.outbox, server.webhook = "muse", outbox, webhook
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/call-manager"
        req = urllib.request.Request(url, data=json.dumps(PAYLOAD).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert json.loads(resp.read().decode("utf-8"))["ok"] is True
        assert len(outbox.read_text(encoding="utf-8").strip().splitlines()) == 1
        assert RECEIVED == [PAYLOAD]
        bad = urllib.request.Request(url, data=b'{"item_id":"x"}',
                                     headers={"Content-Type": "application/json"}, method="POST")
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(bad, timeout=5)
        assert e.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_bridge_refuses_public_bind():
    with pytest.raises(AKError, match="loopback"):
        DA.serve(bind="0.0.0.0", port=8766)
