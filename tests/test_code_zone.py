# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Task-ranked code zone: opt-in, evidence.rank ordering, no default-output drift."""
import subprocess

from pack_seed import TASK, seed

from agentkit import evidence, pack
from agentkit.core import Ctx


def _build(root, cfg, task=None):
    d = root / ".agentkit" / "tasks" / "tcode"
    d.mkdir(parents=True, exist_ok=True)
    return pack.build(root, cfg, dict(task or TASK), "codex", root, d)


def test_code_zone_is_off_by_default_and_default_manifest_is_unchanged(tmp_path):
    root = seed(tmp_path / "r")
    p = _build(root, {})
    assert "code" not in p.manifest["budget"]
    assert "code" not in p.manifest["tokens"]["by_zone"]
    assert "code_zone" not in p.manifest
    assert "TASK-RANKED CODE" not in p.brief
    assert not [r for r in p.manifest["kept"] if r["zone"] == "code"]


def test_code_zone_uses_evidence_rank_and_respects_top_k(tmp_path):
    root = seed(tmp_path / "r")
    (root / "target.py").write_text("def merge_config_value(a, b):\n    return {**a, **b}\n")
    (root / "decoy.py").write_text("def unrelated_helper():\n    return 1\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    cfg = {"pack": {"code_tokens": 300, "code_top_k": 2}}
    task = dict(TASK, goal="fix merge_config_value in target.py")
    p = _build(root, cfg, task)
    assert "TASK-RANKED CODE" in p.brief
    assert p.manifest["budget"]["code"] == 300
    assert p.manifest["tokens"]["by_zone"]["code"] > 0
    info = p.manifest["code_zone"]
    assert info["indexed"] >= 3 and info["ranked"] >= 3 and info["top_k"] == 2
    rows = [r for r in p.manifest["kept"] if r["zone"] == "code"]
    assert len(rows) == 2
    assert all(r["level"] == "L2" and not r["must"] for r in rows)
    assert all(isinstance(r.get("score"), (int, float)) for r in rows)
    assert "target.py" in p.brief


def test_rank_with_scores_matches_rank_and_keeps_real_rrf_values(tmp_path):
    root = seed(tmp_path / "r")
    chunks = evidence.index(Ctx(root=root, cwd=root))
    ranked = evidence.rank_with_scores("fix add() in calc.py", chunks)
    assert ranked
    assert [i for i, _ in ranked] == evidence.rank("fix add() in calc.py", chunks)
    assert all(score > 0 for _, score in ranked)
    assert [score for _, score in ranked] == sorted((s for _, s in ranked), reverse=True)


def test_zero_budget_disables_zone_even_with_top_k(tmp_path):
    root = seed(tmp_path / "r")
    p = _build(root, {"pack": {"code_tokens": 0, "code_top_k": 3}})
    assert "code" not in p.manifest["budget"]
    assert "code_zone" not in p.manifest
    assert "TASK-RANKED CODE" not in p.brief


def test_code_zone_dedup_against_project_content_has_no_must_rows(tmp_path):
    root = seed(tmp_path / "r")
    p = _build(root, {"pack": {"code_tokens": 500}})
    code_rows = [r for r in p.manifest["kept"] if r["zone"] == "code"]
    assert code_rows and not any(r["must"] or r.get("over_budget") for r in code_rows)
