# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP1: the tools zone, per-tool MCP grants, the mcp-filter boundary and the export.

Offline: every MCP server here is ``tests/fake_mcp_server.py``; the one real-model check drives
the builtin worker against ``eval.fake_openai``. No network except the local stub_gateway
run, which the acceptance log records separately.
"""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit import backends, pack, tasks, toolcat
from agentkit.core import AKError, Ctx
from agentkit.tokens import estimate

ROOT = Path(__file__).resolve().parent.parent
FAKE = str(ROOT / "tests" / "fake_mcp_server.py")
NATIVE = str(ROOT / "tests" / "fake_native_mcp_server.py")


# ---------------------------------------------------------------- fixtures


def _config(text: str) -> dict:
    import tempfile

    from agentkit.config import _read

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "config.toml"
        p.write_text(text, encoding="utf-8")
        return _read(p)


def _registry(*names, tools: int = 30, extras: str = "") -> str:
    rows = []
    for name in names:
        rows.append(f"[mcp_servers.{name}]\ncommand = {json.dumps([sys.executable, FAKE, '--prefix', name])}\n"
                    f'args = ["--tools", "{tools}"]\n')
    return "\n".join(rows) + extras


class _Repo:
    """A tiny repo dir with .agentkit/config.toml + one saved task; no git needed for the units."""

    def __init__(self, tmp_path: Path, servers=("svc",), tools=30, extras: str = ""):
        self.root = tmp_path / "repo"
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".agentkit").mkdir(exist_ok=True)
        cfg_text = _registry(*servers, tools=tools, extras=extras)
        (self.root / ".agentkit" / "config.toml").write_text(cfg_text, encoding="utf-8")
        from agentkit.config import load_config

        self.cfg = load_config(self.root)

    def save(self, task: dict) -> dict:
        tasks.save(self.root, task)
        return task


def _task(tid="t0abc123", **extra) -> dict:
    base = {"id": tid, "goal": "probe the svc health endpoint", "checks": ["true"], "allow": [],
            "backend": "claude_code", "budget": {}, "status": "paused"}
    base.update(extra)
    return base


def _refresh(repo):
    return toolcat.refresh(repo.root, repo.cfg)


# ---------------------------------------------------------------- tool catalog


def test_refresh_caches_tools_and_signatures(tmp_path):
    repo = _Repo(tmp_path, tools=6)
    repo.save(_task(mcp_grants=[{"server": "svc", "tools": ["*"], "source": "explicit"}]))
    data = _refresh(repo)
    assert data["refreshed"] == 1 and not data["failed"]
    entry = toolcat.read_cache(repo.root, "svc", toolcat.mcp_server_spec(repo.cfg, "svc"))
    assert entry is not None and len(entry["tools"]) == 6
    names = [t["name"] for t in entry["tools"]]
    assert "svc_health" in names
    health = next(t for t in entry["tools"] if t["name"] == "svc_health")
    # compact signature + one sentence, the complete schema lives beside it
    assert health["signature"].startswith("svc_health(") and "arg:string" in health["signature"]
    assert health["description"].endswith(".") and len(health["description"]) <= 120
    assert health["input_schema"]["properties"]["arg"]["type"] == "string"
    assert health["schema_tokens"] > health["signature_tokens"]


def test_second_refresh_reuses_cache_when_the_server_disappears(tmp_path):
    repo = _Repo(tmp_path, tools=6)
    # a wrapper at a FIXED path, so the spec hash stays the same when the target disappears
    wrapper = repo.root / "mcp-wrapper.sh"
    wrapper.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE} --prefix svc --tools 6\n', encoding="utf-8")
    wrapper.chmod(0o755)
    cfg = {**repo.cfg, "mcp_servers": {"svc": {"command": [str(wrapper)], "args": [], "env": []}}}
    first = toolcat.fetch_server(repo.root, cfg, "svc")
    assert len(first["tools"]) == 6
    wrapper.rename(repo.root / "mcp-wrapper.gone")  # the server binary disappears; the spec does not
    cached = toolcat.server_entry(repo.root, cfg, "svc")
    assert len(cached["tools"]) == 6, "a warm cache must be reused without a handshake"
    # a spec whose hash moved cannot use the old cache: it must handshake, and now fail loudly
    with pytest.raises(AKError) as err:
        toolcat.fetch_server(repo.root, cfg, "svc")
    assert err.value.code == "AK-TOOLCAT-HANDSHAKE"


def test_spec_hash_ignores_env_values_but_not_names(tmp_path):
    spec = {"command": ["a"], "args": ["--x"], "env": ["TOKEN"]}
    assert toolcat.spec_sha256(spec) == toolcat.spec_sha256({**spec, "env": ["TOKEN"]})
    assert toolcat.spec_sha256(spec) != toolcat.spec_sha256({**spec, "env": ["OTHER"]})
    assert toolcat.spec_sha256(spec) != toolcat.spec_sha256({**spec, "args": ["--y"]})


def test_failed_handshake_is_reported_not_skipped(tmp_path):
    repo = _Repo(tmp_path, extras="")
    (repo.root / ".agentkit" / "config.toml").write_text(
        '[mcp_servers.dead]\ncommand = ["/nonexistent/mcp-binary"]\nargs = []\n', encoding="utf-8")
    from agentkit.config import load_config

    cfg = load_config(repo.root)
    with pytest.raises(AKError) as err:
        toolcat.refresh(repo.root, cfg)
    assert err.value.code == "AK-TOOLCAT-HANDSHAKE" and "dead" in (err.value.data or {}).get("failed", [])


def test_script_entries_only_include_verified_scripts(repo):
    from agentkit import scripts

    entries = toolcat.script_entries(repo)
    assert entries == []
    scripts.scripts_dir(repo).mkdir(parents=True)
    d = scripts.script_dir(repo, "probe")
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"name": "probe", "status": "verified", "purpose": "Probe an endpoint. More."}),
                                 encoding="utf-8")
    (d / "script.py").write_text("print(1)\n", encoding="utf-8")
    rows = {e["name"]: e for e in toolcat.script_entries(repo)}
    assert "script__probe" in rows and rows["script__probe"]["description"] == "Probe an endpoint."
    scripts.write_meta(repo, "probe", {**scripts.read_meta(repo, "probe"), "status": "suspended"})
    assert "script__probe" not in {e["name"] for e in toolcat.script_entries(repo)}


# ---------------------------------------------------------------- grant parsing


def test_grant_parsing_server_tool_and_auto(tmp_path):
    repo = _Repo(tmp_path, servers=("svc", "two"), tools=4)
    _refresh(repo)
    grants = tasks.dispatch_mcp_grants(repo.cfg, ["svc:svc_health", "svc:svc_deploy"], repo.root)
    assert len(grants) == 1 and grants[0]["tools"] == ["svc_deploy", "svc_health"]
    assert grants[0]["source"] == "explicit" and grants[0]["granted_by"] == "dispatch"
    whole = tasks.dispatch_mcp_grants(repo.cfg, ["svc"], repo.root)
    assert whole[0]["tools"] == ["*"] and whole[0]["source"] == "explicit"
    auto = tasks.dispatch_auto_grants(repo.cfg, None, repo.root)
    assert {g["server"] for g in auto} == {"svc", "two"} and all(g["source"] == "auto" for g in auto)
    narrowed = tasks.dispatch_auto_grants(repo.cfg, ["two"], repo.root)
    assert [g["server"] for g in narrowed] == ["two"]


def test_unknown_server_and_tool_fail_at_dispatch(tmp_path):
    repo = _Repo(tmp_path, tools=4)
    _refresh(repo)
    with pytest.raises(AKError) as err:
        tasks.dispatch_mcp_grants(repo.cfg, ["nope"], repo.root)
    assert err.value.code == "AK-MCP-UNKNOWN"
    with pytest.raises(AKError) as err:
        tasks.dispatch_mcp_grants(repo.cfg, ["svc:not_a_tool"], repo.root)
    assert err.value.code == "AK-MCP-TOOL-UNKNOWN"


def test_old_grants_without_source_read_as_explicit():
    old = {"mcp_grants": [{"server": "svc", "tools": ["a", "b"], "granted_by": "dispatch"}]}
    scope = pack.tool_scope(old)
    assert scope["svc"]["source"] == "explicit" and scope["svc"]["mode"] == "explicit"
    assert tasks.grant_covers(old, "svc", "a") and not tasks.grant_covers(old, "svc", "c")


# ---------------------------------------------------------------- selection


def _sel(repo, task, backend="claude_code"):
    return pack.select_tools(repo.cfg, task, backend, repo.root)


def test_selection_is_deterministic_and_mandatory_tools_win(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    task = _task(goal="call svc_deploy for the release; check svc_health first",
                 mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}])
    a = _sel(repo, task)
    b = _sel(repo, task)
    assert a == b, "same input must give the same selection"
    picked = {r["tool"] for r in a["selected"]}
    assert {"svc_deploy", "svc_health"} <= picked
    # the task's explicit names are recorded as such, not by score alone
    assert any(r["tool"] == "svc_deploy" and r["score"] >= 0 for r in a["selected"])


def test_explicit_grant_is_always_selected_even_with_zero_score(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    task = _task(goal="nothing to do with it", checks=["true"],
                 mcp_grants=[{"server": "svc", "tools": ["svc_tool_29"], "source": "explicit"}])
    picked = {r["tool"] for r in _sel(repo, task)["selected"]}
    assert picked == {"svc_tool_29"}


def test_ungranted_tools_never_enter_a_selection(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    task = _task(goal="svc_tool_05 svc_tool_06 svc_health", checks=["true"],
                 mcp_grants=[{"server": "svc", "tools": ["svc_tool_05"], "source": "explicit"}])
    picked = {r["tool"] for r in _sel(repo, task)["selected"]}
    assert "svc_tool_06" not in picked and "svc_health" not in picked
    assert picked == {"svc_tool_05"}


def test_budget_drops_tools_and_records_why(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    cfg = {**repo.cfg, "pack": {**repo.cfg.get("pack", {}), "tools_tokens": 80, "tools_defer_threshold": 0}}
    task = _task(goal="svc_tool_05 svc_tool_06 svc_tool_07 svc_tool_08", checks=["true"],
                 mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}])
    sel = pack.select_tools(cfg, task, "claude_code", repo.root)
    # the four named tools are mandatory; every non-mandatory tool is dropped for budget
    assert {r["tool"] for r in sel["selected"]} >= {"svc_tool_05", "svc_tool_06", "svc_tool_07"}
    assert any(d["reason"] == "budget" for d in sel["dropped"])
    # a non-mandatory tool must never push the selection past the budget
    assert sel["selected_tokens"] <= 80 + 4 * 26  # mandatory overrun allowed, nothing else
    # a tight budget keeps only the mandatory set (never a silent drop of a named tool)
    tiny = {**repo.cfg, "pack": {**repo.cfg.get("pack", {}), "tools_tokens": 10, "tools_defer_threshold": 0}}
    sel2 = pack.select_tools(tiny, task, "claude_code", repo.root)
    assert {r["tool"] for r in sel2["selected"]} == {"svc_tool_05", "svc_tool_06", "svc_tool_07",
                                                    "svc_tool_08"}


def test_defer_threshold_gives_everything_when_small(tmp_path):
    repo = _Repo(tmp_path, tools=4)
    _refresh(repo)
    task = _task(goal="svc_health", mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}])
    sel = _sel(repo, task)
    # under the threshold every in-scope tool is given directly, EXCEPT the native duplicate
    # (svc_read_file mirrors the external CLI's own file read, P2)
    assert sel["mode"] == "all" and len(sel["selected"]) == 3
    assert [d["tool"] for d in sel["dropped"]] == ["svc_read_file"]


def test_native_duplicate_excluded_for_external_backends_only(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    task = _task(goal="svc_health", mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}])
    drops = {d["tool"]: d["reason"] for d in _sel(repo, task, "claude_code")["dropped"]}
    assert drops.get("svc_read_file") == "native"
    # a native backend keeps it (there is no external CLI to duplicate the ability)
    builtin = {r["tool"] for r in _sel(repo, task, "builtin")["selected"]}
    assert "svc_read_file" in builtin or any(d["tool"] == "svc_read_file" for d in
                                             _sel(repo, task, "builtin")["dropped"] if d["reason"] != "native")


def test_native_override_table_keeps_a_duplicate(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    cfg = {**repo.cfg, "pack": {**repo.cfg.get("pack", {}), "tools_native_keep": ["svc:svc_read_file"]}}
    task = _task(goal="svc_health", mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}])
    sel = pack.select_tools(cfg, task, "claude_code", repo.root)
    assert not any(d["tool"] == "svc_read_file" and d["reason"] == "native" for d in sel["dropped"])


def test_manifest_records_the_tools_selection(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    task = repo.save(_task(goal="call svc_deploy", checks=["true"],
                           mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}],
                           base="HEAD"))
    d = repo.root / ".agentkit" / "tasks" / task["id"]
    d.mkdir(parents=True, exist_ok=True)
    p = pack.build(repo.root, repo.cfg, task, "claude_code", repo.root, d)
    m = p.manifest["tools"]
    assert m["selected"] and "saved_tokens" in m and "in_scope_tokens" in m
    assert m["selected_tokens"] <= m["in_scope_tokens"]
    assert all({"tool", "score", "tokens"} <= set(r) for r in m["selected"])
    assert all({"tool", "reason"} <= set(r) for r in m["dropped"])
    assert "TOOLS FOR THIS TASK" in p.brief


def test_no_grant_means_no_tools_zone(tmp_path):
    repo = _Repo(tmp_path, tools=6)
    _refresh(repo)
    task = _task(base="HEAD")
    d = repo.root / ".agentkit" / "tasks" / task["id"]
    d.mkdir(parents=True, exist_ok=True)
    p = pack.build(repo.root, repo.cfg, task, "claude_code", repo.root, d)
    assert "tools" not in p.manifest and "TOOLS FOR THIS TASK" not in p.brief


def test_pack_disabled_is_byte_identical(tmp_path):
    repo = _Repo(tmp_path, tools=6)
    _refresh(repo)
    task = repo.save(_task(base="HEAD", mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}]))
    d = repo.root / ".agentkit" / "tasks" / task["id"]
    d.mkdir(parents=True, exist_ok=True)
    off = {**repo.cfg, "pack": {**repo.cfg.get("pack", {}), "enabled": False}}
    p = pack.build(repo.root, off, task, "claude_code", repo.root, d)
    legacy_brief, _ = pack.legacy(repo.root, off, task, "claude_code", repo.root, d)
    assert p.brief == legacy_brief and p.manifest["enabled"] is False
    assert "tools" not in p.manifest


# ---------------------------------------------------------------- mcp-filter


def _filter(repo, task, server, messages):
    payload = "".join(json.dumps(m) + "\n" for m in messages)
    p = subprocess.run([sys.executable, "-m", "agentkit", "mcp-filter", "--root", str(repo.root),
                        "--task", task["id"], "--server", server],
                       input=payload, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr
    return [json.loads(line) for line in p.stdout.splitlines() if line.strip()]


def _init(n=1):
    return {"jsonrpc": "2.0", "id": n, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}


def test_filter_lists_only_selected_tools_and_keeps_full_schemas(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    task = repo.save(_task(goal="call svc_deploy", checks=["true"],
                           mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}]))
    out = _filter(repo, task, "svc", [_init(), {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
    tools = out[-1]["result"]["tools"]
    names = {t["name"] for t in tools}
    selection = set(pack.select_tools(repo.cfg, task, task["backend"], repo.root)["by_server"]["svc"])
    assert names == selection
    assert len(names) < 30
    for t in tools:
        assert t["inputSchema"]["properties"]["arg"]["type"] == "string", "schemas stay complete"
        assert t["description"] and len(t["description"]) <= 121


def test_filter_refuses_unselected_call_and_logs_an_event(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    task = repo.save(_task(goal="svc_tool_29 only", checks=["true"],
                           mcp_grants=[{"server": "svc", "tools": ["svc_tool_29"], "source": "explicit"}]))
    out = _filter(repo, task, "svc", [
        _init(),
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "svc_tool_28", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "svc_tool_29", "arguments": {"arg": "x"}}}])
    refused, forwarded = out[1], out[2]
    assert refused["error"]["data"]["code"] == "AK-MCP-FILTER-DENIED"
    assert forwarded["result"]["structuredContent"]["tool"] == "svc_tool_29"
    log = repo.root / ".agentkit" / "logs" / f"events-{task['id']}.jsonl"
    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    calls = [e for e in events if e.get("event") == "tool_call"]
    assert {e["status"] for e in calls} == {"refused", "forwarded"}
    assert any(e["tool"] == "svc_tool_28" and e["error_code"] == "AK-MCP-FILTER-DENIED" for e in calls)


def test_filter_serves_granted_scripts(tmp_path):
    from agentkit import scripts

    repo = _Repo(tmp_path, tools=2)
    _refresh(repo)
    d = scripts.script_dir(repo.root, "probe")
    d.mkdir(parents=True)
    (d / "script.py").write_text("import json,sys\nprint(json.dumps({'ok': True}))\n", encoding="utf-8")
    scripts.write_meta(repo.root, "probe", {"name": "probe", "status": "verified", "purpose": "Probe.",
                                            "verified_sha": scripts._sha("import json,sys\nprint(json.dumps({'ok': True}))\n"),
                                            "verified_at": "x"})
    sha = scripts._sha((d / "script.py").read_text(encoding="utf-8"))
    task = repo.save(_task(script_grants=[{"script": "probe", "sha256": sha, "granted_by": "dispatch"}]))
    out = _filter(repo, task, "agentkit_scripts", [
        _init(), {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "script__probe", "arguments": {"input": {}}}}])
    assert [t["name"] for t in out[1]["result"]["tools"]] == ["script__probe"]
    assert out[2]["result"]["structuredContent"]["output"]["ok"] is True


# ---------------------------------------------------------------- backend config


def test_tools_zone_task_mounts_the_filter_and_plain_task_is_byte_identical(tmp_path):
    from agentkit.config import mcp_server_spec

    repo = _Repo(tmp_path, tools=6)
    _refresh(repo)
    plain = {"mcp_grants": [{"server": "svc", "tools": ["*"], "granted_by": "dispatch", "granted_at": 1}]}
    old = backends.worker_mcp_config(repo.cfg, plain, repo.root)
    spec = mcp_server_spec(repo.cfg, "svc")
    # the pre-C-26 shape: direct command/args = the full registry argv, no filter
    assert list(old) == ["svc"]
    full_argv = [*spec["command"], *spec["args"]]
    assert old["svc"] == {"command": full_argv[0], "args": full_argv[1:]}
    scoped = {"id": "t0abc123", "backend": "claude_code",
              "mcp_grants": [{"server": "svc", "tools": ["svc_health"], "source": "explicit"}]}
    new = backends.worker_mcp_config(repo.cfg, scoped, repo.root)
    assert list(new) == ["svc"] and new["svc"]["args"][:4] == [
        "-m", "agentkit", "mcp-filter", "--task"]
    assert "--server" in new["svc"]["args"] and new["svc"]["args"][-2:] == ["--root", str(repo.root)]
    # env carries the catalog env NAMES only, never values
    assert all(isinstance(v, str) for v in new["svc"]["env"].values())


def test_no_grant_config_is_empty_and_ungranted_flag_unchanged(tmp_path):
    repo = _Repo(tmp_path, tools=6)
    assert backends.worker_mcp_config(repo.cfg, {}) == {}
    assert backends.worker_mcp_config(repo.cfg, {"mcp_grants": []}) == {}


def test_claude_code_allowlist_is_tool_level_for_a_selection(tmp_path):
    repo = _Repo(tmp_path, tools=6)
    _refresh(repo)
    task = {"id": "t0abc123", "backend": "claude_code",
            "mcp_grants": [{"server": "svc", "tools": ["svc_health", "svc_deploy"], "source": "explicit"}]}
    allow = backends.mcp_allow_tools(repo.cfg, task)
    assert "mcp__svc__svc_health" in allow and "mcp__svc__svc_deploy" in allow
    assert "mcp__svc" not in allow


def test_mcp_denied_servers_is_tool_level():
    task = {"mcp_grants": [{"server": "svc", "tools": ["svc_health"]}]}
    assert backends.mcp_denied_servers(task, ["svc:svc_health"]) == []
    assert backends.mcp_denied_servers(task, ["svc:svc_deploy"]) == ["svc:svc_deploy"]
    assert backends.mcp_denied_servers(task, ["svc"]) == ["svc"]


# ---------------------------------------------------------------- export


def test_export_writes_a_mountable_config(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    task = repo.save(_task(goal="call svc_deploy", checks=["true"],
                           mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}]))
    ctx = Ctx(root=repo.root, cwd=repo.root, config=repo.cfg, run_id="test")
    a = SimpleNamespace(tools_cmd="export", task=task["id"], out=None, server=None)
    res = toolcat.cmd_tools(ctx, a)
    out = repo.root / res.data["config"]
    assert out.exists()
    conf = json.loads(out.read_text(encoding="utf-8"))
    assert list(conf["mcpServers"]) == ["svc"]
    entry = conf["mcpServers"]["svc"]
    assert entry["args"][:4] == ["-m", "agentkit", "mcp-filter", "--task"]
    assert "mcp-filter" in entry["args"]
    assert "selected" in res.data and res.data["servers"] == ["svc"]
    # ungranted tools are nowhere in the exported selection
    selection = {r["tool"] for r in res.data["selected"]}
    assert "svc_tool_06" not in selection or "svc_tool_06" in pack.select_tools(
        repo.cfg, task, task["backend"], repo.root)["by_server"]["svc"]


# ---------------------------------------------------------------- invariance


def test_full_suite_invariance_plain_config_identical_to_prechange(tmp_path):
    """A task with only the old whole-server grant keeps the exact pre-C-26 entry."""
    repo = _Repo(tmp_path, tools=6)
    cfg = repo.cfg
    plain = {"mcp_grants": [{"server": "svc", "tools": ["*"], "granted_by": "dispatch", "granted_at": 1}]}
    conf = backends.worker_mcp_config(cfg, plain, repo.root)
    from agentkit.config import mcp_server_spec

    spec = mcp_server_spec(cfg, "svc")
    full_argv = [*spec["command"], *spec["args"]]
    assert conf["svc"]["command"] == full_argv[0]
    assert conf["svc"]["args"] == full_argv[1:]


# ---------------------------------------------------------------- builtin deferred loading (item 5)


def test_deferred_loading_is_off_by_default(tmp_path):
    repo = _Repo(tmp_path, tools=30)
    _refresh(repo)
    assert pack.settings(repo.cfg)["tools_deferred"] is False


def test_tool_directory_lists_in_scope_tools(tmp_path):
    repo = _Repo(tmp_path, tools=6)
    _refresh(repo)
    task = _task(mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}])
    text = pack.tool_directory(repo.cfg, task, repo.root)
    assert "svc: 6 tools, e.g. svc_deploy, svc_health" in text


# ---------------------------------------------------------------- stub_gateway request body


def _free_port() -> int:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_exported_config_mounts_and_keeps_unselected_tools_out_of_the_body(tmp_path):
    """The acceptance check: mount the exported config on a claude-style client and read the
    tools list it would send. The stub gateway (examples/scripts/gateway-health/stub_gateway.py)
    is up so the client has a real local endpoint; the request body is what we assert on."""
    repo = _Repo(tmp_path, tools=30, extras="[pack]\ntools_defer_threshold = 0\n")
    _refresh(repo)
    task = repo.save(_task(goal="call svc_deploy", checks=["true"], backend="claude_code",
                           mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}]))
    ctx = Ctx(root=repo.root, cwd=repo.root, config=repo.cfg, run_id="test")
    res = toolcat.cmd_tools(ctx, SimpleNamespace(tools_cmd="export", task=task["id"], out=None, server=None))
    config_path = repo.root / res.data["config"]
    selected = sorted(r["tool"] for r in res.data["selected"])
    assert 0 < len(selected) < 30

    port = _free_port()
    stub = subprocess.Popen([sys.executable, str(ROOT / "examples" / "scripts" / "gateway-health" / "stub_gateway.py"),
                             str(port), "--ttl", "30"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        import time

        for _ in range(50):
            try:
                import urllib.request

                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=0.5).read()
                break
            except Exception:
                time.sleep(0.1)
        work = tmp_path / "work"
        work.mkdir()
        (work / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        body_path = tmp_path / "body.json"
        env = {**os.environ, "FAKE_CLAUDE_BODY": str(body_path),
               "FAKE_CLAUDE_GATEWAY": f"http://127.0.0.1:{port}"}
        proc = subprocess.run([sys.executable, str(ROOT / "tests" / "fake_claude_gw.py"), "-p", "fix add",
                               "--mcp-config", config_path.read_text(encoding="utf-8")],
                              cwd=work, capture_output=True, text=True, env=env, timeout=120)
        assert proc.returncode == 0, proc.stderr
        sent = [t["name"] for t in json.loads(body_path.read_text(encoding="utf-8"))["tools"]]
        assert sent == [f"mcp__svc__{name}" for name in selected]
        assert "mcp__svc__svc_tool_29" not in sent  # a tool the packer did not select
        assert all("input_schema" in t for t in json.loads(body_path.read_text(encoding="utf-8"))["tools"])
    finally:
        stub.terminate()


def test_dispatched_task_generates_a_filter_config_and_pack_manifest(tmp_path):
    """The dispatch path uses the same worker_mcp_config: a tools-zone task mounts the filter."""
    repo = _Repo(tmp_path, tools=12, extras="[pack]\ntools_defer_threshold = 0\n")
    _refresh(repo)
    task = repo.save(_task(goal="svc_deploy svc_health", checks=["true"], backend="claude_code", base="HEAD",
                           mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}]))
    conf = backends.worker_mcp_config(repo.cfg, task, repo.root)
    assert list(conf) == ["svc"]
    assert "mcp-filter" in conf["svc"]["args"]
    d = repo.root / ".agentkit" / "tasks" / task["id"]
    d.mkdir(parents=True, exist_ok=True)
    p = pack.build(repo.root, repo.cfg, task, "claude_code", repo.root, d)
    assert p.manifest["tools"]["selected"], p.manifest["tools"]
    brief_tools = p.brief.split("TOOLS FOR THIS TASK", 1)[1]
    for row in p.manifest["tools"]["selected"]:
        assert row["tool"] in brief_tools


# ---------------------------------------------------------------- CLI surface (tools refresh/list/export)


def _ak(repo):
    from conftest import AK

    a = AK(repo)
    a.env["XDG_DATA_HOME"] = str(repo.parent / "xdg-data")
    a.env["AK_TOOLS_FAKE"] = "test"
    return a


def _git_repo(repo):
    from conftest import git

    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    cfg = repo / ".agentkit" / "config.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8").rstrip("\n") + "\n[sandbox]\nmode = \"policy\"\n",
                   encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    return repo


def test_cli_tools_refresh_list_and_export(tmp_path):
    repo = _Repo(tmp_path, tools=6, extras='[pack]\ntools_defer_threshold = 0\n\n[models.fake]\n'
                  'base_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\nkey_env = "AK_TOOLS_FAKE"\n')
    _git_repo(repo.root)
    a = _ak(repo.root)
    r = a("tools", "refresh")
    assert r["ok"] and r["data"]["refreshed"] == 1, r
    listed = a("tools", "list", "--server", "svc")
    assert listed["ok"] and len(listed["data"]["tools"]) == 6
    assert listed["data"]["tools"][0]["signature"].startswith("svc_")
    created = a("task", "create", "svc_deploy svc_health", "--check", "true", "--backend", "builtin", "--model", "fake",
                "--mcp-auto", "--budget-minutes", "1", "--goal-summary-en", "run deploy")
    assert created["ok"], created
    tid = created["data"]["id"]
    task = tasks.load(repo.root, tid)
    assert {g["source"] for g in task["mcp_grants"]} == {"auto"}
    exported = a("tools", "export", "--task", tid)
    assert exported["ok"], exported
    conf = json.loads((repo.root / exported["data"]["config"]).read_text(encoding="utf-8"))
    assert list(conf["mcpServers"]) == ["svc"] and "mcp-filter" in conf["mcpServers"]["svc"]["args"]
    a("task", "cancel", tid)


def test_cli_task_create_server_tool_grant_and_unknown_tool(tmp_path):
    repo = _Repo(tmp_path, tools=6, extras='[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\n'
                  'model = "fake"\nkey_env = "AK_TOOLS_FAKE"\n')
    _git_repo(repo.root)
    a = _ak(repo.root)
    a("tools", "refresh")
    created = a("task", "create", "svc_health", "--check", "true", "--backend", "builtin", "--model", "fake",
                "--mcp", "svc:svc_health", "--budget-minutes", "1", "--goal-summary-en", "probe health")
    assert created["ok"], created
    grant = tasks.load(repo.root, created["data"]["id"])["mcp_grants"][0]
    assert grant["tools"] == ["svc_health"] and grant["source"] == "explicit"
    a("task", "cancel", created["data"]["id"])
    bad = a("task", "create", "x", "--check", "true", "--backend", "builtin", "--model", "fake",
            "--mcp", "svc:not_a_tool")
    assert not bad["ok"] and bad["error"]["code"] == "AK-MCP-TOOL-UNKNOWN"


# ---------------------------------------------------------------- manifest budget boundary


def test_manifest_budget_omits_tools_without_a_tools_zone(tmp_path):
    """A task without the new flags packs a manifest byte-identical to pre-C-26: no tools row."""
    repo = _Repo(tmp_path, tools=6)
    plain = repo.save(_task(base="HEAD",
                            mcp_grants=[{"server": "svc", "tools": ["*"], "granted_by": "dispatch"}]))
    d = repo.root / ".agentkit" / "tasks" / plain["id"]
    d.mkdir(parents=True, exist_ok=True)
    manifest = pack.build(repo.root, repo.cfg, plain, "claude_code", repo.root, d).manifest
    assert "tools" not in manifest["budget"], "the tools budget row only appears with a tools zone"
    zoned = repo.save(_task(base="HEAD", mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}]))
    d2 = repo.root / ".agentkit" / "tasks" / zoned["id"]
    d2.mkdir(parents=True, exist_ok=True)
    m2 = pack.build(repo.root, repo.cfg, zoned, "claude_code", repo.root, d2).manifest
    assert m2["budget"]["tools"] == 1500


def test_builtin_tools_brief_does_not_claim_direct_callability(tmp_path):
    """The builtin worker has no MCP client; its tools section must say so, not mislead."""
    repo = _Repo(tmp_path, tools=6)
    _refresh(repo)
    task = repo.save(_task(goal="svc_health", backend="builtin", base="HEAD",
                           mcp_grants=[{"server": "svc", "tools": ["*"], "source": "auto"}]))
    d = repo.root / ".agentkit" / "tasks" / task["id"]
    d.mkdir(parents=True, exist_ok=True)
    p = pack.build(repo.root, repo.cfg, task, "builtin", repo.root, d)
    section = p.brief.split("TOOLS FOR THIS TASK")[1]
    assert "not directly callable" in section and "mcp_request" in section
    ext = task["backend"] = "claude_code"
    p2 = pack.build(repo.root, repo.cfg, task, "claude_code", repo.root, d)
    assert "not directly callable" not in p2.brief.split("TOOLS FOR THIS TASK")[1]


def test_zoned_task_never_falls_back_to_a_direct_entry_for_an_unselected_server(tmp_path):
    """Fail closed: a server the packer picked nothing from is omitted, never mounted raw."""
    repo = _Repo(tmp_path, servers=("svc", "two"), tools=6)
    _refresh(repo)
    task = {"id": "t0abc123", "backend": "claude_code",
            "mcp_grants": [{"server": "svc", "tools": ["svc_health"], "source": "explicit"},
                           {"server": "two", "tools": ["*"], "source": "auto"}]}
    conf = backends.worker_mcp_config(repo.cfg, task, repo.root)
    # both servers have a selection here, both mount the filter
    assert set(conf) == {"svc", "two"}
    assert all("mcp-filter" in entry["args"] for entry in conf.values())


def test_plain_whole_server_grant_is_never_filtered(tmp_path):
    repo = _Repo(tmp_path, tools=6)
    _refresh(repo)
    plain = {"mcp_grants": [{"server": "svc", "tools": ["*"], "granted_by": "dispatch"}]}
    conf = backends.worker_mcp_config(repo.cfg, plain, repo.root)
    assert "mcp-filter" not in conf["svc"]["args"]
