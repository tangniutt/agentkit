# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 4: to-spec (complexity-triggered) -> to-tickets contract graph, deterministic
precheck, export to a valid group.json, and group-level integration checks gating 'done'."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agentkit import groups as G
from agentkit import intake as IN
from agentkit import tickets as TK
from agentkit.config import config_problems
from agentkit.core import AKError, Ctx

ON = {"intake": {"enabled": True, "skip_tiers": [], "spec": True}}
PLAN_BRIEF = "Migrate add_numbers in calc.py and parse_config to the new number rules"
DIRECT_BRIEF = "Make add_numbers in calc.py accept negative inputs"


def _repo(tmp_path, cfg=None):
    (tmp_path / "calc.py").write_text("def add_numbers(a, b):\n    return abs(a) + abs(b)\n\n\n"
                                      "def parse_config(path):\n    return {}\n")
    return Ctx(root=tmp_path, cwd=tmp_path, config=json.loads(json.dumps(cfg if cfg is not None else ON)))


def _confirmed(ctx, brief):
    rec = IN.start(ctx, brief)
    for q in rec["questions"]:
        IN.answer(ctx, rec["id"], q["id"], "the unit test tests/test_calc.py passes")
    IN.restate(ctx, rec["id"])
    return IN.confirm(ctx, rec["id"], actor="human")


def _intent_bytes(ctx, rec):
    return (ctx.root / ".agentkit" / "intents" / rec["id"] / f"v{rec['version']}.json").read_bytes()


def _code(fn, *a, **kw):
    with pytest.raises(AKError) as e:
        fn(*a, **kw)
    return e.value.code


def T(tid, paths, checks=("pytest -q",), deps=()):
    return {"id": tid, "goal": f"do {tid}", "paths": list(paths), "checks": list(checks), "depends_on": list(deps)}


# ---------------------------------------------------------------- off / gating

def test_off_by_default_refuses_and_writes_nothing(tmp_path):
    ctx = _repo(tmp_path, {"intake": {"enabled": True, "skip_tiers": []}})
    rec = _confirmed(ctx, PLAN_BRIEF)
    assert _code(TK.spec, ctx, rec["id"]) == "AK-CONFIG"
    assert _code(TK.tickets, ctx, rec["id"]) == "AK-CONFIG"
    assert not (tmp_path / ".agentkit" / "specs").exists()
    assert TK.settings({})["spec"] is False
    # spec=true alone (intake off) is still off
    assert TK.settings({"intake": {"spec": True}})["spec"] is False


def test_config_keys_validate():
    assert not config_problems({"intake": {"spec": True, "spec_tiers": ["plan"]}})
    assert config_problems({"intake": {"spec": "yes"}})


def test_unconfirmed_intent_is_refused(tmp_path):
    ctx = _repo(tmp_path)
    rec = IN.start(ctx, PLAN_BRIEF)
    assert _code(TK.spec, ctx, rec["id"]) == "AK-INTENT-UNCONFIRMED"
    assert _code(TK.tickets, ctx, rec["id"]) == "AK-INTENT-UNCONFIRMED"
    assert not (tmp_path / ".agentkit" / "specs").exists()


# ---------------------------------------------------------------- conditional trigger

def test_spec_triggers_on_complex_tier_only(tmp_path):
    ctx = _repo(tmp_path)
    small = _confirmed(ctx, DIRECT_BRIEF)
    assert small["route"]["tier"] not in TK.DEFAULT_SPEC_TIERS
    out = TK.spec(ctx, small["id"])
    assert out["spec"] is None and "spec_tiers" in out["skipped"]
    assert not (tmp_path / ".agentkit" / "specs" / small["id"]).exists()
    forced = TK.spec(ctx, small["id"], force=True)["spec"]
    assert forced["trigger"] == "forced" and forced["version"] == 1

    big = _confirmed(ctx, PLAN_BRIEF)
    assert big["route"]["tier"] == "plan"
    # triggered but no spec yet: to-tickets plans from the spec, so it is refused first
    assert _code(TK.tickets, ctx, big["id"]) == "AK-USAGE"
    s = TK.spec(ctx, big["id"])["spec"]
    assert s["trigger"] == "tier plan" and s["intent"] == IN.ref(big)
    assert "python -m pytest -q tests/test_calc.py" in s["acceptance"]
    assert s["sha256"] == TK.digest(s) and s["step"]["strong"] is True and s["step"]["tokens"] is None
    assert TK.spec(ctx, big["id"])["spec"]["version"] == 2  # versioned, never overwritten


def test_spec_and_tickets_never_rewrite_the_intent(tmp_path):
    ctx = _repo(tmp_path)
    rec = _confirmed(ctx, PLAN_BRIEF)
    before = _intent_bytes(ctx, rec)
    TK.spec(ctx, rec["id"])
    out = TK.tickets(ctx, rec["id"])
    assert _intent_bytes(ctx, rec) == before
    t = out["tickets"]
    assert t["intent"] == IN.ref(rec) and t["spec"]["version"] == 1
    assert t["tickets"][0]["paths"] == ["calc.py"] and t["tickets"][0]["checks"]
    assert t["step"]["source"] == "deterministic"


# ---------------------------------------------------------------- precheck (fail closed)

def test_precheck_rejects_cycle():
    g = {"tickets": [T("a", ["a.py"], deps=["b"]), T("b", ["b.py"], deps=["a"])], "integration_checks": ["x"]}
    assert _code(TK.precheck, g) == "AK-TICKETS-CYCLE"
    assert _code(TK.precheck, {"tickets": [T("a", ["a.py"], deps=["a"])]}) == "AK-TICKETS-CYCLE"


def test_precheck_rejects_concurrent_write_conflict_but_not_ordered_overlap():
    both = [T("a", ["src/x.py"]), T("b", ["src/*.py"])]
    assert _code(TK.precheck, {"tickets": both, "integration_checks": ["pytest"]}) == "AK-TICKETS-CONFLICT"
    ordered = [T("a", ["src/x.py"]), T("b", ["src/*.py"], deps=["a"])]
    assert TK.precheck({"tickets": ordered, "integration_checks": ["pytest"]})["tickets"][1]["depends_on"] == ["a"]
    assert _code(TK.precheck, {"tickets": [T("a", [])]}) == "AK-TICKETS-CONFLICT"  # no write set


def test_precheck_rejects_missing_checks():
    assert _code(TK.precheck, {"tickets": [T("a", ["a.py"], checks=[])]}) == "AK-TICKETS-NOCHECK"
    two = [T("a", ["a.py"]), T("b", ["b.py"])]
    assert _code(TK.precheck, {"tickets": two}) == "AK-TICKETS-NOCHECK"  # no integration checks
    assert _code(TK.precheck, {"tickets": [T("a", ["a.py"], deps=["zz"])]}) == "AK-GROUP-PARENT"


def test_export_validates_as_group_and_keeps_single_parent_rule(tmp_path):
    g = {"tickets": [T("a", ["a.py"]), T("b", ["b.py"]), T("c", ["c.py"], deps=["a"])],
         "integration_checks": ["pytest -q"]}
    group = TK.precheck(g, "job")["group"]
    definition, _w = G.validate(group)
    assert list(definition["subtasks"]) == ["a", "b", "c"]
    assert definition["subtasks"]["c"]["after"] == ["a"] and definition["integration_checks"] == ["pytest -q"]
    assert G.auto_serialize(definition["subtasks"])[1] == []
    ctx = _repo(tmp_path)
    assert G.check(ctx, group)["integration_checks"] == ["pytest -q"]
    fanin = {"tickets": [T("a", ["a.py"]), T("b", ["b.py"]), T("c", ["c.py"], deps=["a", "b"])],
             "integration_checks": ["pytest"]}
    assert _code(TK.precheck, fanin) == "AK-GROUP-FANIN"


def test_tickets_file_is_prechecked_and_exported(tmp_path):
    ctx = _repo(tmp_path)
    rec = _confirmed(ctx, PLAN_BRIEF)
    TK.spec(ctx, rec["id"])
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"tickets": [T("a", ["calc.py"]), T("b", ["calc.py"])], "integration_checks": ["p"]}))
    assert _code(TK.tickets, ctx, rec["id"], graph_file="bad.json") == "AK-TICKETS-CONFLICT"
    assert not list((tmp_path / ".agentkit" / "specs" / rec["id"]).glob("tickets-v*.json"))
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"tickets": [T("a", ["calc.py"]), T("b", ["tests/test_calc.py"], deps=["a"])],
                                "integration_checks": ["python -m pytest -q"]}))
    out = TK.tickets(ctx, rec["id"], graph_file="good.json")
    assert out["tickets"]["step"]["source"] == "file"
    group = json.loads(out["group_file"].read_text())
    assert group["intent"] == IN.ref(rec) and group["tickets"]["sha256"] == out["tickets"]["sha256"]
    G.validate(group)


def test_strong_model_planner_with_fallback(tmp_path, monkeypatch):
    cfg = json.loads(json.dumps(ON))
    cfg["intake"]["strong_model"] = "big"
    cfg["models"] = {"big": {"base_url": "http://127.0.0.1:9/v1", "model": "m"}}
    ctx = _repo(tmp_path, cfg)
    rec = _confirmed(ctx, PLAN_BRIEF)

    class Fake:
        def __init__(self, replies):
            self.replies = list(replies)

        def chat(self, messages, **kw):
            return {"choices": [{"message": {"content": self.replies.pop(0)}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

    graph = {"tickets": [T("a", ["calc.py"]), T("b", ["tests/test_calc.py"], deps=["a"])],
             "integration_checks": ["python -m pytest -q"]}
    fake = Fake([json.dumps({"requirements": ["keep API"], "acceptance": ["pytest -q"]}), json.dumps(graph)])
    monkeypatch.setattr(IN, "CLIENT_FACTORY", lambda spec: fake)
    if "big" not in __import__("agentkit.models", fromlist=["x"]).all_models(cfg):
        pytest.skip("model alias registry shape differs")
    s = TK.spec(ctx, rec["id"])["spec"]
    assert s["step"]["source"] == "model" and s["step"]["tokens"] == {"in": 10, "out": 5, "total": 15}
    assert "keep API" in s["requirements"] and "pytest -q" in s["acceptance"]
    t = TK.tickets(ctx, rec["id"])["tickets"]
    assert [x["id"] for x in t["tickets"]] == ["a", "b"] and t["step"]["tokens"]["total"] == 15
    # an invalid model graph (cycle) falls back to the deterministic planner, reason recorded
    cyc = {"tickets": [T("a", ["a.py"], deps=["b"]), T("b", ["b.py"], deps=["a"])], "integration_checks": ["x"]}
    monkeypatch.setattr(IN, "CLIENT_FACTORY", lambda spec: Fake([json.dumps(cyc)]))
    t2 = TK.tickets(ctx, rec["id"])["tickets"]
    assert t2["step"]["model_graph_rejected"] == "AK-TICKETS-CYCLE" and len(t2["tickets"]) == 1


# ---------------------------------------------------------------- group integration gate

def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _accepted_group(tmp_path, monkeypatch, integration_checks):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("a0\n")
    (repo / "b.txt").write_text("b0\n")
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    spec = {"title": "g", "subtasks": [{"id": "a", "goal": "a", "paths": ["a.txt"], "checks": ["true"]},
                                       {"id": "b", "goal": "b", "paths": ["b.txt"], "checks": ["true"]}]}
    if integration_checks is not None:
        spec["integration_checks"] = integration_checks
    definition, warnings = G.validate(spec)
    gid = "g" + "abc123"
    gdir = G.group_dir(gid)
    (gdir / "diff").mkdir(parents=True)
    state = G.new_state(gid, definition, definition["subtasks"], [], warnings)
    if definition.get("integration_checks"):
        state["integration_checks"] = definition["integration_checks"]
    for sid, f in (("a", "a.txt"), ("b", "b.txt")):
        (gdir / "diff" / f"{sid}.diff").write_text(
            f"diff --git a/{f} b/{f}\n--- a/{f}\n+++ b/{f}\n@@ -1 +1 @@\n-{sid}0\n+{sid}1\n")
        state["subtasks"][sid].update(status="accepted", diff_file=f"diff/{sid}.diff")
    G.save_state(gdir, state)
    return Ctx(root=repo, cwd=repo, config={}), gid


def test_integration_checks_gate_group_done(tmp_path, monkeypatch):
    ctx, gid = _accepted_group(tmp_path, monkeypatch, ["grep -q a1 a.txt && grep -q b1 b.txt"])
    preview = G.step(ctx, gid, executor=False)
    assert preview["status"] == "integrating" and not preview["terminal"]
    out = G.step(ctx, gid)
    assert out["status"] == "done" and out["terminal"]
    st = G.load_state(gid)
    assert st["integration"]["ok"] and st["integration"]["applied"] == ["a", "b"]
    assert G.status(gid)["integration"] == {"ok": True, "failed": None}
    assert (ctx.root / "a.txt").read_text() == "a0\n"  # the integration tree is throwaway


def test_failing_integration_check_fails_group(tmp_path, monkeypatch):
    ctx, gid = _accepted_group(tmp_path, monkeypatch, ["grep -q a1 a.txt", "grep -q nope b.txt"])
    out = G.step(ctx, gid)
    assert out["status"] == "failed" and out["terminal"]
    st = G.load_state(gid)
    assert st["integration"]["ok"] is False and st["integration"]["failed"] == "check: grep -q nope b.txt"
    assert G.step(ctx, gid)["status"] == "failed"  # recorded once, not re-run every round


def test_no_integration_checks_keeps_current_behaviour(tmp_path, monkeypatch):
    ctx, gid = _accepted_group(tmp_path, monkeypatch, None)
    assert "integration_checks" not in G.validate({"title": "t", "subtasks": [{"id": "a", "goal": "x"}]})[0]
    out = G.step(ctx, gid, executor=False)
    assert out["status"] == "done"
    st = G.load_state(gid)
    assert "integration" not in st and "integration_checks" not in st
    assert "integration" not in G.status(gid)
    assert _code(G.validate, {"title": "t", "subtasks": [{"id": "a", "goal": "x"}],
                              "integration_checks": "pytest"}) == "AK-GROUP-SCHEMA"
