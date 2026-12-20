# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S4.1 acceptance: versioned status --json with strict redaction."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from agentkit import owner_dashboard as OD, owner_status as OS
from agentkit.core import Ctx

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def seed_task(repo, tid, status, verdict=None, **extra):
    d = repo / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True, exist_ok=True)
    task = {
        "id": tid, "status": status, "verdict": verdict, "created": NOW.timestamp(),
        "checks": ["pytest -q"], "allow": ["src/"],
        "acceptance": {"baseline_must_fail": True},
        "goal": "sk-abcdef1234567890 fix this private prompt",
        "api_key": "sk-dont-export-me-123456",
        "env": {"OPENAI_API_KEY": "sk-env-secret-123456"},
        "prompt": "chat_1234567890abcdef goal_1234567890abcdef",
    }
    task.update(extra)
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")


def test_envelope_shape_verified_by_and_sorting(repo):
    seed_task(repo, "t1", "done", "pass")
    seed_task(repo, "t2", "paused")
    seed_task(repo, "t3", "running")
    env = OS.build(Ctx(root=repo, cwd=repo), now=NOW)
    assert env["schema_version"] == "status/v1"
    assert env["generated_at"] == "2026-12-20T12:00:00Z"
    assert [i["item_id"] for i in env["needs_you"]] == [i["item_id"] for i in OD.needs_you(env["needs_you"], now=NOW)]
    for key in ("needs_you", "workers", "queue", "landed"):
        assert all(i["verified_by"] in OD.VERIFIED_BY for i in env[key])
    assert all("staleness" in i and "age_sec" in i for i in env["needs_you"])
    assert set(env["infra"]) == {"version", "python"}


def test_secret_goal_env_and_host_ids_never_leave(repo):
    seed_task(repo, "t1", "done", "pass")
    blob = json.dumps(OS.build(Ctx(root=repo, cwd=repo), now=NOW), ensure_ascii=False)
    for needle in ("sk-abcdef1234567890", "sk-dont-export-me-123456", "sk-env-secret-123456",
                   "chat_1234567890abcdef", "goal_1234567890abcdef", "OPENAI_API_KEY", "fix this private prompt"):
        assert needle not in blob, needle


def test_cli_status_json_matches_builder(repo, ak):
    seed_task(repo, "t1", "done", "pass")
    r = ak("status", "--json")
    assert r["ok"], r
    data = r["data"]
    assert data["schema_version"] == "status/v1"
    assert "sk-dont-export-me-123456" not in json.dumps(data)
    assert data["needs_you"] == []  # done tasks live in landed only
    assert data["landed"][0]["item_id"] == "t1"
