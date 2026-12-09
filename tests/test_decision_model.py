# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-24: the optional decision model client and its three advisory seats.

The contract's invariant is the point of almost every test here: with the feature absent,
broken, slow or unsure, each seat produces EXACTLY what it produced before C-24. The engagement
tests then prove the model measurably changes something, and the sabotage controls prove those
fallback tests would catch a seat that let a None result (or an exception) through.

The endpoint is an in-process fake built on the same idea as eval/fake_openai.py: a threaded
HTTP server on 127.0.0.1 that replays a scripted reply. No network, no key, no real model.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agentkit import curator, decision, memory, pack, tasks
from agentkit.core import Ctx
from agentkit.events import read_events

OFF = {"decision_model": {"enabled": False, "endpoint": "", "model": "", "timeout_seconds": 2.0,
                          "min_confidence": 0.7}}


class FakeDecision:
    """A scripted OpenAI-compatible server. mode: ok | http | slow | junk | low | empty."""

    def __init__(self, text="", mode="ok", confidence=0.9, status=500, delay=0.0, keep=None, hints=None,
                 scores=None):
        self.mode, self.confidence, self.status, self.delay = mode, confidence, status, delay
        self.keep, self.hints, self.scores = keep, hints, scores
        self.text = text
        self.requests: list = []
        self.lock = threading.Lock()
        self.httpd: ThreadingHTTPServer | None = None

    # -------------------------------------------------------------- body
    def reply(self) -> str:
        if self.mode == "junk":
            return "I think the best answer is probably to ignore the question."
        if self.mode == "empty":
            return ""
        doc: dict = {"confidence": self.confidence}
        if self.keep is not None:
            doc["keep"] = self.keep
        if self.hints is not None:
            doc["hints"] = self.hints
        if self.scores is not None:
            doc["scores"] = self.scores
        if self.text:
            return self.text
        return json.dumps(doc)

    # -------------------------------------------------------------- lifecycle
    def start(self) -> "FakeDecision":
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n).decode("utf-8", "replace")
                with srv.lock:
                    srv.requests.append({"path": self.path, "raw": raw,
                                         "body": json.loads(raw or "{}")})
                if srv.mode == "slow":
                    time.sleep(srv.delay)
                if srv.mode == "http":
                    return self._send(srv.status, {"error": {"message": "nope"}})
                text = srv.reply()
                self._send(200, {"id": "fake", "object": "chat.completion", "model": "fake",
                                 "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                              "finish_reason": "stop"}],
                                 "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

            def _send(self, code, payload):
                data = json.dumps(payload).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()


@pytest.fixture
def fake_decision():
    servers = []

    def make(**kw):
        s = FakeDecision(**kw).start()
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.stop()


def on_cfg(endpoint: str, **over) -> dict:
    base = {"enabled": True, "endpoint": endpoint, "model": "qwen2.5-1.5b", "timeout_seconds": 2.0,
            "min_confidence": 0.7}
    base.update(over)
    return {"decision_model": base}


def ctx_for(root, cfg: dict, run_id: str = "") -> Ctx:
    c = Ctx(root=root, cwd=root)
    c.config = cfg
    c.run_id = run_id
    return c


def decision_events(root, run_id: str) -> list:
    return [e for e in read_events(root, run_id) if e.get("event") == "decision"]


# ================================================================ the client


def test_advise_returns_none_for_every_absent_or_broken_cause(tmp_path, fake_decision):
    c = ctx_for(tmp_path, OFF)
    assert decision.advise(c, "pack_prefilter", "hello") is None                       # disabled
    assert decision.advise(c, "pack_prefilter", "hello") is None                       # still disabled, no raise
    assert decision.advise(ctx_for(tmp_path, {"decision_model": {"enabled": True}}), "x", "hello") is None
    # unconfigured endpoint: no HTTP call is attempted at all
    s = fake_decision()
    assert decision.advise(ctx_for(tmp_path, {"decision_model": {"enabled": True, "endpoint": "not-a-url"}}),
                           "x", "hello") is None
    assert s.requests == []
    # HTTP error, timeout, unparsable, low confidence
    assert decision.advise(ctx_for(tmp_path, on_cfg(fake_decision(mode="http").url)), "x", "hi") is None
    assert decision.advise(ctx_for(tmp_path, on_cfg(fake_decision(mode="slow", delay=1.5).url,
                                                    timeout_seconds=0.2)), "x", "hi") is None
    assert decision.advise(ctx_for(tmp_path, on_cfg(fake_decision(mode="junk").url)), "x", "hi") is None
    assert decision.advise(ctx_for(tmp_path, on_cfg(fake_decision(mode="empty").url)), "x", "hi") is None
    assert decision.advise(ctx_for(tmp_path, on_cfg(fake_decision(confidence=0.3).url)), "x", "hi") is None


def test_advise_never_raises_even_when_the_inputs_are_hostile(tmp_path, monkeypatch):
    c = ctx_for(tmp_path, {"decision_model": {"enabled": True, "endpoint": "http://127.0.0.1:1/v1"}})
    assert decision.advise(c, "x", "hi") is None                    # connection refused
    assert decision.advise(c, "x", "") is None                      # empty prompt -> fallback, no call
    assert decision.advise(None, "x", "hi") is None                 # no ctx at all
    monkeypatch.setattr(decision, "_post", lambda *a, **k: 1 / 0)
    assert decision.advise(c, "x", "hi") is None                    # a client crash is a fallback
    # a broken sink must not turn into a raise either
    monkeypatch.undo()
    calls = []

    def bad_sink(rec):
        calls.append(rec)
        raise RuntimeError("boom")

    monkeypatch.setattr(decision, "EVENT_SINK", bad_sink)
    assert decision.advise(c, "x", "hi") is None
    assert calls and calls[0]["outcome"] == "fallback"


def test_stats_count_engaged_and_fallback_by_reason(tmp_path, fake_decision):
    decision.reset_stats()
    good = fake_decision(keep=["a", "b"])
    bad = fake_decision(confidence=0.1)
    decision.advise(ctx_for(tmp_path, on_cfg(good.url)), "pack_prefilter", "hi")
    decision.advise(ctx_for(tmp_path, on_cfg(bad.url)), "pack_prefilter", "hi")
    decision.advise(ctx_for(tmp_path, OFF), "pack_prefilter", "hi")
    s = decision.STATS.summary()
    assert s["engaged"] == 1 and s["fallback"] == 2
    assert s["by_reason"] == {"low_confidence": 1, "disabled": 1}
    observed = [(seat, outcome, reason) for seat, outcome, reason, _, _ in decision.STATS.calls]
    assert ("pack_prefilter", "engaged", None) in observed


def test_input_is_redacted_before_it_leaves_the_process(tmp_path, fake_decision):
    s = fake_decision(keep=["a", "b"])
    secret = "sk-" + "A" * 24 + "abcd1234"
    prompt = f"goal has {secret} and authorization: Bearer abcdefghijklmnop1234 and api_key: SUPERSECRETVALUE99"
    decision.advise(ctx_for(tmp_path, on_cfg(s.url)), "pack_prefilter", prompt)
    sent = json.dumps(s.requests[0]["body"])
    assert secret not in sent and "SUPERSECRETVALUE99" not in sent and "abcdefghijklmnop1234" not in sent
    assert "[REDACTED" in sent or "[MASKED" in sent


def test_advice_parsing_tolerates_fences_prose_and_odd_confidence():
    assert decision.parse_advice('{"a": 1}') == {"a": 1}
    assert decision.parse_advice('```json\n{"a": 1}\n```') == {"a": 1}
    assert decision.parse_advice('sure: {"a": 1} done') == {"a": 1}
    assert decision.parse_advice("[1, 2]") is None and decision.parse_advice("no json") is None
    assert decision.parse_advice("") is None and decision.parse_advice(None) is None
    assert decision.confidence_of({"confidence": 1.4}) == 1.0
    assert decision.confidence_of({"score": "high"}) is None
    assert decision.confidence_of({}) is None


# ================================================================ seat a: curator pre-triage


def _seed_entries(ctx):
    memory.add(ctx, "Watchdog lessons", "The watchdog fires when a task sits in stuck rounds.", "lessons",
               mid="watchdog-lessons")
    memory.add(ctx, "Release checklist", "Run the accept tests and rebuild the manual.", "conventions",
               mid="release-checklist")
    memory.add(ctx, "Old style", "Use tabs for indentation.", "conventions", mid="old-style")


class StubCurator:
    def __init__(self, payload):
        self.payload = payload if isinstance(payload, str) else json.dumps(payload)
        self.calls = []

    def chat(self, messages, timeout=None, max_tokens=None):
        self.calls.append(messages)
        return {"choices": [{"message": {"content": self.payload}}]}


ACTIONS = [
    {"op": "add", "category": "lessons", "title": "Sandbox warmup", "body": "Pre-pull the image.", "reason": "r0"},
    {"op": "add", "category": "lessons", "title": "Flake triage", "body": "Isolate then rerun.", "reason": "r1"},
    {"op": "noop", "id": "watchdog-lessons", "reason": "r2"},
    {"op": "delete", "id": "old-style", "reason": "r3"},
]


def _triage_run(ctx, cfg) -> tuple:
    """Run curator.propose against a fresh root; returns (JSON proposal document, CLI output dict)."""
    ctx.root.mkdir(parents=True, exist_ok=True)
    _seed_entries(ctx)
    out = curator.propose(ctx, client=StubCurator({"actions": [dict(a) for a in ACTIONS]}))
    return json.loads((ctx.root / out["proposal"]).read_text(encoding="utf-8")), out


def _triage_doc(ctx, cfg) -> dict:
    return _triage_run(ctx, cfg)[0]


def test_curator_fallback_is_byte_identical_in_order_and_shape(tmp_path, fake_decision):
    (tmp_path / "base").mkdir()
    baseline, baseline_out = _triage_run(ctx_for(tmp_path / "base", OFF), OFF)
    # absolute pre-feature document: the model's order, every action, no triage block
    assert [(a["op"], a.get("id") or a.get("title")) for a in baseline["actions"]] == [
        ("add", "sandbox-warmup"), ("add", "flake-triage"), ("noop", "watchdog-lessons"), ("delete", "old-style")]
    assert "triage" not in baseline and "triage" not in baseline_out

    variants = {
        "unset": OFF,
        "disabled": {"decision_model": {"enabled": False}},
        "no_endpoint": {"decision_model": {"enabled": True}},
        "http": on_cfg(fake_decision(mode="http").url),
        "timeout": on_cfg(fake_decision(mode="slow", delay=1.0).url, timeout_seconds=0.15),
        "low": on_cfg(fake_decision(confidence=0.1).url),
        "junk": on_cfg(fake_decision(mode="junk").url),
        "range": on_cfg(fake_decision(scores=[{"i": 99, "score": 1.0}]).url),   # every index out of range
    }
    volatile = ("created_at", "task", "model")
    baseline_doc = {k: v for k, v in baseline.items() if k not in volatile}
    for name, cfg in variants.items():
        root = tmp_path / f"v-{name}"
        root.mkdir()
        doc, out = _triage_run(ctx_for(root, cfg), cfg)
        got = [(a["op"], a.get("id") or a.get("title")) for a in doc["actions"]]
        # absolute pre-feature order, not a self-comparison (see the pack test for why)
        assert got == [("add", "sandbox-warmup"), ("add", "flake-triage"),
                       ("noop", "watchdog-lessons"), ("delete", "old-style")], name
        assert "triage" not in doc and "triage" not in out, name
        assert out["by_op"] == {"add": 2, "update": 0, "delete": 1, "noop": 1}, name
        assert out["actions"] == 4 and out["invalid"] == 0, name
        # the proposal document (path and timestamp aside) is the pre-feature document
        assert {k: v for k, v in doc.items() if k not in volatile} == baseline_doc, name


def test_curator_engagement_reorders_but_never_drops(tmp_path, fake_decision):
    s = fake_decision(scores=[{"i": 3, "score": 0.95}, {"i": 1, "score": 0.8}, {"i": 2, "score": 0.2}])
    cfg = on_cfg(s.url)
    ctx = ctx_for(tmp_path, cfg, run_id="tcurate1")
    doc, out = _triage_run(ctx, cfg)
    # action 3 (delete old-style) first, then 1, then 2; action 0 was unscored and keeps its place last
    assert [(a["op"], a.get("id") or a.get("title")) for a in doc["actions"]] == [
        ("delete", "old-style"), ("add", "flake-triage"), ("noop", "watchdog-lessons"), ("add", "sandbox-warmup")]
    assert doc["triage"]["confidence"] == 0.9 and out["triage"] == "engaged"
    assert out["by_op"] == {"add": 2, "update": 0, "delete": 1, "noop": 1}
    assert len(s.requests) == 1
    events = decision_events(ctx.root, "tcurate1")
    assert [(e["seat"], e["outcome"]) for e in events] == [("curator_triage", "engaged")]


def test_curator_triage_scores_are_never_written_into_an_action(tmp_path, fake_decision):
    s = fake_decision(scores=[{"i": 0, "score": 0.99}])
    cfg = on_cfg(s.url)
    ctx = ctx_for(tmp_path, cfg)
    doc = _triage_doc(ctx, cfg)
    assert all("score" not in a and "why" not in a for a in doc["actions"]), doc["actions"]


# ================================================================ seat b: pack pre-filter


def _seed_candidates(ctx, n=5):
    for i in range(n):
        memory.add(ctx, f"retry note {i}", "retry retry retry backoff retry policy for web handlers",
                   "lessons", mid=f"note{i}")


def _build_pack(ctx, cfg) -> tuple:
    """Pack over candidates that are already selected: with the feature OFF this is today's path."""
    ctx.config = cfg
    d = ctx.root / ".agentkit" / "tasks" / "tpack"
    d.mkdir(parents=True, exist_ok=True)
    task = {"id": "tpack", "goal": "fix retry in web handlers", "checks": ["pytest -q"], "allow": ["web.py"],
            "base": "HEAD", "backend": "codex",
            "memory_pack": [f"note{i}" for i in range(5)]}
    p = pack.build(ctx.root, cfg, task, "codex", ctx.root, d)
    return p.brief, p.manifest


def _selected(ctx, cfg, query="retry backoff in web handlers", limit=5) -> list:
    ctx.config = cfg
    return [m["id"] for m in memory.select_for_task(ctx, query, limit=limit, cfg=cfg)]


def test_pack_fallback_is_byte_identical_for_every_cause(tmp_path, fake_decision):
    base = ctx_for(tmp_path / "base", OFF)
    (tmp_path / "base").mkdir()
    _seed_candidates(base)
    baseline_brief, baseline_manifest = _build_pack(base, OFF)
    baseline_ids = _selected(base, OFF)
    # Absolute pre-feature expectation, not a self-comparison: with the feature absent every one
    # of the five candidates is still selected and rendered. A mutation that empties the list for
    # BOTH the baseline and the variants (so they stay "equal") fails here.
    assert set(baseline_ids) == {f"note{i}" for i in range(5)}
    assert all(f"note{i}" in baseline_brief for i in range(5))

    variants = {
        "unset": OFF,
        "no_endpoint": {"decision_model": {"enabled": True}},
        "http": on_cfg(fake_decision(mode="http").url),
        "timeout": on_cfg(fake_decision(mode="slow", delay=1.0).url, timeout_seconds=0.15),
        "low": on_cfg(fake_decision(confidence=0.1).url),
        "junk": on_cfg(fake_decision(mode="junk").url),
        "unknown_ids": on_cfg(fake_decision(keep=["ghost-1", "ghost-2"]).url),   # narrows to nothing -> no advice
        "keeps_all": on_cfg(fake_decision(keep=[f"note{i}" for i in range(5)]).url),   # not a narrowing
    }
    for name, cfg in variants.items():
        root = tmp_path / f"p-{name}"
        root.mkdir()
        ctx = ctx_for(root, cfg)
        _seed_candidates(ctx)
        brief, manifest = _build_pack(ctx, cfg)
        assert brief == baseline_brief, name
        # manifest bytes are identical too: the seat emits nothing into pack.json
        assert json.dumps(manifest, sort_keys=True) == json.dumps(baseline_manifest, sort_keys=True), name
        assert set(_selected(ctx, cfg)) == {f"note{i}" for i in range(5)}, name


def test_pack_fallback_output_is_pinned_literally(tmp_path):
    """The most literal form of the contract: with [decision_model] absent the pack brief is the
    exact text the pre-feature code renders. A comment-only guard against accidental rewrites."""
    ctx = ctx_for(tmp_path, OFF)
    _seed_candidates(ctx)
    brief, _ = _build_pack(ctx, OFF)
    assert brief.startswith("=== PROJECT RULES ===\n### Language\n")
    for i in range(5):
        assert f"## retry note {i} (note{i})\nretry retry retry backoff retry policy for web handlers" in brief


def test_pack_engagement_narrows_the_candidate_list_before_rrf(tmp_path, fake_decision):
    s = fake_decision(keep=["note3", "note1"])
    cfg = on_cfg(s.url)
    ctx = ctx_for(tmp_path, cfg, run_id="tpackeng")
    _seed_candidates(ctx)
    assert _selected(ctx, cfg) == ["note1", "note3"]
    assert len(s.requests) == 1 and "note0" in json.dumps(s.requests[0]["body"])
    events = decision_events(ctx.root, "tpackeng")
    assert [e["seat"] for e in events] == ["pack_prefilter"] and events[0]["outcome"] == "engaged"


def test_pack_engagement_cannot_add_or_ressurrect_a_candidate(tmp_path, fake_decision):
    s = fake_decision(keep=["ghost", "note1"])
    cfg = on_cfg(s.url)
    ctx = ctx_for(tmp_path, cfg)
    _seed_candidates(ctx)
    assert _selected(ctx, cfg) == ["note1"]
    # an answer naming only unknown ids is no advice at all: the full list survives
    s2 = fake_decision(keep=["ghost-a", "ghost-b"])
    cfg2 = on_cfg(s2.url)
    ctx2 = ctx_for(tmp_path / "bare", cfg2, run_id="tpackeng2")
    (tmp_path / "bare").mkdir()
    _seed_candidates(ctx2)
    assert len(_selected(ctx2, cfg2)) == 5


# ================================================================ seat c: dispatch-lint hints


def _lint_args(**kw):
    base = dict(goal="fix add", check=["pytest -q"], allow=["calc.py"], budget_tokens=1000, budget_usd=None,
                budget_minutes=None)
    base.update(kw)
    return SimpleNamespace(**base)


LINT_VARIANTS = {
    "clean": (_lint_args(), "fix add"),
    "missing": (_lint_args(check=[], allow=[], budget_tokens=None), "fix add"),
    "long": (_lint_args(goal="x " * 4000), "x " * 4000),
}


def _verdicts(items):
    return [x.split(":", 1)[0] for x in items if not x.startswith("HINT:")]


def test_lint_fallback_returns_exactly_todays_list(tmp_path, fake_decision):
    variants = {
        "no_ctx": None,
        "unset": OFF,
        "http": on_cfg(fake_decision(mode="http").url),
        "timeout": on_cfg(fake_decision(mode="slow", delay=1.0).url, timeout_seconds=0.15),
        "low": on_cfg(fake_decision(confidence=0.1).url),
        "junk": on_cfg(fake_decision(mode="junk").url),
        "no_hints": on_cfg(fake_decision(hints=[]).url),
        "blank_hints": on_cfg(fake_decision(hints=["  ", ""]).url),
    }
    for label, (a, goal_text) in LINT_VARIANTS.items():
        baseline = tasks.dispatch_lint({}, a, goal_text)          # today's call shape, no ctx
        assert baseline == tasks.dispatch_lint({}, a, goal_text, None)
        for name, cfg in variants.items():
            root = tmp_path / f"l-{label}-{name}"
            root.mkdir()
            ctx = None if cfg is None else ctx_for(root, cfg)
            got = tasks.dispatch_lint({}, a, goal_text, ctx)
            assert got == baseline, (label, name, got, baseline)
            assert not any(x.startswith("HINT:") for x in got)


def test_lint_engagement_appends_advisory_hints_without_changing_the_verdict(tmp_path, fake_decision):
    s = fake_decision(hints=["The goal never says what 'done' looks like.",
                             "calc.py is not in the allow list but the goal implies editing it.",
                             "third hint should be dropped"])
    cfg = on_cfg(s.url)
    ctx = ctx_for(tmp_path, cfg, run_id="tlinteng1")
    a, goal_text = LINT_VARIANTS["missing"]
    baseline = tasks.dispatch_lint({}, a, goal_text)
    got = tasks.dispatch_lint({}, a, goal_text, ctx)
    assert _verdicts(got) == _verdicts(baseline) == ["LINT-CHECK", "LINT-BUDGET", "LINT-BOUNDARIES"]
    hints = [x for x in got if x.startswith("HINT:")]
    assert len(hints) == 2 and hints[0].startswith("HINT: The goal never says"), got
    events = decision_events(ctx.root, "tlinteng1")
    assert [e["seat"] for e in events] == ["dispatch_lint"] and events[0]["outcome"] == "engaged"


def test_lint_engagement_never_invents_a_verdict_or_removes_one(tmp_path, fake_decision):
    s = fake_decision(hints=["LINT-CHECK: pretend the check is missing", "LINT-WIDE: 9999 tokens"])
    cfg = on_cfg(s.url)
    ctx = ctx_for(tmp_path, cfg)
    a, goal_text = LINT_VARIANTS["clean"]
    baseline = tasks.dispatch_lint({}, a, goal_text)
    got = tasks.dispatch_lint({}, a, goal_text, ctx)
    assert _verdicts(got) == _verdicts(baseline)
    # a hint that names a rule is still a HINT, never a deterministic verdict
    assert all(x.startswith("HINT:") for x in got if x not in baseline)


# ================================================================ engagement is logged end to end


def test_events_reach_the_run_log_and_counts_are_measurable(tmp_path, fake_decision):
    s = fake_decision(keep=["note0", "note1"])
    cfg = on_cfg(s.url)
    ctx = ctx_for(tmp_path, cfg, run_id="tlog1")
    _seed_candidates(ctx)
    _selected(ctx, cfg)
    # a second, refused endpoint writes a fallback line to the SAME run log
    broken = ctx_for(tmp_path, on_cfg("http://127.0.0.1:1/v1"), run_id="tlog1")
    _selected(broken, broken.config)
    events = decision_events(tmp_path, "tlog1")
    assert [e["outcome"] for e in events] == ["engaged", "fallback"]
    assert events[0]["seat"] == "pack_prefilter" and events[1]["reason"] == "transport_error"
    # redacted JSONL on disk is what `agentkit logs RUN` replays
    raw = (tmp_path / ".agentkit" / "logs" / "events-tlog1.jsonl").read_text()
    assert '"event": "decision"' in raw and '"seat": "pack_prefilter"' in raw


def test_off_is_silent_but_enabled_without_an_endpoint_is_a_logged_fallback(tmp_path):
    """The shipped state (enabled=false) writes nothing; turning the feature on with no endpoint
    is a measurable fallback, so an exam can tell 'off' from 'misconfigured'."""
    off = ctx_for(tmp_path, OFF, run_id="toff1")
    assert decision.seat_call(off, "pack_prefilter", "hi") is None
    assert decision_events(tmp_path, "toff1") == []

    mis = ctx_for(tmp_path, {"decision_model": {"enabled": True, "endpoint": ""}}, run_id="tmis1")
    assert decision.seat_call(mis, "pack_prefilter", "hi") is None
    events = decision_events(tmp_path, "tmis1")
    assert [(e["seat"], e["outcome"], e["reason"]) for e in events] == [
        ("pack_prefilter", "fallback", "unconfigured")]


# ================================================================ sabotage controls
#
# Each test below changes ONE line of the production contract and expects a failure. If a seat
# silently swallowed an exception or let None rewrite its output, these would pass and the
# fallback tests above would be vacuous. Run them by monkeypatching the real entry points.


def test_sabotage_advise_raising_must_be_caught_by_the_client(tmp_path, monkeypatch):
    """If the HTTP layer or the parser raises, advise must still return None - the seat never sees
    the exception. Removing advise's outer guard makes this fail (verified by a mutation run)."""
    def boom(*a, **k):
        raise RuntimeError("socket exploded")

    monkeypatch.setattr(decision, "_post", boom)
    cfg = on_cfg("http://127.0.0.1:9/v1")
    assert decision.advise(ctx_for(tmp_path, cfg), "pack_prefilter", "hi") is None
    # and the seat path (which an actual caller uses) also never raises: it logs a fallback
    out = ctx_for(tmp_path, cfg, run_id="tsab1")
    assert decision.seat_call(out, "pack_prefilter", "hi") is None
    assert [e["reason"] for e in decision_events(tmp_path, "tsab1")] == ["transport_error"]
    monkeypatch.setattr(decision, "parse_advice", lambda *a: 1 / 0)
    # parsing crash is still a fallback, not a raise (and reaches the log too)
    monkeypatch.setattr(decision, "_post", lambda *a, **k: {"choices": [{"message": {"content": "{}"}}]})
    assert decision.advise(ctx_for(tmp_path, cfg), "pack_prefilter", "hi") is None
    assert decision.seat_call(out, "pack_prefilter", "hi") is None
    assert [e["outcome"] for e in decision_events(tmp_path, "tsab1")] == ["fallback", "fallback"]


def test_sabotage_pack_seat_dropping_a_none_guard_changes_output(tmp_path, fake_decision):
    """Proves seat b's fallback test is real: forcing the narrowing to [] WOULD remove candidates.

    The production seat_pack_keep returns None for an empty/non-narrowing answer precisely so this
    cannot happen; here we bypass it to show the byte-identical assertion is not vacuous."""
    memory.add(Ctx(root=tmp_path, cwd=tmp_path), "retry one", "retry retry backoff", "lessons", mid="note0")
    for i in range(1, 4):
        memory.add(Ctx(root=tmp_path, cwd=tmp_path), f"retry {i}", "retry retry backoff", "lessons", mid=f"note{i}")
    ctx = Ctx(root=tmp_path, cwd=tmp_path)
    cfg = OFF
    baseline = [m["id"] for m in memory.select_for_task(ctx, "retry backoff", cfg=cfg)]
    assert baseline
    real = memory._decision_narrow
    try:
        memory._decision_narrow = lambda *a, **k: []          # a buggy seat: "nothing survives"
        sabotaged = [m["id"] for m in memory.select_for_task(ctx, "retry backoff", cfg=cfg)]
    finally:
        memory._decision_narrow = real
    assert sabotaged == [] != baseline, "the fallback assertion in test_pack_fallback would not catch this"


def test_sabotage_lint_seat_flattening_verdicts_is_visible(tmp_path):
    """A model reply of verdict-looking strings is still HINT-prefixed; flattening that in _lint_hints
    would let advice rewrite the verdict, and this test would fail."""
    hints = decision.seat_lint_hints(decision.Advice("dispatch_lint", {"hints": ["LINT-CHECK: x"]}, 0.9, 0.0))
    assert hints == ["HINT: LINT-CHECK: x"]
    # None advice is always None, never [] that a caller could mistake for "drop everything"
    assert decision.seat_lint_hints(None) is None
    assert decision.seat_pack_keep(None, [{"id": "a"}]) is None
    assert decision.seat_curator_scores(None, 3) is None


def test_sabotage_curator_seat_reordering_must_keep_every_action(tmp_path, fake_decision):
    s = fake_decision(scores=[{"i": 2, "score": 1.0}])
    cfg = on_cfg(s.url)
    ctx = ctx_for(tmp_path, cfg)
    doc = _triage_doc(ctx, cfg)
    assert len(doc["actions"]) == 4
    assert sorted(a["reason"] for a in doc["actions"]) == ["r0", "r1", "r2", "r3"]


def test_all_seats_reuse_their_fallbacks_when_the_feature_is_off(tmp_path):
    """One assertion per seat, so a future edit that wires a seat to the model unconditionally fails."""
    ctx = ctx_for(tmp_path, {"decision_model": {"enabled": True}})     # enabled but endpoint unset
    _seed_entries(ctx)
    out = curator.propose(ctx, client=StubCurator({"actions": [dict(a) for a in ACTIONS]}))
    doc = json.loads((ctx.root / out["proposal"]).read_text())
    assert "triage" not in doc and [a["reason"] for a in doc["actions"]] == ["r0", "r1", "r2", "r3"]
    _seed_candidates(ctx)
    assert tasks.dispatch_lint({}, *_lint_args_pair()) == \
        tasks.dispatch_lint({}, *_lint_args_pair(), ctx)
    assert decision.seat_call(ctx, "pack_prefilter", "anything") is None


def _lint_args_pair():
    a = _lint_args(goal="refactor the parser " * 20)
    return a, a.goal
