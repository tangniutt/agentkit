# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP2: script grants reach workers.

Grant (`task create --script`) -> consumption (builtin tool / `script-mcp` shim) -> the
verified-only, hash-pinned check at call time. The refusal tests are the point of the
slice: ungranted, no-longer-verified, and one-byte-changed scripts must never execute.
"""
import json
import os
import subprocess
import sys

import pytest

from agentkit import scripts, tasks
from agentkit.backends import worker_mcp_config
from agentkit.core import AKError, Ctx
from conftest import git

pytestmark = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")

GOOD = '''import json, sys
req = json.loads(sys.argv[1] if len(sys.argv) > 1 else "{}")
code = int(req.get("status", 0))
out = {"healthy": code == 200, "status": code, "action": "none" if code == 200 else "restart"}
print(json.dumps(out))
if code != 200 and req.get("strict"):
    print("endpoint down", file=sys.stderr)
    sys.exit(1)
'''
FIXTURES = [
    {"name": "up-200", "kind": "success", "input": {"status": 200},
     "check": {"stdout": {"healthy": True, "action": "none"}}},
    {"name": "edge-down", "edge": True, "kind": "success", "input": {"status": 503},
     "check": {"stdout": {"healthy": False, "action": "restart"}}},
    {"name": "strict-fails", "kind": "failure", "input": {"status": 502, "strict": True},
     "check": {"exit_nonzero": True, "stdout_contains": "restart"}},
]
CHECK = f"{sys.executable} -m pytest -q -p no:cacheprovider tests"


def _store(repo, name="health", source=GOOD):
    """propose -> fixtures -> fixture verify -> store, through the real code path."""
    (repo / "proposals").mkdir(parents=True, exist_ok=True)
    (repo / "proposals" / f"{name}.py").write_text(source, encoding="utf-8")
    # --fixtures names the PARENT: the loader reads <parent>/fixtures (same as the CLI)
    fx = repo / "proposals" / f"{name}-fx"
    (fx / "fixtures").mkdir(parents=True, exist_ok=True)
    for i, item in enumerate(FIXTURES):
        (fx / "fixtures" / f"{i}-{item['name']}.json").write_text(json.dumps(item), encoding="utf-8")
    ctx = Ctx(root=repo, cwd=repo, config={}, run_id="test")
    from types import SimpleNamespace

    a = SimpleNamespace(name=name, file=str(repo / "proposals" / f"{name}.py"), purpose="probe an endpoint",
                        input=["status:int"], output=["healthy:bool"], from_=["t0123abcd"], fixtures=str(fx),
                        script_cmd="store")
    result = scripts.cmd_script(ctx, a)
    assert result.data["stored"] and result.data["status"] == "verified", result.data
    return result.data["path"]


def _project(repo, ak, fake):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (repo / ".gitignore").write_text("__pycache__/\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    ak.env["FAKE_KEY"] = "fk-" + "x" * 20
    assert ak("model", "add", "fake", "--base-url", fake.url, "--key-env", "FAKE_KEY",
              "--price-in", "1", "--price-out", "2", "--context", "32000")["ok"]
    p = repo / ".agentkit" / "config.toml"
    p.write_text(p.read_text().rstrip("\n") + "\n[worker]\nbackoff_s = 0.05\n[sandbox]\nmode = \"policy\"\n")
    _store(repo)


def _task(repo, *names, tid="t0abc123"):
    return {"id": tid, "goal": "g", "checks": ["true"], "allow": [], "model": "fake", "budget": {},
            "script_grants": [{"script": n, "granted_by": "dispatch", "granted_at": 1, "sha256": _sha(repo, n)}
                              for n in names]}


def _sha(repo, name):
    return scripts._sha((scripts.script_dir(repo, name) / "script.py").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- grant entry point


def test_task_create_records_script_grants(ak, repo, fake):
    _project(repo, ak, fake)
    r = ak("task", "create", "check [GRANT]", "--check", CHECK, "--script", "health", "--budget-minutes", "1")
    assert r["ok"], r
    assert r["data"]["script_grants"] == ["health"]
    task = tasks.load(repo, r["data"]["id"])
    grant = task["script_grants"][0]
    assert grant["script"] == "health" and grant["granted_by"] == "dispatch"
    assert grant["sha256"] == _sha(repo, "health")
    st = ak("task", "status", r["data"]["id"])["data"]
    assert st["script_grants"] == ["health"]
    ak("task", "cancel", r["data"]["id"])


def test_create_refuses_unknown_and_unverified_scripts(ak, repo, fake):
    _project(repo, ak, fake)
    r = ak("task", "create", "x [BADGRANT]", "--check", CHECK, "--script", "ghost")
    assert not r["ok"] and r["error"]["code"] == "AK-SCRIPT-UNKNOWN"

    # a stored script invalidated by an edit (its metadata still exists, status is unverified)
    (repo / "proposals" / "v2.py").write_text(GOOD + "\n# edit\n", encoding="utf-8")
    assert ak("script", "edit", "health", "--file", "proposals/v2.py")["ok"]
    r = ak("task", "create", "x [BADGRANT]", "--check", CHECK, "--script", "health")
    assert not r["ok"] and r["error"]["code"] == "AK-SCRIPT-UNVERIFIED"
    assert not [t for t in tasks.all_tasks(repo) if t.get("script_grants")]


def test_grant_dedupes_and_keeps_name_validation(repo):
    _store(repo)
    grants = scripts.dispatch_script_grants({}, repo, ["health", "health"])
    assert [g["script"] for g in grants] == ["health"]
    with pytest.raises(AKError) as err:
        scripts.dispatch_script_grants({}, repo, ["Bad Name"])
    assert err.value.code == "AK-SCRIPT-NAME"


# ---------------------------------------------------------------- call-time refusals


def test_ungranted_script_is_refused_and_does_not_execute(repo, tmp_path):
    _store(repo)
    marker = tmp_path / "ran"
    # the marker write at module level runs only when the script is executed
    source = f"open({str(marker)!r}, 'a').write('ran')\n" + GOOD
    _store(repo, "marker", source)
    # verification ran the script for its fixtures: that is not the path under test
    assert marker.exists()
    marker.unlink()
    with pytest.raises(AKError) as err:
        scripts.run_granted(repo, {"id": "t0abc123"}, "marker", {"status": 200})
    assert err.value.code == "AK-SCRIPT-NOT-GRANTED"
    assert not marker.exists()


def test_granted_but_unverified_script_is_refused(repo, tmp_path):
    _store(repo)
    task = _task(repo, "health")
    assert scripts.run_granted(repo, task, "health", {"status": 200})["exit"] == 0
    # suspend happens between dispatch and the call: the grant must not outlive verification
    scripts.write_meta(repo, "health", {**scripts.read_meta(repo, "health"), "status": "suspended"})
    with pytest.raises(AKError) as err:
        scripts.run_granted(repo, task, "health", {"status": 200})
    assert err.value.code == "AK-SCRIPT-UNVERIFIED"


def test_one_byte_content_change_after_grant_is_refused(repo):
    _store(repo)
    task = _task(repo, "health")
    path = scripts.script_dir(repo, "health") / "script.py"
    text = path.read_text(encoding="utf-8")
    # keep meta.json untouched: only the content hash can catch this
    path.write_text(text.replace("code == 200", "code == 200 ", 1), encoding="utf-8")
    with pytest.raises(AKError) as err:
        scripts.run_granted(repo, task, "health", {"status": 200})
    assert err.value.code == "AK-SCRIPT-GRANT-MISMATCH"
    # re-verifying does not re-pin the old grant: the task must be dispatched again
    assert scripts.read_meta(repo, "health")["status"] == "verified"
    with pytest.raises(AKError) as again:
        scripts.run_granted(repo, task, "health", {"status": 200})
    assert again.value.code == "AK-SCRIPT-GRANT-MISMATCH"


def test_refusal_is_logged_with_a_stable_code(repo):
    _store(repo)
    path = scripts.script_dir(repo, "health") / "script.py"
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(AKError):
        scripts.run_granted(repo, _task(repo, "health", tid="t0abc123"), "health", {})
    events = [json.loads(line) for line in
              (repo / ".agentkit" / "logs" / "events-t0abc123.jsonl").read_text().splitlines()]
    calls = [e for e in events if e.get("event") == "script_call"]
    assert calls and calls[-1]["error_code"] == "AK-SCRIPT-GRANT-MISMATCH" and calls[-1]["ok"] is False


# ---------------------------------------------------------------- builtin worker consumption


class _ScriptClient:
    def __init__(self, calls):
        self.calls = list(calls)
        self.tools = None

    def chat(self, messages, tools=None, timeout=None, max_tokens=None):
        self.tools = tools
        step = self.calls.pop(0) if self.calls else [("finish", {"summary": "done"})]
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
            for i, (n, a) in enumerate(step)]}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def test_builtin_worker_gains_one_tool_per_granted_script_and_runs_it(repo, tmp_path):
    from agentkit.models import ModelSpec

    _store(repo)
    client = _ScriptClient([[("script__health", {"input": {"status": 503}})], [("finish", {"summary": "ok"})]])
    wt = repo / "wt"
    wt.mkdir()
    task = _task(repo, "health")
    worker = _task_worker(ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake"), wt, repo, task,
                          client=client)
    names = {t["function"]["name"] for t in worker.tools}
    assert "script__health" in names and "run" in names
    assert len([n for n in names if n.startswith("script__")]) == 1
    out = worker.run("")
    assert out.status == "submitted"
    result = json.loads([m for m in worker.messages if m.get("role") == "tool"][0]["content"])
    assert result["ok"] and result["data"]["output"] == {"healthy": False, "status": 503, "action": "restart"}
    assert result["data"]["tokens"] == 0


def test_hyphenated_script_tool_name_resolves_exactly(repo):
    from agentkit.worker import _norm_name

    _store(repo, "gateway-health")
    allowed = {"read", "script__gateway-health"}
    assert _norm_name("script__gateway-health", allowed) == "script__gateway-health"
    assert _norm_name("script__gateway_health", allowed) is None  # no silent alias of another script
    assert _norm_name("read", allowed) == "read" and _norm_name("bogus", allowed) is None


def test_builtin_worker_without_grants_has_no_script_tools(repo, tmp_path):
    from agentkit.models import ModelSpec

    _store(repo)
    client = _ScriptClient([[("finish", {"summary": "ok"})]])
    wt = repo / "wt"
    wt.mkdir()
    worker = _task_worker(ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake"), wt, repo,
                          {"id": "t0abc123", "goal": "g", "checks": [], "budget": {}}, client=client)
    worker.run("")
    assert not [t for t in worker.tools if t["function"]["name"].startswith("script__")]


def test_builtin_worker_script_call_wrong_args_and_refusals_are_tool_errors(repo, tmp_path):
    from agentkit.models import ModelSpec

    _store(repo)
    client = _ScriptClient([[("script__health", {"input": "not-an-object"})],
                            [("script__other", {})],
                            [("finish", {"summary": "ok"})]])
    wt = repo / "wt"
    wt.mkdir()
    worker = _task_worker(ModelSpec(name="fake", base_url="http://127.0.0.1:1/v1", model_id="fake"), wt, repo,
                          _task(repo, "health"), client=client)
    worker.run("")
    results = [json.loads(m["content"]) for m in worker.messages if m.get("role") == "tool"]
    assert not results[0]["ok"] and "JSON object" in results[0]["error"]["what"]
    # a tool name that was never offered is rejected before execution, not silently run
    assert not results[1]["ok"] and "unknown tool" in results[1]["error"]["why"].lower()


def _task_worker(spec, wt, root, task, client):
    from agentkit.worker import Worker

    events = []
    w = Worker(spec, wt, root, task, client=client, cfg={"backoff_s": 0, "explore_limit": 100},
               events=_Collect(events))
    client.tools_seen = None
    return w


class _Collect:
    def __init__(self, sink):
        self.sink = sink

    def emit(self, event, **extra):
        self.sink.append(event)


# ---------------------------------------------------------------- external backend consumption


def test_script_only_grant_yields_the_shim_server(repo):
    _store(repo)
    conf = worker_mcp_config({}, _task(repo, "health"), repo)
    assert list(conf) == ["agentkit_scripts"]
    entry = conf["agentkit_scripts"]
    assert entry["command"] == sys.executable
    assert entry["args"][:3] == ["-m", "agentkit", "script-mcp"]
    assert "--task" in entry["args"] and "t0abc123" in entry["args"]
    assert str(repo.resolve()) in entry["args"]


def test_no_script_grant_keeps_the_config_byte_identical(repo):
    _store(repo)
    # baseline: an MCP-only task and a bare task both keep today's shape
    assert worker_mcp_config({}, {"id": "t1"}) == {}
    assert worker_mcp_config({}, {"id": "t1", "script_grants": []}) == {}
    cfg = {"mcp_servers": {"blender": {"command": "blender-mcp", "args": ["--stdio"], "env": []}}}
    plain = worker_mcp_config(cfg, {"id": "t1", "mcp_grants": [{"server": "blender", "tools": ["*"]}]})
    assert plain == {"blender": {"command": "blender-mcp", "args": ["--stdio"]}}
    assert json.dumps(worker_mcp_config(cfg, {"id": "t1"}), separators=(",", ":")) == "{}"


def test_mcp_tool_check_knows_the_script_shim(repo):
    from agentkit.backends import _mcp_tool_allowed

    _store(repo)
    task = _task(repo, "health")
    assert _mcp_tool_allowed(task, "mcp__agentkit_scripts__script__health")
    assert not _mcp_tool_allowed(task, "mcp__agentkit_scripts__script__other")
    assert not _mcp_tool_allowed({"mcp_grants": []}, "mcp__agentkit_scripts__script__health")


def test_claude_code_invocation_is_unchanged_without_grants(tmp_path):
    from agentkit.backends import ClaudeCodeBackend

    (tmp_path / "task").mkdir()
    (tmp_path / "work").mkdir()
    cfg = {"workers": {"claude_code": {"command": [sys.executable, "-c", "pass"]}}}
    bare = ClaudeCodeBackend(cfg, {"id": "t1", "goal": "g", "budget": {}}, tmp_path / "work", tmp_path / "task")
    assert bare.mcp_servers == {}
    mcp_task = {"id": "t1", "goal": "g", "budget": {},
                "mcp_grants": [{"server": "blender", "tools": ["*"]}],
                "script_grants": [{"script": "health", "sha256": "x"}]}
    cfg["mcp_servers"] = {"blender": {"command": "blender-mcp", "args": [], "env": []}}
    both = ClaudeCodeBackend(cfg, mcp_task, tmp_path / "work", tmp_path / "task")
    assert list(both.mcp_servers) == ["blender", "agentkit_scripts"]


def test_claude_code_backend_accepts_enabled_shim_as_granted(tmp_path):
    from agentkit.backends import ClaudeCodeBackend

    (tmp_path / "task").mkdir()
    (tmp_path / "work").mkdir()
    cfg = {"workers": {"claude_code": {"command": [sys.executable, "-c", "pass"]}}}
    task = {"id": "t1", "goal": "g", "budget": {}, "script_grants": [{"script": "health", "sha256": "x"}]}
    backend = ClaudeCodeBackend(cfg, task, tmp_path / "work", tmp_path / "task")
    init = {"type": "system", "subtype": "init", "mcp_servers": [{"name": "agentkit_scripts"}]}
    assert backend._consume(init) is None and backend.initialized
    other = {"type": "system", "subtype": "init", "mcp_servers": [{"name": "agentkit_scripts"}, {"name": "other"}]}
    outcome = backend._consume(other)
    assert outcome is not None and outcome.code == "AK-CONFIG"


# ---------------------------------------------------------------- the shim itself


def _shim(repo, tid, messages):
    payload = "".join(json.dumps(m) + "\n" for m in messages)
    p = subprocess.run([sys.executable, "-m", "agentkit", "script-mcp", "--root", str(repo), "--task", tid],
                       input=payload, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return [json.loads(line) for line in p.stdout.splitlines() if line.strip()]


def _save_task(repo, task):
    tasks.save(repo, task)


def test_shim_lists_only_the_tasks_granted_scripts(repo):
    _store(repo)
    _store(repo, "other", GOOD.replace('"status": code', '"code": code'))
    _save_task(repo, {**_task(repo, "health"), "status": "paused"})
    out = _shim(repo, "t0abc123", [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
    assert [t["name"] for t in out[-1]["result"]["tools"]] == ["script__health"]


def test_shim_runs_a_granted_script(repo):
    _store(repo)
    _save_task(repo, {**_task(repo, "health"), "status": "paused"})
    out = _shim(repo, "t0abc123", [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": "script__health", "arguments": {"input": {"status": 503}}}}])
    result = out[0]["result"]
    assert not result["isError"] and result["structuredContent"]["output"]["action"] == "restart"


@pytest.mark.parametrize("case,code", [("ungranted", "AK-SCRIPT-NOT-GRANTED"),
                                       ("unverified", "AK-SCRIPT-UNVERIFIED"),
                                       ("changed", "AK-SCRIPT-GRANT-MISMATCH")])
def test_shim_refuses_non_granted_unverified_and_changed(repo, case, code):
    _store(repo)
    _store(repo, "other", GOOD.replace('"status": code', '"code": code'))
    task = {**_task(repo, "health"), "status": "paused"}
    _save_task(repo, task)
    name = "script__health"
    if case == "ungranted":
        name = "script__other"
    elif case == "unverified":
        scripts.write_meta(repo, "health", {**scripts.read_meta(repo, "health"), "status": "suspended"})
    else:
        path = scripts.script_dir(repo, "health") / "script.py"
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    out = _shim(repo, "t0abc123", [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": name, "arguments": {"input": {"status": 200}}}}])
    assert "error" in out[0] and out[0]["error"]["data"]["code"] == code


def test_shim_refuses_to_start_for_a_task_without_grants(repo, tmp_path):
    _store(repo)
    _save_task(repo, {"id": "t0abc123", "status": "paused", "goal": "g"})
    p = subprocess.run([sys.executable, "-m", "agentkit", "script-mcp", "--root", str(repo), "--task", "t0abc123"],
                       input="", capture_output=True, text=True, timeout=60)
    assert p.returncode == 2 and "no script grants" in p.stderr


# ---------------------------------------------------------------- end to end (builtin backend)


def test_end_to_end_builtin_dispatch_runs_the_granted_script(ak, repo, fake):
    _project(repo, ak, fake)
    fake.add("[WP2E2E]", [
        {"calls": [{"call": "script__health", "args": {"input": {"status": 503}}},
                   {"call": "edit", "args": {"path": "calc.py", "old": "a - b", "new": "a + b"}}]},
        {"call": "run", "args": {"command": CHECK}},
        {"call": "finish", "args": {"summary": "fixed and checked"}}])
    r = ak("task", "create", "fix add [WP2E2E]", "--check", CHECK, "--model", "fake", "--script", "health", "--budget-minutes", "2")
    assert r["ok"] and r["data"]["script_grants"] == ["health"]
    tid = r["data"]["id"]
    w = ak("task", "wait", tid, "--timeout", "120", "--no-report")
    assert w["data"]["done"], w
    report = ak("task", "report", tid, "--budget", "6000")["data"]
    assert report["script_grants"] == ["health"]
    events = [json.loads(line) for line in
              (repo / ".agentkit" / "logs" / f"events-{tid}.jsonl").read_text().splitlines()]
    calls = [e for e in events if e.get("event") == "script_call"]
    assert calls and calls[0]["name"] == "health" and calls[0]["ok"] is True
    # the tool result the model saw carried the script's output
    transcript = (repo / ".agentkit" / "tasks" / tid / "transcript.jsonl").read_text().splitlines()
    tools = [json.loads(line)["content"] for line in transcript if json.loads(line).get("role") == "tool"]
    first = json.loads(tools[0])
    assert first["ok"] and first["data"]["output"]["action"] == "restart"
