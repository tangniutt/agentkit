# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 P1: pack.py is the single funnel for worker context; [pack] enabled=false is 0.2.9 byte-for-byte."""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit import backends, memory, pack
from agentkit.core import Ctx
from agentkit.tokens import estimate

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import TASK, seed  # noqa: E402

SNAP = Path(__file__).parent / "fixtures" / "pack_legacy_brief.txt"
OFF = {"pack": {"enabled": False}}


@pytest.fixture
def proj(tmp_path):
    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    return root, d


def test_disabled_reproduces_0_2_9_byte_for_byte(proj):
    root, d = proj
    p = pack.build(root, OFF, dict(TASK), "codex", root, d)
    assert p.brief == SNAP.read_text(encoding="utf-8")
    assert p.resume is None and p.manifest["enabled"] is False
    assert pack.legacy(root, OFF, dict(TASK), "codex", root, d)[0] == p.brief


def test_enabled_is_deterministic_plain_text_and_dedups(proj):
    root, d = proj
    a = pack.build(root, {}, dict(TASK), "codex", root, d)
    b = pack.build(root, {}, dict(TASK), "codex", root, d)
    assert a.brief == b.brief and a.manifest == b.manifest
    assert not a.brief.lstrip().startswith("{")          # plain text, not JSON
    for mid in ("calc-notes", "test-command", "style"):   # each entry once, pack entries and pinned merged
        assert a.brief.count(f"({mid})") + a.brief.count(f"- {mid}:") == 1, mid
    assert "PROJECT RULES" in a.brief and "python -m pytest -q" in a.brief
    kept = [(k["zone"], k["id"]) for k in a.manifest["kept"]]
    assert ("memory", "calc-notes") in kept and ("memory", "test-command") in kept


def test_enabled_costs_no_more_than_legacy_on_the_seed(proj):
    root, d = proj
    p = pack.build(root, {}, dict(TASK), "codex", root, d)
    # C-23 adds one constant, mandatory language directive; everything else must still pay for itself
    directive = pack.language_directive({})
    assert directive in p.brief
    assert p.manifest["tokens"]["total"] - estimate(directive) <= p.manifest["tokens"]["legacy_brief"]


def _frames(task, brief, resume=None):
    from agentkit.worker import SYSTEM

    out = {"builtin": SYSTEM.format(goal=task["goal"], checks="\n".join(f"- {c}" for c in task["checks"]),
                                    allow=", ".join(task["allow"]), brief=brief, style="")}
    for name, cls in (("codex", backends.CodexBackend), ("opencode", backends.OpenCodeBackend),
                      ("qoder", backends.QoderBackend), ("claude_code", backends.ClaudeCodeBackend),
                      ("cursor", backends.CursorBackend)):
        out[name] = cls._prompt(SimpleNamespace(task=task, allow_bash=False), brief, resume)
    return out


def test_all_six_backends_carry_goal_checks_allow_and_the_packed_context(proj):
    root, d = proj
    task = dict(TASK)
    p = pack.build(root, {}, task, "codex", root, d)
    for name, prompt in _frames(task, p.brief).items():
        assert task["goal"] in prompt and "python -m pytest -q" in prompt and "calc.py" in prompt, name
        assert "add() had a sign bug once" in prompt, name


def _decision(root, mid, anchor, body):
    m = memory.add(Ctx(root=root, cwd=root), mid, body, "decisions", mid=mid)
    m["anchors"] = [{"path": anchor}]
    m.pop("masked", None)
    memory._write(Ctx(root=root, cwd=root), m)


def test_anchored_decision_is_forced_in_full_unanchored_only_ranked(proj):
    root, d = proj
    _decision(root, "no-float-money", "calc.py", "Rejected: float arithmetic for money. Use integers (cents).")
    _decision(root, "web-framework", "web/", "Rejected: Django. Hard constraint: stay on the stdlib http.server.")
    p = pack.build(root, {"pack": {"decisions_tokens": 10}}, dict(TASK), "codex", root, d)
    assert "Rejected: float arithmetic for money. Use integers (cents)." in p.brief
    row = next(k for k in p.manifest["kept"] if k["id"] == "no-float-money")
    assert row["must"] and row.get("over_budget")
    assert "Rejected: Django" not in p.brief                 # not touched by this task and over budget
    assert any(r["id"] == "web-framework" for r in p.manifest["dropped"])


def test_skill_sections_respect_budget_and_keep_must_sections(proj):
    root, d = proj
    (root / "guide.md").write_text(
        "# Guide\n\nintro text\n\n## MUST rules\n\nNever touch `vendor/`.\n\n"
        + "".join(f"## Topic {i}\n\n" + ("filler words about unrelated area " * 40) + "\n\n" for i in range(12))
        + "## Calc arithmetic\n\nadd() must return a + b for calc.py.\n")
    task = {**TASK, "mounts": [{"doc": "guide.md"}]}
    p = pack.build(root, {"pack": {"docs_tokens": 400}}, task, "codex", root, d)
    docs = [k for k in p.manifest["kept"] if k["zone"] == "docs"]
    assert sum(k["tokens"] for k in docs if not k["must"]) <= 400
    assert "Never touch `vendor/`." in p.brief                   # MUST section survives verbatim
    assert "add() must return a + b" in p.brief                  # the section relevant to the goal wins
    assert "sections not included" in p.brief
    assert p.manifest["mount_hashes"]["doc:guide.md"]


def test_resume_diff_goes_through_the_git_diff_filter(proj):
    root, d = proj
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n" + "".join(f"# line {i}\n" for i in range(400)))
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    task = {**TASK, "resumes": 1, "base": base}
    p = pack.build(root, {"pack": {"resume_tokens": 60}}, task, "codex", root, d)
    assert p.resume.startswith("Continue from the existing worktree")
    assert p.manifest["resume"]["source"] == "git diff" and estimate(p.resume) <= 60
    assert p.manifest["resume"].get("truncated") and f"git diff {base}" in p.resume
    legacy = pack.build(root, OFF, task, "codex", root, d)
    assert legacy.resume.endswith(legacy.resume[-50:]) and len(legacy.resume) <= 6000 + 120


def test_old_memory_files_without_new_fields_still_load_and_render(proj):
    root, d = proj
    p = pack.build(root, {}, dict(TASK), "builtin", root, d)
    # The old assertion required the full body of an unscored pinned entry. That let an
    # unranked filler spend memory-zone budget while weak-scored entries were demoted. The
    # entry is still rendered as an L0 pointer, so "dropped" does not mean invisible.
    assert "Small functions, type hints, no globals." not in p.brief
    assert "index:style" in {k["id"] for k in p.manifest["kept"] if k["zone"] == "memory"}
    assert any(r.get("reason") == "unscored" for r in p.manifest["dropped"])


def test_manifest_is_written_and_cli_shows_context(ak, repo):
    seed(repo)
    d = repo / ".agentkit" / "tasks" / "t1a2b3c"
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps({**TASK, "id": "t1a2b3c", "worktree": "."}))
    r = ak("pack", "--task", "t1a2b3c")
    assert r["ok"] and r["data"]["enabled"] and "PROJECT MEMORY" in r["data"]["brief"]
    raw = ak("pack", "--task", "t1a2b3c", "--raw")
    assert raw["ok"] and raw["data"]["brief"] == SNAP.read_text(encoding="utf-8")
    js = ak("pack", "--task", "t1a2b3c", "--manifest")
    assert js["data"]["manifest"]["version"] == 1
    bad = ak("pack", "--task", "nope")
    assert not bad["ok"] and bad["error"]["code"] == "AK-TASK-UNKNOWN"
    path = pack.write_manifest(d, js["data"]["manifest"])
    assert json.loads(path.read_text())["version"] == 1
