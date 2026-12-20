# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Host-side adapters for the owner dashboard's fixed call-manager payload.

The static site never knows a host path, chat ID or goal ID.  It posts four
fields; this module validates them and dispatches to a Muse bridge outbox, a
webhook, or both.  Binding defaults to loopback so a self-hosted dashboard is
never accidentally exposed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import owner_dashboard as OD
from .core import AKError

PAYLOAD_KEYS = ("item_id", "verified_by", "age_sec", "context")
MAX_CONTEXT = 240


def validate_payload(raw: Any) -> dict:
    """Accept only the fixed payload; reject host material instead of scrubbing it."""
    if not isinstance(raw, dict) or set(raw) != set(PAYLOAD_KEYS):
        raise AKError("call-manager payload has unexpected fields", str(sorted(raw))[:160] if isinstance(raw, dict) else type(raw).__name__,
                      f"send exactly {', '.join(PAYLOAD_KEYS)}", code="AK-DASHBOARD")
    item_id = str(raw["item_id"] or "").strip()
    verified_by = str(raw["verified_by"] or "").strip()
    if not item_id:
        raise AKError("call-manager payload has no item_id", "", "send the snapshot item_id", code="AK-DASHBOARD")
    if verified_by not in OD.VERIFIED_BY:
        raise AKError("call-manager payload has no valid verified_by", verified_by,
                      f"use one of {', '.join(OD.VERIFIED_BY)}", code="AK-DASHBOARD")
    try:
        age = int(raw["age_sec"])
    except (TypeError, ValueError) as e:
        raise AKError("call-manager payload age_sec is not an integer", repr(raw["age_sec"])[:80],
                      "send the snapshot age_sec", code="AK-DASHBOARD") from e
    context = str(raw["context"] or "")
    if len(context) > MAX_CONTEXT:
        raise AKError("call-manager payload context is too long", f"{len(context)} chars",
                      f"cap context at {MAX_CONTEXT} chars", code="AK-DASHBOARD")
    payload = {"item_id": item_id, "verified_by": verified_by, "age_sec": max(0, age), "context": context}
    if OD.sanitize(payload) != payload:
        raise AKError("call-manager payload contains host material", item_id,
                      "send only allowlisted snapshot fields", code="AK-DASHBOARD")
    return payload


class WebhookAdapter:
    """POST the fixed payload to any host-provided webhook."""

    def __init__(self, url: str):
        if not str(url).startswith(("http://", "https://")):
            raise AKError("webhook URL must be absolute http(s)", str(url)[:120], "configure an adapter URL", code="AK-DASHBOARD")
        self.url = str(url)

    def send(self, payload: dict) -> dict:
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return {"status": int(resp.status)}


class OutboxAdapter:
    """Append the fixed payload to a host bridge outbox (one line per delivery)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def send(self, payload: dict) -> dict:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        return {"outbox": str(self.path)}


class MuseAdapter:
    """Muse main-chat bridge: record one delivery, optionally fan out to webhook."""

    def __init__(self, outbox: str | Path, webhook: str | None = None):
        self.outbox = OutboxAdapter(outbox)
        self.webhook = WebhookAdapter(webhook) if webhook else None

    def send(self, payload: dict) -> dict:
        result = self.outbox.send(payload)
        if self.webhook:
            result["webhook"] = self.webhook.send(payload)
        return result


def dispatch(mode: str, payload: dict, *, outbox: str | Path | None = None, webhook: str | None = None) -> dict:
    clean = validate_payload(payload)
    if mode == "webhook":
        if not webhook:
            raise AKError("webhook adapter has no URL", "", "pass --webhook", code="AK-DASHBOARD")
        return WebhookAdapter(webhook).send(clean)
    if mode == "outbox":
        if not outbox:
            raise AKError("outbox adapter has no path", "", "pass --outbox", code="AK-DASHBOARD")
        return OutboxAdapter(outbox).send(clean)
    if mode == "muse":
        if not outbox:
            raise AKError("muse adapter has no outbox", "", "pass --outbox", code="AK-DASHBOARD")
        return MuseAdapter(outbox, webhook).send(clean)
    raise AKError("unknown call-manager adapter", mode, "use muse, webhook or outbox", code="AK-DASHBOARD")


class BridgeHandler(BaseHTTPRequestHandler):
    """Loopback HTTP endpoint used by the static site's adapter buttons."""

    def do_POST(self):  # noqa: N802 - stdlib naming
        if self.path.split("?", 1)[0] != "/call-manager":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
            raw = json.loads(self.rfile.read(length).decode("utf-8"))
            result = dispatch(self.server.adapter_mode, raw, outbox=self.server.outbox, webhook=self.server.webhook)
            body = json.dumps({"ok": True, "result": result}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (AKError, ValueError) as e:
            body = json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False).encode("utf-8")
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def do_OPTIONS(self):  # noqa: N802 - stdlib naming
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def log_message(self, *args):
        pass


def serve(*, bind: str = "127.0.0.1", port: int = 8766, mode: str = "muse",
          outbox: str | Path | None = None, webhook: str | None = None) -> None:
    if bind not in ("127.0.0.1", "::1", "localhost"):
        raise AKError("call-manager bridge must bind loopback", bind, "use 127.0.0.1 or Tailscale + Basic Auth", code="AK-DASHBOARD")
    server = ThreadingHTTPServer((bind, port), BridgeHandler)
    server.adapter_mode, server.outbox, server.webhook = mode, outbox, webhook
    try:
        server.serve_forever()
    finally:
        server.server_close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentkit-dashboard-adapter", description="call-manager adapter bridge")
    p.add_argument("--serve", action="store_true", help="run a loopback HTTP bridge")
    p.add_argument("--mode", choices=("muse", "webhook", "outbox"), default="muse")
    p.add_argument("--payload", help="JSON payload file for one-shot dispatch")
    p.add_argument("--outbox", help="Muse/outbox delivery file")
    p.add_argument("--webhook", help="absolute http(s) webhook URL")
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8766)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.serve:
        serve(bind=args.bind, port=args.port, mode=args.mode, outbox=args.outbox, webhook=args.webhook)
        return 0
    if not args.payload:
        raise AKError("one-shot dispatch needs --payload", "", "or pass --serve", code="AK-DASHBOARD")
    raw = json.loads(Path(args.payload).read_text(encoding="utf-8"))
    result = dispatch(args.mode, raw, outbox=args.outbox, webhook=args.webhook)
    print(json.dumps({"ok": True, "result": result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
