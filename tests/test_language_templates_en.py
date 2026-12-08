# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-23 rule 4: model-written record templates render in English.

The resume pack, the project pages and the curator prompt are text the tool
itself generates into the record (or feeds to the curator model). Their
framework/template text must be English; a regression to a Chinese template
would put CJK into every record the tool emits, whatever the user typed.

Only tool-generated text is asserted. User-typed text stays as typed
(rule 5a), so every fixture below feeds neutral English input and asserts on
the rendered result, never on an input echo.
"""
import json
import re

import pytest

from agentkit import curator, memory, resumepack, tasks
from agentkit.core import Ctx

# Ideographs, kana and hangul. Deliberately excludes CJK punctuation: the pin is
# "template text is English", so an ideograph anywhere is a regression.
CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯]")


def _cjk(text) -> str:
    return "".join(sorted(set(CJK.findall(str(text)))))


def assert_english(text, where: str) -> None:
    found = _cjk(text)
    assert not found, f"{where} contains CJK template text {found!r}:\n{str(text)[:600]}"


def test_cjk_detector_catches_a_chinese_template():
    """Guards the detector itself: if this regex stops matching, the pins are vacuous."""
    found = set(_cjk("RESUME PACK (当前步骤)"))
    assert found == {"当", "前", "步", "骤"}, found
    assert _cjk("- done: fix add()") == ""


# ---------------------------------------------------------------- resume pack


RESUME_STATE = {
    "files_changed": ["calc.py", "tests/test_calc.py"],
    "rounds": 3,
    "done_steps": ["fix add in calc.py"],
    "current_step": "fix mul in calc.py",
    "next_step": "run the tests",
    "blockers": ["run {'command': 'pytest'} -> 1 failed: AssertionError in test_mul"],
    "stopped_because": "token budget reached",
}


def test_resume_pack_render_is_english():
    text = resumepack.render(RESUME_STATE)
    assert text.startswith("RESUME PACK")
    for label in ("files changed so far", "done", "current step", "next step", "open blocker",
                  "stopped because", "Start with the current step"):
        assert label in text, label
    assert_english(text, "resumepack.render")


def test_resume_pack_render_is_english_with_minimal_state():
    assert_english(resumepack.render({"files_changed": [], "current_step": "edit calc.py"}),
                   "resumepack.render (minimal state)")


# ---------------------------------------------------------------- project pages


@pytest.fixture
def ctx(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "db.py").write_text("x = 1\n")
    return Ctx(root=tmp_path, cwd=tmp_path)


def _seed_pages(ctx):
    memory.add(ctx, "Storage decision",
               "Selected: sqlite3.\nRejected: SQLAlchemy (too heavy).\nHard constraint: stdlib only.",
               "decisions", kind="decision", anchors=["db.py"], mid="storage")
    memory.add(ctx, "Test command", "python -m pytest -q", "project-info", mid="tests")
    memory.add(ctx, "Layout", "The CLI lives in cli.py and dispatches to one module per command group.",
               "project-info", mid="layout")


def test_project_page_templates_are_english(ctx):
    _seed_pages(ctx)
    out = curator.propose_pages(ctx)
    doc = json.loads((ctx.root / out["proposal"]).read_text(encoding="utf-8"))
    pages = {p["id"]: p for p in doc["pages"]}
    assert set(pages) >= {"constraints", "rejected", "verification"}
    for pid, page in pages.items():
        assert page["body"].startswith(f"# {pid}\n"), pid
        assert_english(page["body"], f"project page {pid}")
    # the proposal note is tool-generated record text, not user input
    assert_english(doc["notes"], "project page proposal notes")


# ---------------------------------------------------------------- curator prompt


class _StubClient:
    """Records the exact messages handed to the curator model; returns an empty proposal."""

    def __init__(self):
        self.calls = []

    def chat(self, messages, timeout=None, max_tokens=None):
        self.calls.append(messages)
        return {"choices": [{"message": {"content": json.dumps({"actions": []})}}]}


def test_curator_system_prompt_is_english():
    assert "memory curator" in curator.SYSTEM_PROMPT
    assert "Output ONLY a JSON object" in curator.SYSTEM_PROMPT
    # rule 4 is stated to the model, not just assumed
    assert "Language (C-23 rule 4)" in curator.SYSTEM_PROMPT and "in English" in curator.SYSTEM_PROMPT
    assert_english(curator.SYSTEM_PROMPT, "curator.SYSTEM_PROMPT")


@pytest.fixture
def english_skills(tmp_path, monkeypatch):
    """Isolate the bundled-skill inventory from shipped asset content.

    The catalogue is embedded verbatim in the curator's evidence message; it is
    skill assets, not a template this module generates. One bundled skill ships a
    Chinese description, which would otherwise mask a real template regression.
    """
    d = tmp_path / "skills"
    for name, desc in (("acceptance", "Runs independent acceptance checks."),
                       ("dispatch-routing", "Picks one supplier per worker dispatch.")):
        (d / name).mkdir(parents=True)
        (d / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n")
    monkeypatch.setattr(curator, "SKILLS_DIR", d)
    return d


def test_curator_messages_to_the_model_are_english(ctx, english_skills):
    _seed_pages(ctx)
    tasks.save(ctx.root, {"id": "tabcdef", "type": "bugfix", "model": "fake", "status": "done",
                          "goal": "Fix add() in calc.py", "goal_original": "Fix add() in calc.py",
                          "goal_summary_en": "Fix add() in calc.py: replace subtraction with addition.",
                          "rounds": 2, "tokens": 1234})
    stub = _StubClient()
    curator.propose(ctx, task_id="tabcdef", client=stub)
    assert stub.calls, "the curator client was never called"
    for messages in stub.calls:
        assert [m["role"] for m in messages] == ["system", "user"]
        assert_english(messages[0]["content"], "curator system message")
        assert_english(messages[1]["content"], "curator evidence message")
