# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-27: must-heading recognition vocabulary + dropped-section index lines.

Evidence: real task te44129 (pack.json, 2026-12-15). AGENTS.md section "## 硬规矩" (229 tok)
was dropped for budget because ``_MUST_HEAD`` did not know the word 硬规矩, while a weaker
section was kept degraded. ``_fill`` already implements must-first fill and L2->L0 degradation;
only the heading vocabulary and the dropped-item index line were missing.

These tests pin, per term, that the explicit synonym set recognises a binding heading -- no
fuzzy/ML matching -- and reproduce the te44129 shape end to end: 硬规矩 kept whole, must=True,
and a section dropped for budget still visible as a one-line L0 index entry in its zone.
"""
import sys
from pathlib import Path

import pytest

from agentkit import pack

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import TASK, seed  # noqa: E402

# The explicit synonym set this slice adds (hard rules are recognised by heading alone).
NEW_CN_TERMS = ["硬规矩", "规矩", "铁律", "红线", "底线", "纪律", "准则"]
NEW_EN_TERMS = ["Hard rules", "Policy", "Mandatory", "Non-negotiable", "Red lines", "Ground rules"]
OLD_TERMS = ["必须", "约束", "规则", "硬规则", "禁止", "Rules", "Constraints", "Never", "Always"]
NON_MUST_TERMS = ["Overview", "Style notes", "出错时怎么定位", "背景"]


@pytest.fixture
def proj(tmp_path):
    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    return root, d


def _section_items(heading: str) -> list:
    text = f"## {heading}\n\nbody line about calc.py\n"
    return pack._section_items("project", "AGENTS.md", text, "fix add() in calc.py")


@pytest.mark.parametrize("term", OLD_TERMS + NEW_CN_TERMS)
def test_chinese_must_headings_are_recognised(term):
    items = _section_items(term)
    assert items and items[0].must is True, term


@pytest.mark.parametrize("term", OLD_TERMS + NEW_EN_TERMS)
def test_english_must_headings_are_recognised(term):
    items = _section_items(f"{term} for this repo")
    assert items and items[0].must is True, term


@pytest.mark.parametrize("term", NON_MUST_TERMS)
def test_plain_headings_are_not_must(term):
    items = _section_items(term)
    assert items and items[0].must is False, term


def test_must_heading_set_is_explicit_not_fuzzy():
    """A small explicit synonym set: every accepted term is listed, no substring surprises."""
    for term in NEW_CN_TERMS + ["硬规则", "必须"]:
        assert pack._MUST_HEAD.search(term), term
    for term in NEW_EN_TERMS:
        assert pack._MUST_HEAD.search(term), term
    # A near-miss must not match: the vocabulary is terms, not fuzzy similarity.
    for term in ("规", "矩", "policyholder", "police"):
        assert not pack._MUST_HEAD.search(term), term


# ---------------------------------------------------------------- te44129 regression

HARD_HEAD = "硬规矩"
HARD_LINES = [f"- 规矩{i}：先读文件再动手，不改别人负责的模块，提交前必须跑全部检查。" for i in range(1, 7)]
LOST_HEAD = "出错时怎么定位"
LOST_LINES = [f"- 定位步骤{i}：先看日志里的错误码和运行 ID，再按组件和步骤排查，最后用 resume 续跑。" for i in range(1, 6)]


def _te44129_agents_md() -> str:
    return ("# AGENTS.md — 给接手本项目的 AI Agent\n\n先读这个文件，再动手。\n\n"
            f"## {HARD_HEAD}\n\n" + "\n".join(HARD_LINES) + "\n\n"
            f"## {LOST_HEAD}\n\n" + "\n".join(LOST_LINES) + "\n")


def test_te44129_shape_keeps_hard_rules_whole_and_indexes_the_dropped_section(proj):
    root, d = proj
    (root / "AGENTS.md").write_text(_te44129_agents_md(), encoding="utf-8")
    p = pack.build(root, {"pack": {"project_tokens": 300}}, dict(TASK), "codex", root, d)

    rows = p.manifest["kept"]
    hard = next(k for k in rows if HARD_HEAD in k["id"])
    assert hard["must"] is True and hard["level"] == "L2", hard
    # Kept WHOLE: even the last line of the binding section reaches the brief.
    assert HARD_LINES[-1] in p.brief

    # The weaker section does not fit the zone budget; it is dropped, not silently gone.
    assert any(r["id"].endswith(LOST_HEAD) and r["reason"] == "budget" for r in p.manifest["dropped"])
    assert LOST_LINES[-1] not in p.brief                        # body dropped for budget
    index = next(k for k in rows if k["level"] == "index" and LOST_HEAD in k["id"])
    assert index["must"] is True                                 # the index line itself is never dropped
    assert LOST_HEAD in p.brief and "AGENTS.md" in p.brief       # heading + source label reach the model


def test_index_lines_are_bounded_by_a_small_reserved_allowance(proj):
    """Many dropped sections do not turn the index into a second copy of the document."""
    root, d = proj
    body = "".join(f"## 附录{i}\n\n" + ("无关内容说明" * 30) + "\n\n" for i in range(20))
    (root / "AGENTS.md").write_text(f"# Rules\n\nRun tests.\n\n## {HARD_HEAD}\n\n" + "\n".join(HARD_LINES) + "\n\n" + body,
                                    encoding="utf-8")
    p = pack.build(root, {"pack": {"project_tokens": 300}}, dict(TASK), "codex", root, d)
    index_rows = [k for k in p.manifest["kept"] if k["level"] == "index"]
    assert index_rows, "at least one dropped section must be indexed"
    assert sum(k["tokens"] for k in index_rows) <= pack.INDEX_ALLOWANCE


def test_must_sections_never_become_index_lines(proj):
    """A binding section is kept whole; only budget-dropped filler gets an index line."""
    root, d = proj
    (root / "AGENTS.md").write_text(_te44129_agents_md(), encoding="utf-8")
    p = pack.build(root, {"pack": {"project_tokens": 300}}, dict(TASK), "codex", root, d)
    assert not any(HARD_HEAD in k["id"] for k in p.manifest["kept"] if k["level"] == "index")
    assert not any(HARD_HEAD in r["id"] for r in p.manifest["dropped"])


def test_index_lines_stay_out_of_the_must_inject_rollup(proj):
    """The roll-up answers "did every hard constraint arrive?"; a pointer binds nothing."""
    root, d = proj
    (root / "AGENTS.md").write_text(_te44129_agents_md(), encoding="utf-8")
    p = pack.build(root, {"pack": {"project_tokens": 300}}, dict(TASK), "codex", root, d)
    rollup = p.manifest["must_inject"]
    assert any(HARD_HEAD in i for i in rollup["items"])
    assert not any(i.endswith("!index") or LOST_HEAD in i for i in rollup["items"])
    # and the roll-up still agrees with `kept` on what it does count
    assert rollup["tokens"] == sum(k["tokens"] for k in p.manifest["kept"]
                                   if k["must"] and k["level"] != "index")
