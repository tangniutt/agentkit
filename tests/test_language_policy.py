# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-23: the task record keeps the user's goal verbatim beside an English summary.

The sabotage control is the load-bearing test: a summary must never replace, trim or
rewrite the original, in the stored record, in the pack goal zone or in any backend frame.
"""
import json
import sys
from pathlib import Path

import pytest

from agentkit import backends, pack
from agentkit.tasks import load as load_task
from agentkit.worker import SYSTEM
from conftest import git

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import TASK, seed  # noqa: E402

ZH = "修复 calc.py 里的 add()：减法改加法，跑 pytest。路径 `calc.py`，错误 E042 不要改文案。"
EN = "Fix add() in calc.py: replace subtraction with addition and run pytest."
CHECK = f"{sys.executable} -m pytest -q -p no:cacheprovider tests"


@pytest.fixture
def proj(tmp_path):
    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    return root, d


def _task(**extra):
    return {**TASK, **extra}


# ---------------------------------------------------------------- pure goal zone


def test_goal_zone_shows_the_original_verbatim_then_the_summary(proj):
    t = _task(goal=ZH, goal_original=ZH, goal_summary_en=EN)
    text = pack.goal_text(t)
    assert text.startswith(ZH)                       # byte-for-byte, first
    assert EN in text and text.index(ZH) < text.index(EN)
    meta = pack.goal_meta(t)
    assert meta["summary_missing"] is False
    assert meta["goal_original_sha256"] != meta["goal_summary_en_sha256"]


def test_sabotage_control_summary_never_replaces_the_original(proj):
    """If a summary silently stood in for the original this test would pass on a rewritten goal."""
    t = _task(goal=EN, goal_original=ZH, goal_summary_en=EN)   # `goal` already holds the summary
    text = pack.goal_text(t)
    assert ZH in text and text.count(ZH) == 1
    assert not text.startswith(EN)                               # no trimming, no normalization


def test_summary_missing_keeps_the_original_alone(proj):
    t = _task(goal=ZH, goal_original=ZH)
    assert pack.goal_text(t) == ZH
    assert pack.goal_meta(t)["summary_missing"] is True
    assert pack.goal_meta(t)["goal_summary_en_sha256"] is None


def test_records_without_goal_original_fall_back_to_the_goal(proj):
    assert pack.goal_text(_task(goal="fix it")) == "fix it"


# ---------------------------------------------------------------- manifest


def test_manifest_language_block_and_goal_hashes(proj):
    root, d = proj
    p = pack.build(root, {}, _task(goal=ZH, goal_original=ZH, goal_summary_en=EN), "codex", root, d)
    lang = p.manifest["language"]
    assert lang["chat"] == "auto" and lang["brief"] == "en" and lang["records"] == "en"
    assert lang["summary_missing"] is False
    assert lang["goal_original_sha256"] and lang["goal_summary_en_sha256"]
    p2 = pack.build(root, {}, _task(goal=ZH, goal_original=ZH), "codex", root, d)
    assert p2.manifest["language"]["summary_missing"] is True
    assert p2.manifest["language"]["goal_summary_en_sha256"] is None


def test_manifest_is_written_next_to_the_task(proj):
    root, d = proj
    p = pack.build(root, {}, _task(goal=ZH, goal_original=ZH, goal_summary_en=EN), "codex", root, d)
    path = pack.write_manifest(d, p.manifest)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["language"]["summary_missing"] is False


# ---------------------------------------------------------------- pack + frames


def test_pack_rules_zone_carries_the_language_directive(proj):
    root, d = proj
    p = pack.build(root, {}, _task(goal=ZH, goal_original=ZH, goal_summary_en=EN), "codex", root, d)
    assert "=== PROJECT RULES ===" in p.brief
    directive = pack.language_directive({})
    assert directive in p.brief
    assert "chat=auto" in p.brief and "brief=en" in p.brief and "records=en" in p.brief
    assert "never translate" in p.brief


def test_pack_disabled_stays_byte_identical_and_drops_the_directive(proj):
    root, d = proj
    off = {"pack": {"enabled": False}}
    a = pack.build(root, off, _task(goal=ZH, goal_original=ZH, goal_summary_en=EN), "codex", root, d)
    b = pack.build(root, off, _task(goal=ZH, goal_original=ZH, goal_summary_en=EN), "codex", root, d)
    assert a.brief == b.brief
    assert "=== LANGUAGE" not in a.brief and "chat=auto" not in a.brief
    assert a.brief == pack.legacy(root, off, _task(goal=ZH, goal_original=ZH, goal_summary_en=EN), "codex", root, d)[0]


def test_every_backend_frame_renders_original_and_summary(proj):
    from types import SimpleNamespace

    t = _task(goal=ZH, goal_original=ZH, goal_summary_en=EN)
    frames = {"builtin": SYSTEM.format(goal=pack.goal_text(t), checks="- run", allow="calc.py", brief="",
                                       style="")}
    for name, cls in (("codex", backends.CodexBackend), ("opencode", backends.OpenCodeBackend),
                      ("qoder", backends.QoderBackend), ("claude_code", backends.ClaudeCodeBackend),
                      ("cursor", backends.CursorBackend)):
        frames[name] = cls._prompt(SimpleNamespace(task=t, allow_bash=False), "", None)
    for name, prompt in frames.items():
        assert ZH in prompt, name
        assert EN in prompt, name
        assert prompt.index(ZH) < prompt.index(EN), name


# ---------------------------------------------------------------- task create end-to-end


@pytest.fixture
def project(repo, ak, fake):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (repo / ".gitignore").write_text("__pycache__/\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    ak.env["FAKE_KEY"] = "fk-" + "lang" + "5" * 20
    r = ak("model", "add", "fake", "--base-url", fake.url, "--key-env", "FAKE_KEY", "--price-in", "1",
           "--price-out", "2", "--context", "32000")
    assert r["ok"], r
    p = repo / ".agentkit" / "config.toml"
    p.write_text(p.read_text().rstrip("\n") + "\n\n[worker]\nbackoff_s = 0.05\n[sandbox]\nmode = \"policy\"\n")
    return repo


def test_task_create_stores_the_original_and_the_summary_verbatim(ak, project):
    r = ak("task", "create", ZH, "--goal-summary-en", EN, "--check", CHECK, "--allow", "calc.py")
    assert r["ok"], r
    assert r["data"]["language"] == {"summary": True, "summary_missing": False}
    tid = r["data"]["id"]
    t = load_task(project, tid)
    assert t["goal_original"] == ZH and t["goal"] == ZH
    assert t["goal_summary_en"] == EN
    status = ak("task", "status", tid)["data"]
    assert status["summary"] == "ok"


def test_task_create_without_a_summary_flags_it(ak, project):
    r = ak("task", "create", ZH, "--check", CHECK, "--allow", "calc.py")
    assert r["ok"] and r["data"]["language"]["summary_missing"] is True
    assert any("--goal-summary-en" in w for w in r["data"]["warnings"])
    t = load_task(project, r["data"]["id"])
    assert t["goal_summary_en"] == "" and t["goal_original"] == ZH


def test_task_create_keeps_the_summary_out_of_the_goal_field(ak, project):
    """The stored goal stays the user's own words; the summary only ever lives beside it."""
    r = ak("task", "create", ZH, "--goal-summary-en", EN, "--check", CHECK, "--allow", "calc.py")
    t = load_task(project, r["data"]["id"])
    assert EN not in t["goal"]
    assert t["goal"].count(ZH) == 1


def test_pack_of_a_created_task_shows_original_summary_and_directive(ak, project):
    r = ak("task", "create", ZH, "--goal-summary-en", EN, "--check", CHECK, "--allow", "calc.py")
    tid = r["data"]["id"]
    out = ak("pack", "--task", tid)
    assert out["ok"], out
    brief = out["data"]["brief"]
    goal = out["data"]["goal"]
    assert goal.startswith(ZH) and EN in goal and goal.index(ZH) < goal.index(EN)
    assert pack.language_directive({}) in brief
    assert "chat=auto" in brief and "records=en" in brief
    t = load_task(project, tid)
    assert t["goal_original"] == ZH and t["goal_summary_en"] == EN
    manifest_out = ak("pack", "--task", tid, "--manifest")["data"]["manifest"]
    assert manifest_out["language"]["summary_missing"] is False
    assert manifest_out["language"]["goal_original_sha256"]


def test_steer_and_answer_text_stays_verbatim_in_the_goal_zone():
    t = {"goal": ZH + "\nSTEER: 只改 calc.py，别动测试\nANSWER: 好", "goal_original": ZH, "goal_summary_en": EN}
    text = pack.goal_text(t)
    assert ZH in text and EN in text
    assert "STEER: 只改 calc.py，别动测试" in text and "ANSWER: 好" in text
    assert text.index(ZH) < text.index(EN) < text.index("STEER")


def test_goal_zone_without_goal_original_ignores_stale_goal_prefix():
    # records written before C-23 have goal only; no summary, nothing trimmed
    assert pack.goal_text({"goal": "fix add()"}) == "fix add()"
