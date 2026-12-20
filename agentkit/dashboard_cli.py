# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""CLI for writing the portable owner-dashboard snapshot from generic patrol input."""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from .core import AKError
from .owner_dashboard import build_snapshot, parse_time, write_snapshot


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentkit-dashboard-snapshot", description="write a host-neutral dashboard snapshot")
    p.add_argument("--input", required=True, help="JSON file with an items list (or a bare list)")
    p.add_argument("--output", required=True, help="destination snapshot JSON, atomically replaced")
    p.add_argument("--source", default="patrol", help="producer label, never a host path")
    p.add_argument("--now", help="ISO-8601 clock for reproducible fixtures")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
    items = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise AKError("dashboard input needs an items list", type(items).__name__, "pass {\"items\": [...]}", code="AK-DASHBOARD")
    now = parse_time(args.now) if args.now else None
    snapshot = build_snapshot(items, now=now, source=args.source)
    write_snapshot(args.output, snapshot)
    print(json.dumps({"ok": True, "output": str(args.output), "items": len(items)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
