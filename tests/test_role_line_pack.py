# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""S3.2 acceptance: manager role line renders in the pack header, outside budgets."""
from __future__ import annotations

from pack_seed import TASK, seed

from agentkit import pack, role_line as RL

ROLE = "修复：calc.py 加法"


def _build(root, cfg, task=None):
    d = root / ".agentkit" / "tasks" / "trole"
    d.mkdir(parents=True, exist_ok=True)
    return pack.build(root, cfg, dict(task or TASK), "codex", root, d)


def _zero_cfg():
    return {"pack": {f"{z}_tokens": 0 for z in pack.ZONES}}


def test_role_line_is_in_the_header_with_zero_zone_budget(tmp_path):
    root = seed(tmp_path / "r")
    contract = {"checks": TASK.get("checks") or [], "allow": TASK.get("allow") or [], "baseline_must_fail": True}
    task = dict(TASK, **RL.freeze(ROLE, contract))
    p = _build(root, _zero_cfg(), task)
    assert p.brief.startswith("=== ROLE (manager-set) ===\n" + ROLE)
    assert p.manifest["role_line"] == {"text": ROLE, "verified_by": "manager"}
    baseline = _build(root, _zero_cfg(), TASK)
    assert p.manifest["tokens"]["by_zone"] == baseline.manifest["tokens"]["by_zone"]
    assert not [r for r in p.manifest["kept"] if r.get("zone") == "role"]


def test_no_role_line_leaves_default_pack_unchanged(tmp_path):
    root = seed(tmp_path / "r")
    plain = _build(root, {})
    zero = _build(root, _zero_cfg())
    assert "ROLE (manager-set)" not in plain.brief
    assert "ROLE (manager-set)" not in zero.brief
    assert "role_line" not in plain.manifest and "role_line" not in zero.manifest
