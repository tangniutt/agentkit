# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Builtin worker deferred tool loading (C-26 WP1 item 5) -- the inventory.

The tools zone already fixes WHICH tools a task may use (``pack.select_tools``) and the
mcp-filter boundary keeps unselected tools out of an external CLI's body. The builtin worker
was left on the old shape: nothing from the task's tool selection ever reached its model tool
surface, and there was no way to load one on demand. This file is the inventory:

- the builtin worker carries its own **core** tools up front and advertises every selected
  tool from the scheduler's tools zone by ``server:tool`` + one-line description only;
- ``tool_search`` loads the full JSON schema from the tool catalog on first use, so the
  initial tool surface stays small (deferred loading);
- loading is structural: a tool outside the task's grant scope cannot be loaded (the check is
  the packer's own ``pack.in_scope``), and every load or refusal is a task event;
- the initial tool surface is byte-identical for the same pack (determinism).

The file fails on the pristine 0.3.10 tree (``agentkit.deferred`` does not exist) and it fails
in either sabotage direction: an eager surface (full schemas up front while deferred is on)
and a grant gate that lets an ungranted tool load. Both sabotage checks are written as
predicates over a REAL surface, so they fail if the invariant stops holding.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agentkit import deferred, pack, toolcat
from agentkit.models import ModelSpec
from agentkit.worker import Worker

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "agentkit"
FAKE = str(ROOT / "tests" / "fake_mcp_server.py")


# ---------------------------------------------------------------- fixtures


class _Repo:
    """A repo dir with a fake MCP server in the registry and one task record."""

    def __init__(self, tmp_path: Path, tools: int = 6, extras: str = ""):
        self.root = tmp_path / "repo"
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".agentkit").mkdir(exist_ok=True)
        (self.root / ".agentkit" / "config.toml").write_text(
            f"[mcp_servers.svc]\ncommand = {json.dumps([sys.executable, FAKE, '--prefix', 'svc'])}\n"
            f'args = ["--tools", "{tools}"]\n' + extras, encoding="utf-8")
        from agentkit.config import load_config

        self.cfg = load_config(self.root)
        toolcat.refresh(self.root, self.cfg)

    def task(self, grants=None, goal="probe the svc health endpoint", **extra) -> dict:
        base = {"id": "t0abc123", "goal": goal, "checks": ["true"], "allow": [], "backend": "builtin",
                "model": "fake", "budget": {}, "status": "running",
                "mcp_grants": grants if grants is not None else
                [{"server": "svc", "tools": ["*"], "source": "auto"}]}
        base.update(extra)
        return base

    def worker(self, task: dict, cfg_extra: dict | None = None) -> Worker:
        """A worker wired exactly like tasks.run_task wires the builtin one (pack + registry)."""
        from agentkit.config import mcp_servers

        cfg = {"backoff_s": 0, "explore_limit": 100, "zero_edit_brake": 0,
               "pack": dict(self.cfg.get("pack") or {}),
               "mcp_servers": dict(mcp_servers(self.cfg))}
        cfg.update(cfg_extra or {})
        wt = self.root / "wt"
        wt.mkdir(exist_ok=True)
        spec = ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")
        return Worker(spec, wt, self.root, task, cfg=cfg)


class _Events:
    def __init__(self):
        self.rows = []

    def emit(self, event, **kw):
        self.rows.append({"event": event, **kw})


DEFERRED_ON = '[pack]\ntools_defer_threshold = 0\ntools_deferred = true\n'


def _names(tools) -> set:
    return {t["function"]["name"] for t in tools}


def _eager_names(tools, selected: set) -> set:
    """The invariant predicate: selected tools whose full schema is already in the surface."""
    return _names(tools) & set(selected)


def _selected(repo: _Repo, task: dict) -> set:
    sel = pack.select_tools(repo.cfg, task, "builtin", repo.root)
    assert sel["mode"] == "select", sel["mode"]
    return {row["tool"] for row in sel["selected"]}


# ---------------------------------------------------------------- pristine-tree inventory


def test_the_deferred_module_exists_and_the_worker_consumes_it():
    assert (SOURCE / "deferred.py").is_file()
    src = (SOURCE / "worker.py").read_text(encoding="utf-8")
    assert "deferred" in src and "tool_search" in src, "the builtin worker never consults the tools zone"
    sel_src = (SOURCE / "deferred.py").read_text(encoding="utf-8")
    assert "select_tools(" in sel_src or "record" in sel_src, "the surface does not come from the scheduler"


# ---------------------------------------------------------------- core up front, rest deferred


def test_core_tools_are_up_front_and_selected_tools_are_only_advertised(tmp_path):
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    task = repo.task()
    selected = _selected(repo, task)
    assert selected, "the fixture must select at least one MCP tool"
    w = repo.worker(task)
    w.deferred.attach(None)
    assert w.deferred.enabled is True
    advertised = w.deferred.advertised  # [(server, tool)] sorted
    assert {tool for _server, tool in advertised} == selected

    # core: the builtin worker's own tools are loaded (full schemas) from round 1
    assert {"read", "search", "edit", "run", "finish"} <= _names(w.tools)
    # and NO selected MCP schema is: that is what "deferred" means
    assert _eager_names(w.tools, selected) == set()
    text = w.deferred.section()
    assert "svc:svc_health" in text and "Probe an endpoint" in text, text
    # one line per tool, name + one-line description (no parameter schema in the prompt)
    assert "arg" not in text and "input_schema" not in text


def test_tool_search_loads_the_full_schema_on_first_use(tmp_path):
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    task = repo.task()
    selected = _selected(repo, task)
    w = repo.worker(task)
    w.deferred.attach(None)
    assert "svc_deploy" not in _names(w.tools)

    res = w.deferred.search("deploy", 5)
    assert res["matches"] and any(m["tool"] == "svc_deploy" for m in res["matches"]), res
    hit = next(m for m in res["matches"] if m["tool"] == "svc_deploy")
    assert hit["loaded"] is True and hit["signature"].startswith("svc_deploy("), hit

    # the full schema is now in the model tool list, with its real properties
    schema = next(t for t in w.tools if t["function"]["name"] == "svc_deploy")
    props = schema["function"]["parameters"]["properties"]
    assert set(props) == {"arg", "count"} and schema["function"]["parameters"]["required"] == ["arg"]
    assert hit["tool"] in selected
    assert w.deferred.loaded_tokens > 0


def test_only_the_selected_tools_are_advertised_not_the_whole_registry(tmp_path):
    # whole-server grant, but the packer only schedules a couple of its 30 tools
    repo = _Repo(tmp_path, tools=30, extras=DEFERRED_ON + "tools_top_k = 2\n")
    task = repo.task()
    w = repo.worker(task)
    w.deferred.attach(None)
    advertised = [tool for _s, tool in w.deferred.advertised]
    assert advertised == sorted(advertised) and 0 < len(advertised) <= 2, advertised
    assert len(advertised) < 30
    # an in-scope tool the packer did not advertise still loads: the GRANT is the structural
    # boundary, and the selection is only what the packer chose to show up front.
    other = next(t for t in w.deferred._scopes["svc"] if t not in advertised)
    assert w.deferred.load("svc", other).get("ok") is True


# ---------------------------------------------------------------- the load is recorded


def test_loading_and_refusing_are_task_events(tmp_path):
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    task = repo.task(grants=[{"server": "svc", "tools": ["svc_health"], "source": "explicit"}])
    events = _Events()
    w = repo.worker(task)
    w.deferred.attach(None)
    w.deferred.on_event = lambda event, **kw: events.emit(event, **kw)
    assert w.deferred.load("svc", "svc_health").get("ok") is True
    assert w.deferred.load("svc", "svc_deploy").get("ok") is False
    loaded = [e for e in events.rows if e.get("event") == "tool_load" and e.get("status") == "loaded"]
    refused = [e for e in events.rows if e.get("event") == "tool_load" and e.get("status") == "refused"]
    assert [e["tool"] for e in loaded] == ["svc_health"]
    assert [e["tool"] for e in refused] == ["svc_deploy"]
    assert refused[0]["error_code"] == "AK-TOOL-DEFERRED"


# ---------------------------------------------------------------- structural grants


def test_an_ungranted_tool_cannot_be_loaded(tmp_path):
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    task = repo.task(grants=[{"server": "svc", "tools": ["svc_health"], "source": "explicit"}])
    w = repo.worker(task)
    w.deferred.attach(None)
    rec = w.deferred.load("svc", "svc_deploy")
    assert rec.get("ok") is False and rec.get("code") == "AK-TOOL-DEFERRED", rec
    assert "svc_deploy" not in w.deferred.loaded
    assert "svc_deploy" not in _names(w.tools)
    # a server the task never mentioned is equally closed
    assert w.deferred.load("other", "svc_health").get("ok") is False
    # and a search cannot smuggle it back in
    hits = {m["tool"] for m in w.deferred.search("deploy", 5)["matches"]}
    assert "svc_deploy" not in hits


def test_the_grant_gate_is_the_packers_own_scope_check(tmp_path):
    """Same rule as the mcp-filter: the task record is the only source of truth."""
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    task = repo.task(grants=[{"server": "svc", "tools": ["svc_health"], "source": "explicit"}])
    assert pack.in_scope(task, "svc", "svc_health") is True
    assert pack.in_scope(task, "svc", "svc_deploy") is False
    w = repo.worker(task)
    w.deferred.attach(None)
    assert w.deferred.load("svc", "svc_health").get("ok") is True


# ---------------------------------------------------------------- budget


def test_loading_stays_within_the_pack_tool_budget(tmp_path):
    # a tiny tools budget: the first load fits, the rest are refused with a recorded reason
    repo = _Repo(tmp_path, extras='[pack]\ntools_defer_threshold = 0\ntools_deferred = true\n'
                                  'tools_tokens = 60\n')
    task = repo.task(grants=[{"server": "svc", "tools": ["svc_health", "svc_deploy", "svc_tool_10"],
                              "source": "explicit"}])
    w = repo.worker(task)
    w.deferred.attach(None)
    first = w.deferred.load("svc", "svc_deploy")
    assert first.get("ok") is True, first
    rec = w.deferred.load("svc", "svc_health")
    assert rec.get("ok") is False and "budget" in str(rec.get("why")), rec
    assert w.deferred.loaded_tokens <= w.deferred.budget


def test_the_advertisement_fits_the_budget_off_zone(tmp_path):
    repo = _Repo(tmp_path, tools=30, extras='[pack]\ntools_defer_threshold = 0\ntools_deferred = true\n'
                                             'tools_tokens = 40\n')
    task = repo.task()
    w = repo.worker(task)
    w.deferred.attach(None)
    text = w.deferred.section()
    from agentkit.tokens import estimate

    assert estimate(text) <= w.deferred.budget + 5   # the section is capped by the same zone budget


# ---------------------------------------------------------------- determinism


def test_the_initial_tool_surface_is_byte_identical_for_the_same_pack(tmp_path):
    repo = _Repo(tmp_path, tools=12, extras=DEFERRED_ON)
    task = repo.task()
    a, b = repo.worker(task), repo.worker(task)
    a.deferred.attach(None)
    b.deferred.attach(None)
    assert json.dumps(a.tools, sort_keys=True) == json.dumps(b.tools, sort_keys=True)
    assert a.deferred.section() == b.deferred.section()
    assert a.deferred.advertised == b.deferred.advertised


def test_an_advertised_name_is_callable_by_its_exact_name(tmp_path):
    """The directory names a tool; calling that exact name loads it (no 'unknown tool' round)."""
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    task = repo.task()
    w = repo.worker(task)
    w.deferred.attach(None)
    word = w.deferred.advertised[0][1]
    assert w.deferred.handles(word) is True
    assert word in w.tool_names


def test_a_plain_task_is_untouched_by_the_deferred_surface(tmp_path):
    """Deferred off (or no tools zone): the tool surface and the system prompt are unchanged."""
    repo = _Repo(tmp_path, extras="[pack]\ntools_deferred = false\ntools_defer_threshold = 0\n")
    task = repo.task()
    w = repo.worker(task)
    assert w.deferred.enabled is False
    assert "tool_search" not in _names(w.tools)
    assert w.deferred.section() == ""
    # and the same with the flag on but no tool-scoped grant (tools zone inactive)
    plain = repo.task(grants=[{"server": "svc", "tools": ["*"], "granted_by": "dispatch"}])
    w2 = repo.worker(plain, {"pack": {"tools_deferred": True}})
    assert w2.deferred.enabled is False and w2.deferred.why


def test_the_brief_tells_the_truth_about_callability_in_both_modes(tmp_path):
    """A deferred builtin task is told it CAN load and call; the plain path keeps the old line."""
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    d = repo.root / ".agentkit" / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    task = repo.task()
    brief = pack.build(repo.root, repo.cfg, task, "builtin", repo.root, d).brief
    section = brief.split("TOOLS FOR THIS TASK")[1]
    assert "Deferred loading is on" in section and "not directly callable" not in section
    # deferred off: the pre-existing wording is unchanged
    plain_cfg = dict(repo.cfg)
    plain_cfg["pack"] = {**(repo.cfg.get("pack") or {}), "tools_deferred": False}
    old = pack.build(repo.root, plain_cfg, task, "builtin", repo.root, d).brief
    assert "not directly callable" in old.split("TOOLS FOR THIS TASK")[1]


def test_granted_scripts_keep_their_first_class_path(tmp_path):
    """Scripts are already core worker tools (WP2): the deferred surface never doubles them."""
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    task = repo.task(script_grants=[{"script": "probe"}],
                     mcp_grants=[{"server": "svc", "tools": ["svc_health"], "source": "explicit"}])
    w = repo.worker(task)
    w.deferred.attach(None)
    assert {server for server, _tool in w.deferred.catalog} == {"svc"}
    assert w.deferred.advertised and all(server == "svc" for server, _t in w.deferred.advertised)


# ---------------------------------------------------------------- sabotage: eager anything


def test_the_inventory_catches_an_eager_surface(tmp_path, monkeypatch):
    """Sabotage: a worker that loads every selected schema up front must be caught."""
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    task = repo.task()
    selected = _selected(repo, task)
    w = repo.worker(task)
    w.deferred.attach(None)
    assert _eager_names(w.tools, selected) == set()      # the invariant, as shipped

    # simulate the old/wrong shape: the same surface, eager
    eager = list(w.tools)
    for server, tool in w.deferred.advertised:
        entry = w.deferred.catalog[(server, tool)]
        eager.append(deferred.openai_schema(entry))
    assert _eager_names(eager, selected) == {tool for _s, tool in w.deferred.advertised}
    assert _eager_names(eager, selected) != set(), "the inventory no longer sees an eager surface"


def test_the_inventory_catches_a_bypassed_grant_gate(tmp_path, monkeypatch):
    """Sabotage: removing the scope check must make the refusal test fail, not pass."""
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    task = repo.task(grants=[{"server": "svc", "tools": ["svc_health"], "source": "explicit"}])
    w = repo.worker(task)
    w.deferred.attach(None)
    monkeypatch.setattr(deferred.pack, "in_scope", lambda *a, **k: True)
    bypassed = w.deferred.load("svc", "svc_deploy")
    assert bypassed.get("ok") is True, "with the gate bypassed the load succeeds"
    # ...which is exactly the failure the refusal test above forbids:
    assert not (bypassed.get("ok") is False and bypassed.get("code") == "AK-TOOL-DEFERRED")


# ---------------------------------------------------------------- the worker loop


class _ScriptClient:
    """Drives one round of tool_search, then one call of a loaded deferred tool."""

    def __init__(self):
        self.calls = [("tool_search", {"query": "health"}),
                      ("svc_health", {"arg": "http://example.invalid"}),
                      ("finish", {"summary": "done"})]
        self.requests = []

    def chat(self, messages, tools=None, timeout=None, max_tokens=None):
        self.requests.append({"messages": list(messages), "tools": [t["function"]["name"] for t in (tools or [])]})
        name, args = (self.calls.pop(0) if self.calls else ("finish", {"summary": "done"}))
        tcs = [{"id": f"c{len(self.requests)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}]
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": tcs},
                             "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def test_the_worker_loads_a_tool_mid_run_and_forwards_the_call(tmp_path):
    record = tmp_path / "record.jsonl"
    repo = _Repo(tmp_path, extras=DEFERRED_ON)
    # rebuild the registry entry so the server records its requests
    (repo.root / ".agentkit" / "config.toml").write_text(
        f"[mcp_servers.svc]\ncommand = {json.dumps([sys.executable, FAKE, '--prefix', 'svc'])}\n"
        f'args = ["--tools", "6", "--record", {json.dumps(str(record))}]\n' + DEFERRED_ON, encoding="utf-8")
    from agentkit.config import load_config

    repo.cfg = load_config(repo.root)
    toolcat.refresh(repo.root, repo.cfg)
    task = repo.task(grants=[{"server": "svc", "tools": ["svc_health"], "source": "explicit"}])
    events = _Events()
    wt = repo.root / "wt"
    wt.mkdir(exist_ok=True)
    spec = ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake")
    w = Worker(spec, wt, repo.root, task, client=_ScriptClient(), events=events,
               cfg={"backoff_s": 0, "explore_limit": 100, "zero_edit_brake": 0,
                    "pack": dict(repo.cfg.get("pack") or {}),
                    "mcp_servers": dict((repo.cfg.get("mcp_servers") or {}))})
    out = w.run("")
    try:
        assert out.status in ("submitted", "paused", "failed"), out
        # the initial request carried NO MCP schema, only the core tools + tool_search
        first = set(w.client.requests[0]["tools"])
        assert "svc_health" not in first and "tool_search" in first, first
        # after the search, the schema is in the surface
        assert any("svc_health" in names for names in (r["tools"] for r in w.client.requests[1:]))
        loads = [e for e in events.rows if e.get("event") == "tool_load"]
        assert loads and loads[0]["tool"] == "svc_health" and loads[0]["status"] == "loaded"
        # the call reached the real (fake) server
        sent = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert any(row.get("name") == "svc_health" for row in sent), sent
    finally:
        w.deferred.close()
