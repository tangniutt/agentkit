# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S1.2 acceptance: needs-you ordering, stale sub-marks, exclusions."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agentkit import owner_dashboard as OD

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def item(iid, state, minutes, *, verified_by="gate", dispatchable=True):
    return {
        "item_id": iid,
        "state": state,
        "verified_by": verified_by,
        "observed_at": (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z"),
        "title": iid,
        "context": "contract fixture",
        "dispatchable": dispatchable,
    }


def fixture():
    return [
        item("owner-fresh", "awaiting_owner", 10),
        item("owner-old", "awaiting_owner", 25 * 60),
        item("manager-fresh", "awaiting_manager", 60),
        item("manager-old", "awaiting_manager", 4 * 60),
        item("stale-state", "stale", 200),
        item("done", "done", 30),
        item("running", "running", 5),
        item("chat-record", "awaiting_owner", 5, dispatchable=False),
    ]


def test_needs_you_rejects_running_and_undispatchable_chat():
    ids = [i["item_id"] for i in OD.needs_you(fixture(), now=NOW)]
    assert "running" not in ids
    assert "chat-record" not in ids


def test_needs_you_group_order_is_owner_manager_stale():
    ids = [i["item_id"] for i in OD.needs_you(fixture(), now=NOW)]
    groups = [
        {"owner-fresh", "owner-old"},
        {"manager-fresh", "manager-old"},
        {"stale-state"},
    ]
    cursor = 0
    for group in groups:
        segment = ids[cursor:cursor + len(group)]
        assert set(segment) == group, (group, ids)
        cursor += len(group)
    assert cursor == len(ids)


def test_stale_sub_marks_use_distinct_thresholds():
    marked = {i["item_id"]: i.get("stale_reason") for i in OD.needs_you(fixture(), now=NOW)}
    assert marked["owner-old"] == "owner_wait_over_24h"
    assert marked["manager-old"] == "active_over_3h"
    assert marked["stale-state"] == "stale_state"
    assert marked["owner-fresh"] is None
    assert marked["manager-fresh"] is None
    assert "done" not in marked  # done excluded from needs_you


def test_snapshot_envelope_carries_needs_you_in_the_same_order():
    snap = OD.build_snapshot(fixture(), now=NOW)
    assert [i["item_id"] for i in snap["needs_you"]] == [i["item_id"] for i in OD.needs_you(fixture(), now=NOW)]
    assert all(i["verified_by"] in OD.VERIFIED_BY for i in snap["needs_you"])
    assert all("stale_reason" in i for i in snap["items"])


def test_badge_tier_and_stale_reason_are_not_confused():
    # 50 minutes is 'aging' on the badge but is not yet a stale sub-mark.
    aged = OD.needs_you([item("mid", "awaiting_manager", 50)], now=NOW)[0]
    assert aged["staleness"] == "aging"
    assert aged["stale_reason"] is None


def test_needs_you_title_uses_role_line_with_id_fallback():
    with_role = item("t-role", "awaiting_owner", 10)
    with_role["role_line"] = "fix dashboard title"
    without_role = item("t-plain", "awaiting_manager", 10)
    items = {i["item_id"]: i for i in OD.needs_you([with_role, without_role], now=NOW)}
    assert items["t-role"]["role_line"] == "fix dashboard title"
    assert items["t-role"]["title"] == "fix dashboard title"
    assert items["t-plain"]["title"] == "t-plain"
    assert "goal" not in items["t-role"] and "prompt" not in items["t-role"]
