# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP6 decision seats: the client, the officer pre-screen, explore and tool-selection seats.

Offline everywhere: the transport is always a fake callable, never a socket. The file is a
sabotage control -- on the pre-slice tree ``agentkit.decision`` does not exist and the seats'
keyword arguments do not exist, so every test here fails there and passes here.

The rules these tests pin (owner-approved, 2026-12-11):

* disabled = byte-identical behaviour AND no transport call;
* any failure (no key / HTTP error / timeout / malformed answer) is a labelled ``unavailable``
  result with a reason -- a seat never blocks and never guesses;
* officer pre-screen is preliminary, records on the state and in the handover log, escalates on
  low confidence or a ``send_back``, and the generative screen STILL runs;
* the explore seat never removes a rule-triggered explore, is record-only by default and inserts
  only with the explicit opt-in AND a confidence at/above the threshold;
* the tool seat never drops a mandatory tool, is record-only by default and can only reorder
  WITHIN the BM25 candidate set;
* the threshold boundary holds on both sides.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _isolate_to_this_checkout():
    """Remove the venv's editable-install finder so imports resolve from THIS checkout only.

    The test venv carries an editable install pinned to another tree. Its meta-path finder
    answers ``agentkit.<sub>`` from that tree whenever the local checkout lacks the module --
    which would let a pristine reference checkout borrow this tree's new modules and make the
    sabotage control pass where it must fail. Dropping the finder leaves plain ``sys.path``
    resolution (conftest puts this checkout first). Nothing already imported is purged: other
    test modules hold references to the real module objects and must keep them.
    """
    def _editable(obj) -> bool:
        return "editable" in str(getattr(obj, "__qualname__", getattr(obj, "__name__", obj))).lower() \
            or "editable" in type(obj).__name__.lower()

    sys.meta_path[:] = [f for f in sys.meta_path if not _editable(f)]
    sys.path_hooks[:] = [h for h in sys.path_hooks if not _editable(h)]
    sys.path_importer_cache.clear()


_isolate_to_this_checkout()
sys.path.insert(0, str(ROOT / "duty"))

from agentkit import config as C  # noqa: E402
from agentkit import evidence as E  # noqa: E402
from agentkit import groups as G  # noqa: E402
from agentkit import pack, tasks, toolcat  # noqa: E402
from agentkit.config import GROUP_DEFAULTS, group_settings  # noqa: E402
from agentkit.core import AKError, Ctx  # noqa: E402

import officer as _officer  # noqa: E402
from officer import EXIT_DONE, Officer  # noqa: E402

FAKE = str(ROOT / "tests" / "fake_mcp_server.py")
# assembled at runtime so no scanner mistakes the fixture for a real credential
FAKE_KEY = "fk" + "-" + "seat" + "7" * 24

ENABLED = {"decision": {"enabled": True, "endpoint": "https://decision.invalid/v1beta/decisions",
                        "model": "gemini-decision-1", "key_env": "AK_DECISION_TEST_KEY"}}
DISABLED = {"decision": {"enabled": False}}


@pytest.fixture(autouse=True)
def _decision_key(monkeypatch):
    """The configured key variable exists for the enabled-seat tests; its value is a fake.

    Tests that exercise "no key" delete it explicitly with monkeypatch.delenv."""
    monkeypatch.setenv("AK_DECISION_TEST_KEY", FAKE_KEY)


@pytest.fixture
def D():
    """The module under test. Imported here so the pre-slice tree fails per test, not per file."""
    from agentkit import decision as module

    return module


class FakeTransport:
    """A transport that records every call and returns (or raises) what the test asks."""

    def __init__(self, answers=None, *, raises=None):
        self.calls = []
        self.answers = answers if answers is not None else {}
        self.raises = raises

    def __call__(self, request, timeout_s, headers):
        self.calls.append({"request": request, "timeout_s": timeout_s, "headers": dict(headers)})
        if self.raises is not None:
            raise self.raises
        return self.answers


def _answer(**probs):
    return {"answers": {name: {"probabilities": p} for name, p in probs.items()}}


# --------------------------------------------------------------------------- client


def test_disabled_is_byte_identical_and_never_calls_transport(D):
    t = FakeTransport(_answer(complete={"yes": 0.99, "no": 0.01}))
    s = D.decision_settings(DISABLED)
    assert s["enabled"] is False and s["configured"] is False
    r = D.decide("text", {"complete": {"type": "noul", "instructions": "i"}},
                 settings=s, transport=t)
    assert r["status"] == "unavailable" and r["action"] == "unavailable"
    assert "disabled" in r["reason"]
    assert t.calls == []


def test_absent_table_is_disabled_with_defaults(D):
    s = D.decision_settings({})
    assert s["enabled"] is False
    assert s["confidence_threshold"] == 0.8
    assert s["explore_recommend_insert"] is False and s["tool_rank_apply"] is False
    assert s["key_present"] is False
    # a malformed table degrades to the defaults, never to a crash
    assert D.decision_settings({"decision": {"enabled": "yes", "timeout_s": -1,
                                             "confidence_threshold": 3}}).get("enabled") is False


def test_high_confidence_answers_are_recorded_with_measured_facts(D):
    t = FakeTransport(_answer(complete={"yes": 0.9, "no": 0.1}, next_step={"accept": 0.85}))
    s = D.decision_settings({**ENABLED, "decision": {**ENABLED["decision"],
                                                     "key_env": ""}})
    r = D.decide("text", {"complete": {"type": "noul", "instructions": "i"},
                          "next_step": {"type": "noul", "instructions": "i"}},
                 settings=s, transport=t, env_key="")
    assert r["status"] == "answered" and r["action"] == "record"
    assert r["model"] == "gemini-decision-1"
    assert r["answers"]["complete"]["top"] == "yes"
    assert r["min_confidence"] == 0.85 and r["threshold"] == 0.8
    assert isinstance(r["latency_ms"], float)
    assert r["preliminary"] is True
    rec = D.labelled(r)
    assert rec["preliminary"] is True and rec["status"] == "answered"
    assert rec["answers"]["next_step"]["top"] == "accept"
    # the record carries the model/latency/probabilities and what was done -- never the key
    assert rec["model"] and "latency_ms" in rec and rec["action"] == "record"
    assert FAKE_KEY not in json.dumps(rec)


def test_threshold_boundary_holds_on_both_sides(D):
    s = D.decision_settings({**ENABLED, "decision": {**ENABLED["decision"], "key_env": ""}})
    q = {"complete": {"type": "noul", "instructions": "i"}}
    at = D.decide("t", q, settings=s, transport=FakeTransport(_answer(complete={"yes": 0.8})),
                  env_key="")
    below = D.decide("t", q, settings=s,
                     transport=FakeTransport(_answer(complete={"yes": 0.799})), env_key="")
    assert at["action"] == "record" and below["action"] == "escalated"
    assert D.confident(at) is True and D.confident(below) is False
    assert below["min_confidence"] < below["threshold"]


@pytest.mark.parametrize("case,raises,reason", [
    ("http_error", urllib.error.HTTPError("u", 500, "server error", {}, None), "HTTP 500"),
    ("timeout", TimeoutError("timed out"), "TimeoutError"),
    ("network", OSError("connection refused"), "OSError"),
])
def test_transport_failures_degrade_labelled_never_raise(D, case, raises, reason):
    s = D.decision_settings({**ENABLED, "decision": {**ENABLED["decision"], "key_env": ""}})
    r = D.decide("t", {"complete": {"type": "noul", "instructions": "i"}}, settings=s,
                 transport=FakeTransport(raises=raises), env_key="")
    assert r["status"] == "unavailable" and r["action"] == "unavailable"
    assert reason in r["reason"] and r["preliminary"] is True
    rec = D.labelled(r)
    assert rec["status"] == "unavailable" and rec["reason"]


def test_missing_key_is_unavailable_and_transport_is_not_called(D, monkeypatch):
    monkeypatch.delenv("AK_DECISION_TEST_KEY", raising=False)
    t = FakeTransport(_answer(complete={"yes": 1.0}))
    r = D.decide("t", {"complete": {"type": "noul", "instructions": "i"}},
                 cfg=_cfg(), transport=t)
    assert r["status"] == "unavailable" and "AK_DECISION_TEST_KEY" in r["reason"]
    assert t.calls == []


def _cfg():
    return dict(ENABLED)


def test_malformed_answers_are_refused_not_guessed(D):
    s = D.decision_settings({**ENABLED, "decision": {**ENABLED["decision"], "key_env": ""}})
    q = {"complete": {"type": "noul", "instructions": "i"}}
    for bad, why in [
        ({}, "no 'answers' object"),
        ({"answers": {}}, "missing"),
        ({"answers": {"complete": {"probabilities": {"yes": "high"}}}}, "not a number"),
        ({"answers": {"complete": {}}}, "no probabilities"),
    ]:
        r = D.decide("t", q, settings=s, transport=FakeTransport(bad), env_key="")
        assert r["status"] == "unavailable" and why in r["reason"], bad
    # a choice answer naming an option outside the question's criteria is refused
    choice = {"pick": {"type": "choice", "instructions": "i",
                       "criteria": {"a": "A", "b": "B"}}}
    r = D.decide("t", choice, settings=s,
                 transport=FakeTransport(_answer(pick={"c": 0.9})), env_key="")
    assert r["status"] == "unavailable" and "unknown option" in r["reason"]


def test_request_shape_and_key_never_leave_the_header(D):
    t = FakeTransport(_answer(complete={"yes": 0.9}))
    s = D.decision_settings(ENABLED)
    r = D.decide("the text", {"complete": {"type": "noul", "instructions": "judge it"}},
                 cfg=_cfg(), transport=t, env_key=FAKE_KEY)
    assert r["status"] == "answered"
    req = t.calls[0]["request"]
    assert req["model"] == "gemini-decision-1"
    assert req["input"] == [{"type": "text", "text": "the text"}]
    assert req["questions"]["complete"]["type"] == "noul"
    assert t.calls[0]["headers"]["Authorization"] == f"Bearer {FAKE_KEY}"
    assert FAKE_KEY not in json.dumps(req)


def test_settings_expose_the_key_name_never_its_value(D, monkeypatch):
    monkeypatch.setenv("AK_DECISION_TEST_KEY", FAKE_KEY)
    s = D.decision_settings(ENABLED)
    assert s["key_env"] == "AK_DECISION_TEST_KEY" and s["key_present"] is True
    assert FAKE_KEY not in json.dumps(s)


def test_config_validation_and_free_tier_warning_are_documented(D):
    assert C.config_problems(ENABLED) == []
    assert C.config_problems({"decision": {"confidence_threshold": 1.5}})
    assert C.config_problems({"decision": {"timeout_s": 0}})
    assert C.config_problems({"decision": {"enabled": "yes"}})
    # key_env names a variable; a literal key value (or a non-name) is a config error, not a key
    assert C.config_problems({"decision": {"key_env": FAKE_KEY}})
    assert C.config_problems({"decision": {"key_env": ""}}) == []
    # the free-tier warning lives in config (comments) and docs, not only in code
    assert "may use submitted content" in C.EXAMPLE and "PUBLIC" in C.EXAMPLE
    doc = (ROOT / "docs" / "platform-isolation.md").read_text(encoding="utf-8")
    assert "free tier" in doc.lower() and "public" in doc.lower()


# --------------------------------------------------------------------------- officer seat


REPORT_HANDOVER = {
    "status": "done", "changed_files": ["calc.py"], "commands_run": [{"cmd": "pytest -q", "exit": 0}],
    "checks": [{"name": "pytest", "verdict": "pass"}], "dead_ends": [], "open_questions": [],
    "next_step": "merge after review",
}


class _OfficerBox:
    def __init__(self, tmp_path: Path, *, with_report=True):
        self.work = tmp_path / "work"
        self.repo = tmp_path / "repo"
        self.work.mkdir()
        self.repo.mkdir()
        (self.repo / ".agentkit").mkdir()
        self.task_id = "t1abc234"
        if with_report:
            d = self.repo / ".agentkit" / "tasks" / self.task_id
            d.mkdir(parents=True)
            (d / "report.json").write_text(json.dumps({"handover": REPORT_HANDOVER}),
                                           encoding="utf-8")
        self.state_path = self.work / "state.json"
        self.state_path.write_text(json.dumps({
            "active_job": "job1", "brief": str(tmp_path / "w.sh"), "max_restarts": 0,
            "restarts_used": 0, "queue": [], "test_cmd": "", "task_id": self.task_id,
            "progress_timeout_s": 900}))
        (self.work / "job1.done").write_text("exit=0\n")

    def log(self):
        p = self.work / "duty" / "handover.log"
        return p.read_text() if p.exists() else ""

    def run(self, **kw):
        return Officer(self.state_path, work_dir=self.work, repo_dir=self.repo, poll_s=0.02,
                       screen_runner=kw.pop("screen_runner", lambda e: "SCREEN-VERDICT: plausible"),
                       **kw).run()


def _officer_cfg(probs, **extra):
    t = FakeTransport(_answer(**probs))
    cfg = {**ENABLED, "decision": {**ENABLED["decision"], **extra}}
    return t, cfg


def test_officer_prescreen_records_and_the_generative_screen_still_runs(tmp_path, D):
    box = _OfficerBox(tmp_path)
    t, cfg = _officer_cfg({"complete": {"yes": 0.9}, "next_step": {"accept": 0.9}})
    off = Officer(box.state_path, work_dir=box.work, repo_dir=box.repo, poll_s=0.02,
                  screen_runner=lambda e: "SCREEN-VERDICT: plausible",
                  decision=cfg, decision_transport=t)
    assert off.run() == EXIT_DONE
    log = box.log()
    assert "DECISION job=job1" in log and "recorded only" in log
    assert "SCREEN job=job1 SCREEN-VERDICT: plausible" in log   # never replaced by the seat
    rec = json.loads(box.state_path.read_text())["decision"]
    assert rec["preliminary"] is True and rec["status"] == "answered"
    assert rec["action"] == "record" and rec["escalated"] is False
    assert rec["model"] == "gemini-decision-1" and rec["answers"]["next_step"]["top"] == "accept"


def test_officer_low_confidence_escalates_with_the_probability(tmp_path, D):
    box = _OfficerBox(tmp_path)
    t, cfg = _officer_cfg({"complete": {"yes": 0.6}, "next_step": {"accept": 0.507,
                                                                "send_back": 0.35, "continue": 0.143}})
    off = Officer(box.state_path, work_dir=box.work, repo_dir=box.repo, poll_s=0.02,
                  screen_runner=lambda e: "SCREEN-VERDICT: doubtful",
                  decision=cfg, decision_transport=t)
    assert off.run() == EXIT_DONE
    log = box.log()
    assert "DECISION-ESCALATE job=job1" in log and "escalated to the existing path" in log
    assert "p=0.507" in log
    assert "SCREEN job=job1 SCREEN-VERDICT: doubtful" in log
    rec = json.loads(box.state_path.read_text())["decision"]
    assert rec["action"] == "escalated" and rec["escalated"] is True
    assert rec["why_escalated"]["probability"] == 0.507


def test_officer_send_back_escalates_even_at_high_confidence(tmp_path, D):
    box = _OfficerBox(tmp_path)
    t, cfg = _officer_cfg({"complete": {"yes": 0.95},
                           "next_step": {"send_back": 0.9, "accept": 0.1}})
    off = Officer(box.state_path, work_dir=box.work, repo_dir=box.repo, poll_s=0.02,
                  screen_runner=lambda e: "SCREEN-VERDICT: plausible",
                  decision=cfg, decision_transport=t)
    assert off.run() == EXIT_DONE
    rec = json.loads(box.state_path.read_text())["decision"]
    assert rec["escalated"] is True and rec["why_escalated"]["send_back"] is True


def test_officer_disabled_logs_no_decision_line_and_calls_no_transport(tmp_path, D):
    box = _OfficerBox(tmp_path)
    t = FakeTransport(_answer(complete={"yes": 1.0}))
    off = Officer(box.state_path, work_dir=box.work, repo_dir=box.repo, poll_s=0.02,
                  screen_runner=lambda e: "SCREEN-VERDICT: plausible",
                  decision={"decision": {"enabled": False}}, decision_transport=t)
    assert off.run() == EXIT_DONE
    assert "DECISION" not in box.log()
    assert t.calls == []
    assert "decision" not in json.loads(box.state_path.read_text())


def test_officer_unavailable_paths_are_logged_and_do_not_block(tmp_path, D):
    box = _OfficerBox(tmp_path)
    t, cfg = _officer_cfg({"complete": {"yes": 0.9}}, key_env="AK_DECISION_UNSET_KEY")
    off = Officer(box.state_path, work_dir=box.work, repo_dir=box.repo, poll_s=0.02,
                  screen_runner=lambda e: "SCREEN-VERDICT: plausible",
                  decision=cfg, decision_transport=t)
    assert off.run() == EXIT_DONE
    assert "DECISION job=job1 unavailable" in box.log()
    assert "AK_DECISION_UNSET_KEY" in box.log()
    assert "SCREEN job=job1 SCREEN-VERDICT: plausible" in box.log()
    assert t.calls == []


def test_officer_without_a_report_records_unavailable(tmp_path, D):
    box = _OfficerBox(tmp_path, with_report=False)
    t, cfg = _officer_cfg({"complete": {"yes": 0.9}})
    off = Officer(box.state_path, work_dir=box.work, repo_dir=box.repo, poll_s=0.02,
                  screen_runner=lambda e: "SCREEN-VERDICT: plausible",
                  decision=cfg, decision_transport=t)
    assert off.run() == EXIT_DONE
    assert "no seven-field report" in box.log()
    assert t.calls == []
    assert "DONE job=job1" in box.log()


def test_officer_limits_are_unchanged(tmp_path, D):
    """The seat adds no power: the officer still refuses merge/tag/push and never accepts."""
    box = _OfficerBox(tmp_path)
    (box.work / "duty" / "inbox").mkdir(parents=True)
    (box.work / "duty" / "inbox" / "m.json").write_text(json.dumps({"type": "merge"}))
    t, cfg = _officer_cfg({"complete": {"yes": 1.0}, "next_step": {"accept": 1.0}})
    off = Officer(box.state_path, work_dir=box.work, repo_dir=box.repo, poll_s=0.02,
                  screen_runner=lambda e: "SCREEN-VERDICT: plausible",
                  decision=cfg, decision_transport=t)
    assert off.run() == EXIT_DONE
    assert "REFUSED job=job1 request=merge" in box.log()
    st = json.loads(box.state_path.read_text())
    assert "accepted" not in st and "verdict" not in st
    for name in ("merge", "tag", "release"):
        assert not any(p.name.startswith(name) for p in box.work.iterdir())


# --------------------------------------------------------------------------- explore seat


class _FakeTasks:
    def __init__(self):
        self.created, self.records, self._n = [], {}, 0

    def create(self, ctx, a, **extra):
        self._n += 1
        tid = f"t{self._n:06x}"
        rec = {"id": tid, "status": "queued", "goal": a.goal, "checks": [], "allow": [],
               "tokens": 0, "created": time.time(), **extra}
        self.created.append(rec)
        self.records[tid] = rec
        return {"id": tid, "status": "queued", "deduped": False, "budget": {}}

    def load(self, root, tid):
        if tid not in self.records:
            raise AKError(f"unknown task '{tid}'", "", None, code="AK-TASK-UNKNOWN")
        return dict(self.records[tid])

    def decide(self, root, tid, accept, reason="", force=False, actor="human"):
        self.records[tid].update(accepted=accept)
        return {"id": tid, "accepted": accept}

    def tpath(self, root, tid):
        return Path(root) / ".agentkit" / "tasks" / tid

    def supervise_one(self, *a, **k):
        return None


@pytest.fixture
def fake_tasks(monkeypatch):
    fake = _FakeTasks()
    for name in ("create", "load", "decide", "tpath", "supervise_one"):
        monkeypatch.setattr(tasks, name, getattr(fake, name))
    return fake


@pytest.fixture
def group_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    (tmp_path / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


def _ctx(tmp_path, config):
    return Ctx(root=tmp_path, cwd=tmp_path, config=config)


def _spec(*subs, budget=None):
    out = {"title": "t", "subtasks": list(subs)}
    if budget is not None:
        out["budget"] = budget
    return out


def _sub(sid, *, paths=None, goal=None, **extra):
    d = {"id": sid, "goal": goal or f"do {sid}", "kind": "write"}
    if paths is not None:
        d["paths"] = list(paths)
    d.update(extra)
    return d


def _create(tmp_path, spec, config, transport=None):
    # call the real create path with an injected transport (production uses the real one)
    return G.create(_ctx(tmp_path, config), spec, decision_transport=transport)


def _check(tmp_path, spec, config, transport=None):
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return G.check(_ctx(tmp_path, config), spec, decision_transport=transport)


def test_rule_triggered_explore_is_never_removed_by_the_seat(tmp_path, group_home, fake_tasks, D):
    t = FakeTransport(_answer(explore={"insert": 0.99, "skip": 0.01}))
    cfg = {**ENABLED, "decision": {**ENABLED["decision"], "explore_recommend_insert": True}}
    out = _create(tmp_path, _spec(_sub("wide", paths=[]), budget={"max_tasks": 4}),
                  cfg, transport=t)
    state = G.load_state(out["id"])
    assert "explore-wide" in state["subtasks"]
    assert state["subtasks"]["explore-wide"]["inserted"]["reason"] == "explore-trigger"
    # the rule-triggered subtask is not even offered to the seat
    assert all(d.get("subtask") != "wide" for d in state.get("decision_seats") or [])
    assert t.calls == []


def test_explore_seat_is_record_only_by_default(tmp_path, group_home, fake_tasks, D):
    t = FakeTransport(_answer(explore={"insert": 0.95, "skip": 0.05}))
    out = _create(tmp_path, _spec(_sub("pinned", paths=["calc.py"]), budget={"max_tasks": 4}),
                  ENABLED, transport=t)
    state = G.load_state(out["id"])
    assert "explore-pinned" not in state["subtasks"]
    seat = state["decision_seats"][0]
    assert seat["subtask"] == "pinned" and seat["action"] == "record"
    assert seat["recommendation"] == "insert" and seat["reason"] == "decision-explore"
    assert "record-only" in seat["routed"]
    assert any(w["code"] == "AK-GROUP-DECISION" for w in state["warnings"])
    st = G.status(out["id"])
    assert st["decision_seats"][0]["action"] == "record"


def test_explore_seat_inserts_only_with_opt_in_and_high_confidence(tmp_path, group_home,
                                                                  fake_tasks, D):
    t = FakeTransport(_answer(explore={"insert": 0.95, "skip": 0.05}))
    cfg = {**ENABLED, "decision": {**ENABLED["decision"], "explore_recommend_insert": True}}
    out = _create(tmp_path, _spec(_sub("pinned", paths=["calc.py"]), budget={"max_tasks": 4}),
                  cfg, transport=t)
    state = G.load_state(out["id"])
    assert "explore-pinned" in state["subtasks"]
    ex = state["subtasks"]["explore-pinned"]
    assert ex["inserted"]["reason"] == "decision-explore"
    assert state["subtasks"]["pinned"]["after"] == ["explore-pinned"]
    assert state["decision_seats"][0]["action"] == "applied"
    # a low-confidence recommendation under the same opt-in inserts nothing
    low = FakeTransport(_answer(explore={"insert": 0.79, "skip": 0.21}))
    out2 = _create(tmp_path, _spec(_sub("p2", paths=["calc.py"]), budget={"max_tasks": 4}),
                   cfg, transport=low)
    st2 = G.load_state(out2["id"])
    assert "explore-p2" not in st2["subtasks"]
    assert st2["decision_seats"][0]["action"] == "escalated"


def test_explore_seat_disabled_is_byte_identical(tmp_path, group_home, fake_tasks, D):
    t = FakeTransport(_answer(explore={"insert": 0.99, "skip": 0.01}))
    a = _create(tmp_path, _spec(_sub("pinned", paths=["calc.py"]), budget={"max_tasks": 4}),
                {}, transport=t)
    b = _create(tmp_path, _spec(_sub("pinned", paths=["calc.py"]), budget={"max_tasks": 4}),
                {"decision": {"enabled": False}}, transport=t)
    ga = (G.group_dir(a["id"]) / "group.json").read_text()
    gb = (G.group_dir(b["id"]) / "group.json").read_text()
    assert ga == gb                      # byte-identical definition
    assert t.calls == []                 # no transport call at all
    assert "decision_seats" not in G.load_state(a["id"])


def test_explore_seat_check_reports_the_recommendation_without_persisting(tmp_path, group_home, D):
    t = FakeTransport(_answer(explore={"insert": 0.95, "skip": 0.05}))
    out = _check(tmp_path, _spec(_sub("pinned", paths=["calc.py"]), budget={"max_tasks": 4}),
                 ENABLED, transport=t)
    assert out["decision_seats"][0]["action"] == "record"
    assert out["decision_seats"][0]["subtask"] == "pinned"
    assert not G.groups_dir().exists()


def test_group_check_with_the_seat_enabled_stays_within_its_budget(tmp_path, group_home, D):
    from agentkit.core import dumps

    t = FakeTransport(_answer(explore={"insert": 0.95, "skip": 0.05}))
    subs = [_sub(f"w{i}", paths=["a.py"],
                 checks=[f"pytest -q tests/test_{i}.py" * 3]) for i in range(6)]
    out = _check(tmp_path, _spec(*subs, budget={"max_tasks": 8, "max_parallel": 3}),
                 ENABLED, transport=t)
    assert len(out["decision_seats"]) == 6
    assert len(dumps(out)) // 4 <= 1500, len(dumps(out)) // 4


# --------------------------------------------------------------------------- tool seat


class _Repo:
    def __init__(self, tmp_path: Path, tools: int = 30):
        self.root = tmp_path / "repo"
        self.root.mkdir(parents=True)
        (self.root / ".agentkit").mkdir(exist_ok=True)
        (self.root / ".agentkit" / "config.toml").write_text(
            f'[mcp_servers.svc]\ncommand = {json.dumps([sys.executable, FAKE, "--prefix", "svc"])}\n'
            f'args = ["--tools", "{tools}"]\n[pack]\ntools_defer_threshold = 0\n', encoding="utf-8")
        from agentkit.config import load_config

        self.cfg = load_config(self.root)
        toolcat.refresh(self.root, self.cfg)

    def task(self, **extra):
        base = {"id": "t0abc123", "goal": "deploy the release with svc_health", "checks": ["true"],
                "allow": [], "backend": "builtin", "budget": {}, "status": "paused",
                "mcp_grants": [{"server": "svc", "tools": ["*"], "source": "auto"}]}
        base.update(extra)
        return base


def _tool_ids(sel):
    return [f"{r['server']}:{r['tool']}" for r in sel["selected"]]


def test_tool_seat_never_drops_a_mandatory_tool_and_is_record_only(tmp_path, D):
    repo = _Repo(tmp_path)
    task = repo.task(goal="call svc_deploy and svc_health")
    t = FakeTransport(_answer(tool={"svc:svc_tool_07": 0.97}))
    base = pack.select_tools(repo.cfg, task, "builtin", repo.root)
    cfg = {**repo.cfg, **ENABLED}
    sel = pack.select_tools(cfg, task, "builtin", repo.root, decision_transport=t)
    assert _tool_ids(sel) == _tool_ids(base)          # record-only: no change
    assert {"svc:svc_deploy", "svc:svc_health"} <= set(_tool_ids(sel))
    assert sel["decision"]["action"] == "record" and sel["decision"]["reason"] == "decision-tool-rank"
    assert "record-only" in sel["decision"]["routed"]


def test_tool_seat_applies_only_within_the_candidate_set(tmp_path, D):
    repo = _Repo(tmp_path)
    task = repo.task(goal="call svc_deploy and svc_health")
    t = FakeTransport(_answer(tool={"svc:svc_tool_07": 0.97}))
    cfg = {**repo.cfg, "decision": {**ENABLED["decision"], "tool_rank_apply": True}}
    sel = pack.select_tools(cfg, task, "builtin", repo.root, decision_transport=t)
    ids = _tool_ids(sel)
    assert sel["decision"]["action"] == "applied"
    # mandatory tools are still selected; the chosen candidate is now first among the optional ones
    assert {"svc:svc_deploy", "svc:svc_health"} <= set(ids)
    optional_after_mandatory = [i for i in ids if i not in ("svc:svc_deploy", "svc:svc_health")]
    assert optional_after_mandatory and optional_after_mandatory[0] == "svc:svc_tool_07"
    # never adds a tool outside the catalog / the candidate set
    assert set(ids) <= set(_tool_ids(pack.select_tools(repo.cfg, task, "builtin", repo.root)))
    assert sel["decision"]["ranked"][0] == "svc:svc_tool_07"


def test_tool_seat_refuses_a_tool_outside_the_candidates(tmp_path, D):
    repo = _Repo(tmp_path)
    task = repo.task(goal="call svc_deploy")
    t = FakeTransport(_answer(tool={"svc:not_a_catalog_tool": 0.99}))
    # a choice answer naming an option outside the criteria is malformed by the client
    cfg = {**repo.cfg, "decision": {**ENABLED["decision"], "tool_rank_apply": True}}
    sel = pack.select_tools(cfg, task, "builtin", repo.root, decision_transport=t)
    assert sel["decision"]["action"] == "escalated"
    assert "svc:not_a_catalog_tool" not in _tool_ids(sel)


def test_tool_seat_low_confidence_escalates_instead_of_applying(tmp_path, D):
    repo = _Repo(tmp_path)
    task = repo.task(goal="call svc_deploy and svc_health")
    t = FakeTransport(_answer(tool={"svc:svc_tool_07": 0.79}))
    cfg = {**repo.cfg, "decision": {**ENABLED["decision"], "tool_rank_apply": True}}
    sel = pack.select_tools(cfg, task, "builtin", repo.root, decision_transport=t)
    assert sel["decision"]["action"] == "escalated"
    assert "below threshold" in sel["decision"]["routed"]
    # the BM25 order is untouched by a low-confidence answer (escalation, never a silent act)
    base = pack.select_tools(repo.cfg, task, "builtin", repo.root)
    assert _tool_ids(sel) == _tool_ids(base)


def test_tool_seat_disabled_records_nothing(tmp_path, D):
    repo = _Repo(tmp_path)
    task = repo.task(goal="call svc_deploy", mcp_grants=[{"server": "svc", "tools": ["*"],
                                                        "source": "auto"}])
    t = FakeTransport(_answer(tool={"svc:svc_tool_07": 1.0}))
    sel = pack.select_tools(repo.cfg, task, "builtin", repo.root, decision_transport=t)
    assert "decision" not in sel and t.calls == []
    # the manifest has no decision block either
    d = repo.root / ".agentkit" / "tasks" / task["id"]
    d.mkdir(parents=True, exist_ok=True)
    p = pack.build(repo.root, repo.cfg, task, "builtin", repo.root, d)
    assert "decision" not in p.manifest["tools"]
    assert "TOOLS FOR THIS TASK" in p.brief


def test_tool_seat_answer_is_recorded_in_the_manifest(tmp_path, D):
    repo = _Repo(tmp_path)
    task = repo.task(goal="call svc_deploy and svc_health")
    t = FakeTransport(_answer(tool={"svc:svc_tool_07": 0.97}))
    cfg = {**repo.cfg, **ENABLED}
    d = repo.root / ".agentkit" / "tasks" / task["id"]
    d.mkdir(parents=True, exist_ok=True)
    p = pack.build(repo.root, cfg, task, "builtin", repo.root, d,
                   decision_transport=t)
    m = p.manifest["tools"]["decision"]
    assert m["model"] == "gemini-decision-1" and m["top"] == "svc:svc_tool_07"
    assert m["confidence"] == 0.97 and m["action"] == "record"
    assert {"svc_deploy", "svc_health"} <= {r["tool"] for r in p.manifest["tools"]["selected"]}
    # a manifest is a record: the free-form answer text is never carried, and no key value leaks
    assert FAKE_KEY not in json.dumps(p.manifest)


def test_noul_reference_shape_live_verified(D):
    """Reference endpoint noul shape (live-verified 2026-12-12): {"type": "noul",
    "noul": p_yes, "confidence": p_yes}, no probabilities dict."""
    def transport(req, timeout, headers):
        return {"answers": {"complete": {"type": "noul", "noul": 0.954, "confidence": 0.954}},
                "usage": {"total_input_tokens": 244}}
    r = D.decide("report", {"complete": {"type": "noul",
                        "instructions": "Complete?"}}, cfg=ENABLED, transport=transport)
    assert r["status"] == "answered" and r["action"] == "record"
    a = r["answers"]["complete"]
    assert a["top"] == "yes" and abs(a["confidence"] - 0.954) < 1e-9
    def transport_no(req, timeout, headers):
        return {"answers": {"complete": {"type": "noul", "noul": 0.08, "confidence": 0.08}}}
    r = D.decide("report", {"complete": {"type": "noul",
                        "instructions": "Complete?"}}, cfg=ENABLED, transport=transport_no)
    assert r["answers"]["complete"]["top"] == "no"
    assert abs(r["answers"]["complete"]["confidence"] - 0.92) < 1e-9
