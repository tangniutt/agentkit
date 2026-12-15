# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Scheduler output for direct-mode sessions (context half; owner idea 2026-12-10).

A direct claude-gw session opens from the SAME pack a dispatched task of the same inputs gets:
``dispatch.prepare_single`` (explore rule -> fresh pre-read -> one ``prepare_dispatch`` seam) and
``pack.build`` (files-first line, tools zone, arbiter, stable zones first), rendered as an
opening context with a manifest and a labelled token estimate.

This file is the inventory. It fails on the pristine 0.3.9 tree (``agentkit.direct`` does not
exist), on a second pack-assembly path beside ``pack.build``/``prepare_single``, and on
non-deterministic output. The equality tests build a REAL dispatched task through
``tasks.create`` and compare the two packs for the same inputs.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agentkit import direct, dispatch as D, pack, tasks
from agentkit.config import load_config
from agentkit.core import Ctx
from agentkit.tokens import estimate
from conftest import git

SOURCE = Path(__file__).resolve().parent.parent / "agentkit"


@pytest.fixture(autouse=True)
def _no_dispatch(monkeypatch):
    monkeypatch.setattr(tasks, "schedule", lambda root: None)


def _repo(repo):
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "other.py").write_text("def helper(x):\n    return x\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# Rules\n\nRun `pytest -q` before finishing.\n\n## Style\n\nSmall functions.\n",
                                    encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n\n'
        '[sandbox]\nmode = "policy"\n', encoding="utf-8")
    return repo


def _dispatch(repo, *argv):
    from agentkit.cli import build_parser

    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    args = build_parser().parse_args(["task", "create", *argv])
    out = tasks.create(ctx, args)
    return ctx, tasks.load(repo, out["id"]), out["id"]


# ---------------------------------------------------------------- pristine-tree inventory


def test_direct_pack_module_exists_and_is_wired_into_the_cli():
    """0.3.9 has no agentkit/direct.py and no `pack --goal`: both must be present."""
    assert (SOURCE / "direct.py").is_file()
    from agentkit.cli import build_parser

    a = build_parser().parse_args(["pack", "--goal", "fix add()", "--path", "calc.py"])
    assert a.goal == "fix add()" and a.path == ["calc.py"]
    src = (SOURCE / "pack.py").read_text(encoding="utf-8")
    assert "direct.build(" in src, "cmd_pack never routes to the direct-session pack"


def test_no_second_pack_assembly_outside_pack_and_dispatch():
    """The direct line reuses prepare_single/pack.build; a private renderer fails here."""
    import ast

    src = (SOURCE / "direct.py").read_text(encoding="utf-8")
    assert "prepare_single(" in src, "the direct pack bypassed the one dispatch pipeline"
    assert "pack.build(" in src, "the direct pack bypassed the one pack builder"
    tree = ast.parse(src)
    # the module's own code may not reach for evidence/arbiter/zone machinery; only the frame
    imported = {alias.name.split(".")[-1] for node in ast.walk(tree)
                if isinstance(node, (ast.Import, ast.ImportFrom))
                for alias in node.names}
    for name in ("evidence", "arbiter", "scratchpad", "resumepack", "snapshot"):
        assert name not in imported, f"direct.py imports {name}: it must not assemble a pack itself"
    called = {node.func.id for node in ast.walk(tree)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    called |= {node.func.attr for node in ast.walk(tree)
               if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
    # `render` is this module's own FRAME renderer (headings around pack.build's text), never an
    # evidence/scratchpad renderer -- those modules may not even be imported here.
    for name in ("join_blocks", "arbitrate", "select_tools", "_fill", "bm25_scores"):
        assert name not in called, f"direct.py calls {name}: a second assembly path"
    # and the dispatch seam itself still has exactly its one prepare_dispatch definition
    dump = {p.stem: p.read_text(encoding="utf-8") for p in SOURCE.glob("*.py")}
    assert [m for m, text in dump.items() if m != "dispatch" and "def prepare_dispatch(" in text] == []
    assert [m for m, text in dump.items() if m != "pack" and "def build(root" in text and "brief_txt" in text] == []


# ---------------------------------------------------------------- the pack itself


def test_direct_pack_renders_from_the_scheduler_and_is_deterministic(repo):
    root = _repo(repo)
    cfg = load_config(root)
    a = direct.build(root, cfg, goal="fix add in calc.py", declared_paths=["calc.py"],
                     checks=["pytest -q"])
    b = direct.build(root, cfg, goal="fix add in calc.py", declared_paths=["calc.py"],
                     checks=["pytest -q"])
    assert a["text"] == b["text"] and a["manifest"] == b["manifest"], "direct pack is not deterministic"
    assert a["brief"] == b["brief"] and a["resume"] == b["resume"]
    # the frame, then the stable brief, then the volatile resume zone last
    assert a["text"].startswith(direct.HEADER)
    assert "GOAL:\nfix add in calc.py" in a["text"] and "- pytest -q" in a["text"]
    assert "DECLARED PATHS: calc.py" in a["text"]
    assert direct.BRIEF_LABEL in a["text"] and direct.RESUME_LABEL not in a["text"]
    # must-inject stays out of the volatile zone: the brief carries the rules, the resume does not
    assert "PROJECT RULES" in a["text"] and a["resume"] == ""
    # the estimate is labelled, and the manifest is the pack builder's own
    assert a["tokens"]["estimate_method"] == D.ESTIMATE_METHOD
    assert a["tokens"]["total"] == estimate(a["text"])
    assert a["estimate"]["method"] == D.ESTIMATE_METHOD
    assert a["manifest"]["version"] == pack.VERSION and a["manifest"]["kept"]
    # no task record, no task dir: a direct pack creates nothing beside the memory store's index
    assert not (root / ".agentkit" / "direct").exists()
    assert not (root / ".agentkit" / "tasks").exists()
    # the pre-read path (no pinned paths) is deterministic too: same repo -> byte-identical pack
    c = direct.build(root, cfg, goal="fix add in calc.py")
    e = direct.build(root, cfg, goal="fix add in calc.py")
    assert c["text"] == e["text"] and c["manifest"] == e["manifest"]
    assert "EVIDENCE PACK" in c["resume"]


def test_one_to_three_pinned_paths_skip_the_explore_pre_read_and_land_nothing_in_resume(repo):
    root = _repo(repo)
    out = direct.build(root, load_config(root), goal="fix add", declared_paths=["calc.py"])
    assert out["explore"] == {"triggered": False, "why": "", "findings": 0}
    assert out["resume"] == "" and out["stale"] == []


def test_no_pinned_paths_trigger_the_explore_pre_read_into_the_resume_zone(repo):
    """needs_explore true -> the local pre-read is stamped and admitted by the same seam."""
    root = _repo(repo)
    out = direct.build(root, load_config(root), goal="fix add", declared_paths=[])
    assert out["explore"]["triggered"] is True and out["explore"]["findings"] > 0
    assert "EVIDENCE PACK" in out["resume"] and "EVIDENCE PACK" not in out["brief"]
    assert "EVIDENCE PACK" in out["text"].split(direct.RESUME_LABEL, 1)[1]
    assert out["manifest"]["resume"]["dispatch_context"] > 0


def test_a_stale_pack_is_refused_and_recorded_by_the_direct_line(repo):
    root = _repo(repo)
    from agentkit import evidence as E

    p = E.make_pack(root, "ex", [{"file": "calc.py", "line": 2, "claim": "add() returns a - b"}])
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    assert E.is_stale(p, root)[0] is True
    prepared = D.prepare_single(root, load_config(root), goal="fix add", declared_paths=("calc.py",),
                                evidence_packs=[p])
    assert prepared["pack"]["evidence"] == [] and prepared["stale"]


# ---------------------------------------------------------------- same inputs -> same pack


def test_a_direct_pack_and_a_dispatched_task_get_the_same_must_content(repo):
    """The proof the brief asks for: build a real task through tasks.create and compare the
    packs both paths get for identical inputs (goal / declared paths / checks)."""
    root = _repo(repo)
    cfg = load_config(root)
    _ctx, t, tid = _dispatch(root, "fix add in calc.py", "--check", "pytest -q",
                             "--allow", "calc.py", "--model", "fake")
    d = root / ".agentkit" / "tasks" / tid
    dispatched = pack.build(root, cfg, t, "builtin", root, d)
    direct_pack = direct.build(root, cfg, goal="fix add in calc.py", declared_paths=["calc.py"],
                               checks=["pytest -q"], backend="builtin")
    assert direct_pack["brief"] == dispatched.brief, "direct brief differs from the dispatched brief"
    assert direct_pack["resume"] == (dispatched.resume or ""), "direct resume differs from the dispatched resume"
    assert direct_pack["manifest"]["kept"] == dispatched.manifest["kept"]
    assert direct_pack["manifest"]["tokens"]["by_zone"] == dispatched.manifest["tokens"]["by_zone"]
    # the same structural facts (files-first line, role, explore) come from the same seam
    assert t.get("dispatch_first_edit") is True and "Files first" in direct_pack["brief"]
    assert t["dispatch_explore"] == direct_pack["explore"]


def test_the_two_paths_match_on_the_explore_pre_read_too(repo):
    """No pinned paths: the owner rule fires on both paths and its pack must-content is the same."""
    root = _repo(repo)
    cfg = load_config(root)
    _ctx, t, tid = _dispatch(root, "fix add in calc.py", "--check", "pytest -q", "--model", "fake")
    assert t["dispatch_explore"]["triggered"] is True
    dispatched = pack.build(root, cfg, t, "builtin", root, root / ".agentkit" / "tasks" / tid)
    direct_pack = direct.build(root, cfg, goal="fix add in calc.py", checks=["pytest -q"],
                               backend="builtin")
    assert direct_pack["explore"] == t["dispatch_explore"]
    assert direct_pack["resume"] == (dispatched.resume or "") and "EVIDENCE PACK" in direct_pack["resume"]
    assert direct_pack["brief"] == dispatched.brief


def test_the_cli_command_prints_the_same_pack_a_dispatch_would_get(repo, ak):
    root = _repo(repo)
    _ctx, t, tid = _dispatch(root, "fix add in calc.py", "--check", "pytest -q",
                             "--allow", "calc.py", "--model", "fake")
    dispatched = pack.build(root, load_config(root), t, "builtin", root,
                            root / ".agentkit" / "tasks" / tid)
    r = ak("--root", str(root), "pack", "--goal", "fix add in calc.py", "--path", "calc.py",
           "--check", "pytest -q")
    assert r["ok"], r
    data = r["data"]
    assert data["direct"] is True and data["goal"] == "fix add in calc.py"
    assert data["brief"] == dispatched.brief
    assert data["resume"] == (dispatched.resume or "")
    assert r["next"].startswith("paste data.text")
    # --out writes the exact rendered text and the envelope stays compact
    out = root / "direct.md"
    r2 = ak("--root", str(root), "pack", "--goal", "fix add in calc.py", "--path", "calc.py",
            "--check", "pytest -q", "--out", "direct.md")
    assert r2["ok"] and r2["data"]["out"] == "direct.md"
    assert out.read_text(encoding="utf-8") == data["text"]


def test_no_goal_is_a_usage_error(repo, ak):
    root = _repo(repo)
    r = ak("--root", str(root), "pack", "--goal", "   ")
    assert not r["ok"] and r["error"]["code"] == "AK-USAGE"
    a = ak("--root", str(root), "pack", "--task", "t0abc12", "--goal", "x")
    assert not a["ok"] and a["error"]["code"] == "AK-USAGE"
    b = ak("--root", str(root), "pack", "--query", "x", "--goal", "y")
    assert not b["ok"] and b["error"]["code"] == "AK-USAGE"


def test_the_english_summary_reaches_the_frame_like_a_dispatch(repo):
    """The GOAL block is pack.goal_text: original verbatim, then the summary (C-23 rule 3)."""
    root = _repo(repo)
    out = direct.build(root, load_config(root), goal="fix add() in calc.py", declared_paths=["calc.py"],
                       summary="Fix add().", checks=["pytest -q"])
    assert "GOAL:\nfix add() in calc.py\n\nGOAL (English summary):\nFix add()." in out["text"]
    assert out["manifest"]["language"]["summary_missing"] is False


def test_a_declared_mcp_grant_puts_the_tools_zone_in_the_direct_pack(repo):
    """The tools half's export is consumable here: a --mcp grant yields the same tools zone a
    dispatched task with that grant gets (same selection, same must-keep item)."""
    root = _repo(repo)
    fake = Path(__file__).resolve().parent / "fake_mcp_server.py"
    (root / ".agentkit" / "config.toml").write_text(
        (root / ".agentkit" / "config.toml").read_text(encoding="utf-8")
        + f'\n[mcp_servers.svc]\ncommand = {json.dumps([sys.executable, str(fake), "--prefix", "svc"])}\n'
          f'args = ["--tools", "12"]\n', encoding="utf-8")
    cfg = load_config(root)
    from agentkit import toolcat

    toolcat.refresh(root, cfg)   # cache the catalog so the direct line needs no handshake
    grant = {"server": "svc", "tools": ["*"], "source": "auto"}
    out = direct.build(root, cfg, goal="call svc_deploy", checks=["true"], mcp_grants=[grant],
                       backend="builtin")
    assert out["manifest"]["tools"]["selected"] and out["manifest"]["tools"]["mode"] in ("all", "select")
    assert "TOOLS FOR THIS TASK" in out["brief"]
    for row in out["manifest"]["tools"]["selected"]:
        assert row["tool"] in out["brief"]
    dispatched = pack.build(root, cfg, {"id": "t0abc12", "goal": "call svc_deploy",
                                        "goal_original": "call svc_deploy", "checks": ["true"],
                                        "allow": [], "mcp_grants": [grant], "backend": "builtin"},
                            "builtin", root, root / ".agentkit" / "none")
    assert [r["tool"] for r in out["manifest"]["tools"]["selected"]] == \
        [r["tool"] for r in dispatched.manifest["tools"]["selected"]]


def test_the_cli_mcp_flag_declares_the_same_tools_scope(repo, ak):
    """`agentkit pack --goal ... --mcp NAME` is the tools half's export for a direct line."""
    root = _repo(repo)
    fake = Path(__file__).resolve().parent / "fake_mcp_server.py"
    (root / ".agentkit" / "config.toml").write_text(
        (root / ".agentkit" / "config.toml").read_text(encoding="utf-8")
        + f'\n[mcp_servers.svc]\ncommand = {json.dumps([sys.executable, str(fake), "--prefix", "svc"])}\n'
          f'args = ["--tools", "12"]\n', encoding="utf-8")
    from agentkit import toolcat

    toolcat.refresh(root, load_config(root))
    r = ak("--root", str(root), "pack", "--goal", "call svc_deploy", "--path", "calc.py", "--mcp", "svc")
    assert r["ok"], r
    zone = r["data"]["manifest"]["tools"]
    assert zone["selected"] and "TOOLS FOR THIS TASK" in r["data"]["brief"]
    # the exact-tool form pins that one tool instead of picking a scope
    r2 = ak("--root", str(root), "pack", "--goal", "call svc_deploy", "--mcp", "svc:svc_deploy")
    assert r2["ok"], r2
    assert [row["tool"] for row in r2["data"]["manifest"]["tools"]["selected"]] == ["svc_deploy"]
