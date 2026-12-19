# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for CI tail part 4:
1. c12 feedback hint on clean vs stuck tasks (sandbox mode = "policy", no bwrap required)
2. eval seed generation pinned to max_tag (fake git tags) so new releases do not break reproducibility
3. py3.10 tomllib -> tomli fallback in tests/test_c26_eval.py
"""
import json
import os
import subprocess
import sys
import types
import urllib.parse
from pathlib import Path

import pytest

from eval import agate as A
from test_ci_tail3 import FIX, create, project, wait

ROOT = Path(__file__).resolve().parent.parent


def _q(url):
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}


def _git_repo_with_tags(tmp_path):
    """Build a tiny git repo with tags v0.3.3 -> v0.3.4 -> v0.3.5 (each adds a test file)."""
    repo = tmp_path / "seedrepo"

    def git(*args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True, env=env).stdout

    repo.mkdir()
    git("init", "-q")
    git("config", "user.email", "ci@example.com")
    git("config", "user.name", "ci")
    (repo / "tests").mkdir()
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "release zero")
    git("tag", "v0.3.3")

    (repo / "tests" / "test_one.py").write_text("def test_one():\n    assert True\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "release one")
    git("tag", "v0.3.4")

    return repo, git


def test_ci_tail4_c12_clean_and_stuck_hint(ak, repo, fake):
    project(repo, ak, fake, cfg="max_handoffs = 0\n")
    fake.add("[C12OK]", FIX)
    ok = create(ak, "fix add [C12OK]")
    w = ak("task", "wait", ok, "--timeout", "90")
    assert w["data"]["verdict"] == "pass" and w["next"] is None and "feedback" not in w["_raw"]
    rep = ak("task", "report", ok)
    assert rep["next"] is None and "feedback" not in rep["_raw"]

    fake.add("[C12ERR]", [{"call": "edit", "args": {"path": "calc.py", "old": "nonexistent text", "new": "x"}}])
    bad = create(ak, "fix add [C12ERR]")
    wait(ak, bad)
    r = ak("task", "report", bad)
    assert r["next"] and r["next"].startswith(f"agentkit feedback --improve --from {bad}"), r
    assert "AK-TOOL-EDIT-NOMATCH x3" in r["next"], r
    assert r["_raw"].count("agentkit feedback") == 1 and len(r["_raw"]) <= 1200
    d = ak("feedback", "--improve", "edit: suggest the nearest match", "--from", bad)["data"]
    ev = _q(d["url"])["evidence"]
    assert bad in ev and "AK-TOOL-EDIT-NOMATCHx3" in ev and "rounds=" in ev and "tokens=" in ev
    assert "nonexistent text" not in ev


def test_ci_tail4_seed_max_tag_ignores_newer_releases(tmp_path):
    repo, git = _git_repo_with_tags(tmp_path)
    before = A.seed_from_history(repo, verify=False)
    assert [e["provenance"]["ref"] for e in before["entries"]] == ["v0.3.4"]

    # Tag two subsequent releases that add acceptance tests.
    for tag, fname in (("v0.3.5", "test_two.py"), ("v0.3.6", "test_three.py")):
        (repo / "tests" / fname).write_text("def test_x():\n    assert True\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", f"release {tag}")
        git("tag", tag)

    # Unpinned generation sees the new tags (expected behavior for growing the corpus).
    unpinned = A.seed_from_history(repo, verify=False)
    assert [e["provenance"]["ref"] for e in unpinned["entries"]] == ["v0.3.4", "v0.3.5", "v0.3.6"]

    # Pinned generation reproduces the exact pre-release corpus entries and IDs.
    pinned = A.seed_from_history(repo, verify=False, max_tag="v0.3.4")
    assert [e["id"] for e in pinned["entries"]] == [e["id"] for e in before["entries"]]

    # CLI --up-to exposes the same pinning.
    out = tmp_path / "pinned.json"
    r = subprocess.run([sys.executable, "-m", "eval.agate", "--seed", "--no-verify",
                        "--up-to", "v0.3.4", "--repo", str(repo), "--out", str(out)],
                       capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, r.stdout + r.stderr
    cli_pinned = json.loads(out.read_text(encoding="utf-8"))
    assert [e["id"] for e in cli_pinned["entries"]] == [e["id"] for e in before["entries"]]

    # Reject malformed max_tag values instead of silently ignoring them.
    with pytest.raises(A.CorpusError, match="invalid max_tag"):
        A.seed_from_history(repo, verify=False, max_tag="not-a-tag")


def test_ci_tail4_tomllib_fallback_to_tomli(monkeypatch):
    import test_c26_eval as T

    # Normal path works on Python 3.11+ (uses stdlib tomllib).
    assert T._load_toml('[a]\nk = "v"\n') == {"a": {"k": "v"}}

    # Simulate Python 3.10 where tomllib is absent and tomli is installed.
    calls = []
    fake_tomli = types.ModuleType("tomli")

    def fake_loads(text):
        calls.append(text)
        return {"fallback": True}

    fake_tomli.loads = fake_loads
    monkeypatch.setitem(sys.modules, "tomllib", None)
    monkeypatch.setitem(sys.modules, "tomli", fake_tomli)
    assert T._load_toml('[a]\nk = "v"\n') == {"fallback": True}
    assert calls == ['[a]\nk = "v"\n']
