# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S1.1 acceptance: portable, host-neutral, verified, atomic dashboard snapshot."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from agentkit import dashboard_cli, owner_dashboard as OD
from agentkit.core import AKError

NOW = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)


def item(iid="slice-1", state="awaiting_owner", verified_by="gate", minutes=10, **extra):
    data = {
        "item_id": iid,
        "state": state,
        "verified_by": verified_by,
        "observed_at": (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z"),
        "title": "fix merge_config_value",
        "context": "tests/test_pack_unit.py is red",
    }
    data.update(extra)
    return data


def test_snapshot_is_json_with_schema_and_verified_by():
    snap = OD.build_snapshot([item(), item("slice-2", "done", "receipt")], now=NOW)
    parsed = json.loads(OD.snapshot_bytes(snap).decode("utf-8"))
    assert parsed["schema_version"] == OD.SCHEMA_VERSION
    assert parsed["generated_at"] == "2026-12-20T00:00:00Z"
    assert len(parsed["items"]) == 2
    assert all(i["verified_by"] in OD.VERIFIED_BY for i in parsed["items"])
    assert all(i["item_id"] and i["observed_at"] for i in parsed["items"])
    OD.assert_host_neutral(parsed)


def test_fake_secrets_and_host_identifiers_never_leave_the_writer():
    snap = OD.build_snapshot([item(
        api_key="sk-abcdef1234567890",
        authorization="Bearer token-should-never-appear",
        chat_id="chat_1234567890abcdef",
        goal_id="goal_1234567890abcdef",
        space_id="space_muse_only",
        private_path="C:\\Users\\Muse\\workspace\\agentkit\\hidden_files\\state.txt",
        extra_host_field="/home/mira/.config/secret.env",
        context="patrol saw ghp_abcdefghijklmnopqrstuvwxyz0123456789 and https://u:p@host.example/x",
    )], now=NOW)
    blob = OD.snapshot_bytes(snap).decode("utf-8")
    for needle in ("sk-abcdef1234567890", "token-should-never-appear", "chat_1234567890abcdef",
                   "goal_1234567890abcdef", "space_muse_only", "C:\\\\Users\\\\Muse",
                   "/home/mira", "ghp_abcdefghijklmnopqrstuvwxyz0123456789", "u:p@host.example"):
        assert needle not in blob, needle
    OD.assert_host_neutral(snap)
    copied = snap["items"][0]
    assert set(copied) <= set(OD._ITEM_FIELDS)


def test_write_snapshot_is_atomic_and_leaves_no_temp_file(tmp_path):
    target = tmp_path / "dashboard-snapshot.json"
    target.write_text("old", encoding="utf-8")
    OD.write_snapshot(target, OD.build_snapshot([item()], now=NOW))
    assert json.loads(target.read_text(encoding="utf-8"))["schema_version"] == OD.SCHEMA_VERSION
    assert not list(tmp_path.glob(".agentkit-*.tmp"))


@pytest.mark.parametrize("bad", ["", "human", "worker", "live"])
def test_verified_by_fails_closed(bad):
    with pytest.raises(AKError, match="verified_by"):
        OD.build_snapshot([item(verified_by=bad)], now=NOW)


def test_missing_item_id_and_unknown_state_fail_closed():
    with pytest.raises(AKError, match="item_id"):
        OD.build_snapshot([item(item_id="")], now=NOW)
    with pytest.raises(AKError, match="state"):
        OD.build_snapshot([item(state="running-now")], now=NOW)


def test_age_and_badge_tiers_are_explicit():
    snap = OD.build_snapshot([item("fresh", minutes=10), item("aging", minutes=50), item("stale", minutes=180)], now=NOW)
    tiers = {i["item_id"]: i["staleness"] for i in snap["items"]}
    ages = {i["item_id"]: i["age_sec"] for i in snap["items"]}
    assert tiers == {"fresh": "fresh", "aging": "aging", "stale": "stale"}
    assert ages == {"fresh": 600, "aging": 3000, "stale": 10800}


def test_cli_writes_snapshot_from_generic_input(tmp_path, capsys):
    src = tmp_path / "patrol.json"
    src.write_text(json.dumps({"items": [item(api_key="sk-dont-export-me")]}), encoding="utf-8")
    out = tmp_path / "dashboard" / "dashboard-snapshot.json"
    rc = dashboard_cli.main(["--input", str(src), "--output", str(out), "--now", NOW.isoformat(), "--source", "patrol"])
    assert rc == 0
    assert "sk-dont-export-me" not in out.read_text(encoding="utf-8")
    loaded = OD.load_snapshot(out)
    assert len(loaded["items"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_load_rejects_unknown_schema(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema_version": "other"}), encoding="utf-8")
    with pytest.raises(AKError, match="schema"):
        OD.load_snapshot(bad)
