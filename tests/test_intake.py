# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 3: intake chain (repo -> grill -> sharpen -> reframe -> restate -> confirm)
and the immutable, versioned intent record, behind [intake] enabled (default off)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from agentkit import intake as IN
from agentkit.config import config_problems
from agentkit.core import AKError, Ctx

sys.path.insert(0, str(Path(__file__).resolve().parent))
POLICY = '[sandbox]\nmode = "policy"\n'
POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")
ON = {"intake": {"enabled": True, "skip_tiers": []}}
BRIEF = "Make add_numbers in calc.py accept negative inputs and also frobnicate_all"


def _repo(tmp_path, cfg=None):
    (tmp_path / "calc.py").write_text("def add_numbers(a, b):\n    return abs(a) + abs(b)\n\n\n"
                                      "def parse_config(path):\n    return {}\n")
    return Ctx(root=tmp_path, cwd=tmp_path, config=cfg if cfg is not None else json.loads(json.dumps(ON)))


def _confirmed(ctx, brief=BRIEF):
    rec = IN.start(ctx, brief)
    for q in rec["questions"]:
        IN.answer(ctx, rec["id"], q["id"], "the unit test tests/test_calc.py passes")
    IN.restate(ctx, rec["id"])
    return IN.confirm(ctx, rec["id"], actor="human")


class FakeClient:
    def __init__(self, content, usage=None):
        self.content, self.usage, self.calls = content, usage, []

    def chat(self, messages, **kw):
        self.calls.append(messages)
        resp = {"choices": [{"message": {"content": self.content}}]}
        if self.usage is not None:
            resp["usage"] = self.usage
        return resp


def test_chain_order_is_fixed_and_logged(tmp_path):
    rec = _confirmed(_repo(tmp_path))
    assert [s["step"] for s in rec["steps"]] == list(IN.CHAIN)
    assert rec["status"] == "confirmed" and rec["confirmed"]["actor"] == "human"
    assert rec["sha256"] == IN.digest(rec)
    path = tmp_path / ".agentkit" / "intents" / rec["id"] / "v1.json"
    assert json.loads(path.read_text())["sha256"] == rec["sha256"]


def test_repo_answerable_questions_are_not_asked(tmp_path):
    rec = IN.start(_repo(tmp_path), BRIEF)
    facts = " ".join(f["question"] + " " + f["answer"] for f in rec["repo_facts"])
    assert "calc.py" in facts and "add_numbers" in facts
    asked = " ".join(q["text"] for q in rec["questions"])
    assert "add_numbers" not in asked and "calc.py" not in asked
    assert "Where in the code" not in asked  # the repo located it
    assert "frobnicate_all" in asked          # only what the code cannot answer goes to the owner
    assert rec["steps"][0]["step"] == "repo" and rec["steps"][0]["answered"] >= 2


def test_sharpen_rules_read_owner_answers_not_question_templates():
    route = {"tier": "investigate"}
    assert IN._sharpen_rules("fix x", route, "unit test passes") == []
    assert len(IN._sharpen_rules("fix x", route, "add a --dry-run flag")) == 2


def test_sharpen_additions_surface_in_restatement_for_approval(tmp_path):
    ctx = _repo(tmp_path)
    rec = IN.start(ctx, BRIEF)
    for q in rec["questions"]:
        IN.answer(ctx, rec["id"], q["id"], "returns the sum")
    rec = IN.restate(ctx, rec["id"])
    assert rec["added_by_sharpen"], rec
    text = rec["restatement"]
    assert "Added by sharpen (approve by confirming):" in text
    for x in rec["added_by_sharpen"]:
        assert "+ " + x in text
    sharpen = next(s for s in rec["steps"] if s["step"] == "sharpen")
    # deterministic fallback: strong-flagged, no model, tokens not measured -> null, never 0
    assert sharpen["strong"] is True and sharpen["model"] is None and sharpen["tokens"] is None
    assert all(s["tokens"] is None for s in rec["steps"])


def test_sharpen_uses_strong_model_and_records_measured_tokens(tmp_path, monkeypatch):
    cfg = {"intake": {"enabled": True, "skip_tiers": [], "strong_model": "big"},
           "models": {"big": {"base_url": "http://127.0.0.1:9/v1", "model": "big-1"}}}
    ctx = _repo(tmp_path, cfg)
    fake = FakeClient('Sure: ["Keep the public signature of add_numbers unchanged."]',
                      usage={"prompt_tokens": 120, "completion_tokens": 30})
    monkeypatch.setattr(IN, "CLIENT_FACTORY", lambda spec: fake)
    rec = IN.start(ctx, BRIEF)
    for q in rec["questions"]:
        IN.answer(ctx, rec["id"], q["id"], "ok")
    rec = IN.restate(ctx, rec["id"])
    sharpen = next(s for s in rec["steps"] if s["step"] == "sharpen")
    assert sharpen["model"] == "big" and sharpen["source"] == "model"
    assert sharpen["tokens"] == {"in": 120, "out": 30, "total": 150}
    assert "+ Keep the public signature of add_numbers unchanged." in rec["restatement"]
    assert len(fake.calls) == 1
    # a model reply without usage is unmeasured: null, never an estimated 0
    monkeypatch.setattr(IN, "CLIENT_FACTORY", lambda spec: FakeClient("[]"))
    rec2 = IN.start(ctx, BRIEF)
    for q in rec2["questions"]:
        IN.answer(ctx, rec2["id"], q["id"], "ok")
    rec2 = IN.restate(ctx, rec2["id"])
    assert next(s for s in rec2["steps"] if s["step"] == "sharpen")["tokens"] is None


def test_confirm_gate_is_human_only(tmp_path, monkeypatch):
    ctx = _repo(tmp_path)
    rec = IN.start(ctx, BRIEF)
    with pytest.raises(AKError) as e:
        IN.confirm(ctx, rec["id"], actor="human")
    assert e.value.code == "AK-INTENT-UNCONFIRMED"  # no restatement yet: nothing to confirm
    for q in rec["questions"]:
        IN.answer(ctx, rec["id"], q["id"], "ok")
    IN.restate(ctx, rec["id"])
    for actor in ("system", "plan", "worker", ""):
        with pytest.raises(AKError) as e:
            IN.confirm(ctx, rec["id"], actor=actor)
        assert e.value.code == "AK-SELF-ACCEPT"
    monkeypatch.setenv("AGENTKIT_WORKER_TASK", "t123456")
    with pytest.raises(AKError) as e:
        IN.confirm(ctx, rec["id"], actor="human")
    assert e.value.code == "AK-SELF-ACCEPT"
    assert IN.load(tmp_path, rec["id"])["status"] == "draft"


def test_confirmed_is_immutable_and_changes_make_a_new_version(tmp_path):
    ctx = _repo(tmp_path)
    rec = _confirmed(ctx)
    v1 = tmp_path / ".agentkit" / "intents" / rec["id"] / "v1.json"
    before = v1.read_bytes()
    for op in (lambda: IN.answer(ctx, rec["id"], "q1", "changed"), lambda: IN.restate(ctx, rec["id"]),
               lambda: IN._write(tmp_path, dict(rec, brief="rewritten"))):
        with pytest.raises(AKError) as e:
            op()
        assert e.value.code == "AK-INTENT-IMMUTABLE"
    assert v1.read_bytes() == before
    v2 = IN.start(ctx, BRIEF + " quickly", from_id=rec["id"])
    assert v2["version"] == 2 and v2["status"] == "draft"
    assert v2["parent"] == {"version": 1, "sha256": rec["sha256"]}
    assert all(q["answer"] for q in v2["questions"] if q["text"] in {x["text"] for x in rec["questions"]})
    assert IN.verified(tmp_path, rec["id"], 1)["sha256"] == rec["sha256"]
    with pytest.raises(AKError) as e:
        IN.verified(tmp_path, rec["id"])  # latest (v2) is a draft
    assert e.value.code == "AK-INTENT-UNCONFIRMED"
    # tampering with a confirmed file is detected by the sha256
    data = json.loads(before)
    data["brief"] = "tampered"
    v1.write_text(json.dumps(data))
    with pytest.raises(AKError) as e:
        IN.verified(tmp_path, rec["id"], 1)
    assert e.value.code == "AK-INTENT-IMMUTABLE"


def test_direct_tier_skips_the_chain_but_keeps_the_gate(tmp_path):
    ctx = _repo(tmp_path, {"intake": {"enabled": True}})
    rec = IN.start(ctx, "Fix the off-by-one in calc.py add_numbers")
    assert rec["route"]["tier"] == "direct" and rec["chain"] == "skipped"
    assert [s["step"] for s in rec["steps"]] == ["restate"] and not rec["questions"]
    rec = IN.confirm(ctx, rec["id"], actor="human")
    assert rec["status"] == "confirmed"


def test_off_by_default_refuses_and_writes_nothing(tmp_path):
    ctx = _repo(tmp_path, {})
    with pytest.raises(AKError) as e:
        IN.start(ctx, BRIEF)
    assert e.value.code == "AK-CONFIG"
    assert not (tmp_path / ".agentkit").exists()
    assert IN.settings({})["enabled"] is False
    assert config_problems({"intake": {"enabled": "yes"}})
    assert config_problems({"intake": {"skip_tiers": ["fast"]}})
    assert not config_problems({"intake": {"enabled": True, "strong_model": "big", "skip_tiers": ["direct"]}})


def test_cli_intake_flow(repo, ak):
    (repo / "calc.py").write_text("def add_numbers(a, b):\n    return a + b\n")
    (repo / ".agentkit").mkdir()
    (repo / ".agentkit" / "config.toml").write_text("[intake]\nenabled = true\nskip_tiers = []\n")
    r = ak("intake", "start", BRIEF)
    assert r["ok"], r
    iid = r["data"]["id"]
    assert r["data"]["status"] == "draft" and r["data"]["questions"]
    for q in r["data"]["questions"]:
        assert ak("intake", "answer", iid, q["id"], "the", "neg", "command", "works")["ok"]
    r = ak("intake", "restate", iid)
    assert r["ok"] and "Added by sharpen" in r["data"]["restatement"]
    bad = ak("intake", "confirm", iid, env={"AGENTKIT_WORKER_TASK": "t000001"})
    assert not bad["ok"] and bad["error"]["code"] == "AK-SELF-ACCEPT"
    r = ak("intake", "confirm", iid)
    assert r["ok"] and r["data"]["status"] == "confirmed"
    bad = ak("intake", "answer", iid, "q1", "x")
    assert not bad["ok"] and bad["error"]["code"] == "AK-INTENT-IMMUTABLE"
    s = ak("intake", "show", iid, "1")
    assert s["ok"] and s["data"]["sha256_ok"] is True
    assert not ak("intake", "show", "i000000")["ok"]


# ---------------------------------------------------------------- task create --intent

@POSIX_ONLY
def test_task_create_refuses_unconfirmed_and_stores_ref(repo, ak, fake):
    from test_m2_tasks import project, tjson

    project(repo, ak, fake, cfg=POLICY + "[intake]\nenabled = true\nskip_tiers = []\n")
    r = ak("intake", "start", "Make add in calc.py handle floats")
    iid = r["data"]["id"]
    bad = ak("task", "create", "fix add in calc.py", "--check", "true", "--intent", iid)
    assert not bad["ok"] and bad["error"]["code"] == "AK-INTENT-UNCONFIRMED"
    assert not (repo / ".agentkit" / "tasks").exists() or not list((repo / ".agentkit" / "tasks").iterdir())
    for q in r["data"].get("questions", []):
        ak("intake", "answer", iid, q["id"], "pytest passes")
    assert ak("intake", "restate", iid)["ok"]
    conf = ak("intake", "confirm", iid)
    assert conf["ok"]
    ok = ak("task", "create", "fix add in calc.py", "--check", "true", "--intent", iid)
    assert ok["ok"], ok
    assert ok["data"]["intent"] == f"{iid}@v1"
    t = tjson(repo, ok["data"]["id"])
    assert t["intent"] == {"id": iid, "version": 1, "sha256": conf["data"]["sha256"]}
    plain = ak("task", "create", "fix add in calc.py twice", "--check", "true")
    assert plain["ok"] and "intent" not in plain["data"] and "intent" not in tjson(repo, plain["data"]["id"])


@POSIX_ONLY
def test_task_create_intent_refused_when_off_and_records_unchanged(repo, ak, fake):
    from test_m2_tasks import project, tjson

    project(repo, ak, fake, cfg=POLICY)
    bad = ak("task", "create", "fix add in calc.py", "--check", "true", "--intent", "i123456")
    assert not bad["ok"] and bad["error"]["code"] == "AK-CONFIG"
    r = ak("task", "create", "fix add in calc.py", "--check", "true")
    assert r["ok"] and "intent" not in r["data"] and "intent" not in tjson(repo, r["data"]["id"])
    assert not (repo / ".agentkit" / "intents").exists()
