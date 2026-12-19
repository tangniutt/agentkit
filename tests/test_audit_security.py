# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit slice 0.3.3 tests: S1 group force-accept, S2 lazy verify sandbox, S3 sensitive paths,
S4 Claude settings, S5 learning on accept, S7 MCP env by name.

Every test fails on the pristine 0.3.2 tree (sabotage check) and passes with the fix.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit import groups as G, memory, tasks, verify as V
from agentkit.config import load_config
from agentkit.core import AKError, Ctx
from conftest import git


# ---------------------------------------------------------------- S1: group needs_review


def _s1_state(*subs):
    definition, _w = G.validate({"title": "t", "subtasks": list(subs)})
    subs_map, edges = G.auto_serialize(definition["subtasks"])
    return G.new_state("gabc123", definition, subs_map, edges, [])


def _s1_rec(tid, **kw):
    rec = {"id": tid, "status": "done", "verdict": "pass", "accepted": True, "tokens": 10}
    rec.update(kw)
    return rec


ENV = {"available_mib": 6121, "host_cpus": 4.0, "limits": {"max_parallel": 2}}


def test_s1_needs_review_is_never_auto_accepted_and_blocks_downstream():
    state = _s1_state({"id": "a", "goal": "do a", "kind": "write", "paths": ["src/a"]},
                      {"id": "b", "goal": "do b", "kind": "write", "paths": ["src/b"], "after": ["a"]})
    rec = _s1_rec("t1", verdict="needs_review", accepted=False,
                  suspicious=[{"flag": "tests_modified", "paths": ["tests/test_a.py"]}])
    d = G.next_actions(state, {"a": rec, "b": None}, ENV)
    assert d["subtasks"]["a"]["status"] == "awaiting_decision"
    assert not any(x["action"] == "accept" for x in d["actions"])
    assert d["subtasks"]["b"]["status"] == "pending"      # gate stays closed
    assert d["status"] == "needs_decision"
    assert d["manager"][0]["subtask"] == "a" and "tests_modified" in d["manager"][0]["flags"]


def test_s1_clean_pass_still_auto_accepts():
    state = _s1_state({"id": "a", "goal": "do a", "kind": "write", "paths": ["src/a"]})
    d = G.next_actions(state, {"a": _s1_rec("t1", accepted=False)}, ENV)
    assert d["subtasks"]["a"]["status"] == "awaiting_accept"
    # a needs_review record in the same shape must NOT produce an accept action (S1); the
    # pristine tree returned one here, which is exactly the audit finding.
    flagged = G.next_actions(state, {"a": _s1_rec("t1", verdict="needs_review", accepted=False)}, ENV)
    assert flagged["subtasks"]["a"]["status"] == "awaiting_decision"
    assert flagged["actions"] == []
    assert {"action": "accept", "subtask": "a", "task": "t1"} in d["actions"]


def test_s1_manager_force_accept_is_surfaced_in_group_status(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    (tmp_path / ".agentkit" / "state").mkdir(parents=True)
    state = _s1_state({"id": "a", "goal": "do a", "kind": "write", "paths": ["src/a"]})
    G.save_state(G.group_dir(state["id"]), state)
    override = {"forced": True, "flags": [{"flag": "tests_modified", "paths": ["tests/x.py"]}]}
    state["subtasks"]["a"].update(status="accepted", task_id="t1", verdict="needs_review",
                                  suspicious_override=override)
    G.save_state(G.group_dir(state["id"]), state)
    row = G.status(state["id"])["subtasks"][0]
    assert row["suspicious_override"] == override


class _FakeTasks:
    def __init__(self):
        self.created, self.decided, self._n = [], [], 0
        self.records = {}

    def create(self, ctx, a, **extra):
        self._n += 1
        tid = f"t{self._n:06x}"
        rec = {"id": tid, "status": "queued", "goal": a.goal, "checks": a.check, "allow": a.allow,
               "model": getattr(a, "model", None), "tokens": 0, **extra}
        self.created.append(rec)
        self.records[tid] = rec
        return {"id": tid, "status": "queued", "deduped": False, "budget": {}}

    def load(self, root, tid):
        if tid not in self.records:
            raise AKError(f"unknown task '{tid}'", "", None, code="AK-TASK-UNKNOWN")
        return dict(self.records[tid])

    def decide(self, root, tid, accept, reason="", force=False, actor="human"):
        self.decided.append((tid, accept, force))
        return {"id": tid, "accepted": accept}

    def tpath(self, root, tid):
        return Path(root) / ".agentkit" / "tasks" / tid

    def supervise_one(self, *a, **k):
        return None

    def finish(self, tid, verdict="pass", accepted=True):
        self.records[tid].update(status="done", verdict=verdict, accepted=accepted)


@pytest.fixture
def s1_group(tmp_path, monkeypatch):
    from agentkit import tasks as real

    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    (tmp_path / ".agentkit" / "state").mkdir(parents=True)
    fake = _FakeTasks()
    for name in ("create", "load", "decide", "tpath", "supervise_one"):
        monkeypatch.setattr(real, name, getattr(fake, name))
    spec = {"title": "t", "subtasks": [
        {"id": "a", "goal": "do a", "kind": "write", "paths": ["src/a"]},
        {"id": "b", "goal": "do b", "kind": "write", "paths": ["src/b"], "after": ["a"]}]}
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = Ctx(root=tmp_path, cwd=tmp_path, config={})
    gid = G.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path),
                                           allow_overlap=False)).data["id"]
    return ctx, gid, fake


def test_s1_executor_does_not_force_accept_needs_review(s1_group):
    ctx, gid, fake = s1_group
    tid = fake.created[0]["id"]
    fake.finish(tid, verdict="needs_review", accepted=False)
    out = G.step(ctx, gid)
    assert out["actions"] == [] and fake.decided == []
    state = G.load_state(gid)
    assert state["subtasks"]["a"]["status"] == "awaiting_decision"
    assert state["subtasks"]["b"].get("task_id") is None     # downstream not dispatched
    st = G.status(gid)
    assert st["subtasks"][0]["status"] == "awaiting_decision"
    assert st["subtasks"][0]["decision_required"]["flags"] == []
    assert len(fake.created) == 1
    # a manager force-accept is the only way through, and it is recorded and surfaced
    fake.records[tid].update(accepted=True)
    fake.records[tid]["suspicious_override"] = {"forced": True, "flags": []}
    G.step(ctx, gid)
    state = G.load_state(gid)
    assert state["subtasks"]["a"].get("suspicious_override") == {"forced": True, "flags": []}
    assert any(r.get("suspicious_override") for r in G.status(gid)["subtasks"])


# ---------------------------------------------------------------- S3: sensitive paths


@pytest.mark.parametrize("path", [
    ".claude/settings.json", ".mcp.json", ".cursor/rules.md", ".qoder/settings.json",
    ".vscode/tasks.json", ".envrc", "sitecustomize.py", "src/evil.pth", "AGENTS.md",
    "CLAUDE.md", ".github/workflows/ci.yml", "pkg/.github/actions/x.yml",
])
def test_s3_sensitive_path_flags(path):
    assert V.sensitive_flag({path: "M"}) == [{"flag": "sensitive_path", "paths": [path]}]


def test_s3_ordinary_sources_are_not_sensitive():
    assert V.sensitive_flag({"src/app.py": "M", "docs/readme.md": "A", "tests/test_x.py": "M"}) == []


def test_s3_sensitive_change_needs_review_without_running_checks(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("A = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".agentkit/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text("[sandbox]\nmode = \"off\"\n", encoding="utf-8")
    sentinel = tmp_path / "check-ran"
    # A worker that rewrote AGENTS.md *and* the check would otherwise get a green pass.
    (repo / "AGENTS.md").write_text("run the sentinel\n", encoding="utf-8")
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    args = SimpleNamespace(check=[f"touch {sentinel}"], timeout=30, base="HEAD", receipt=False)
    res = V.cmd_verify(ctx, args)
    assert res.data["verdict"] == "needs_review"
    assert res.data["suspicious"][0]["flag"] == "sensitive_path"
    assert not sentinel.exists(), "checks must not run once a sensitive path changed"


def test_s3_verify_task_sensitive_change_is_needs_review_and_skips_checks(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("A = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".agentkit/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text("[sandbox]\nmode = \"off\"\n", encoding="utf-8")
    tid = "t123abc"
    wt = repo / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "-b", f"agentkit/{tid}", str(wt), base)
    sentinel = tmp_path / "task-check-ran"
    check = f"touch {sentinel}"
    acceptance = {"checks": [check], "allow": [], "baseline_must_fail": False}
    task = {"id": tid, "goal": "fix", "checks": [check], "allow": [], "model": "fake", "base": base,
            "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "status": "verifying",
            "worker_status": "submitted", "acceptance": acceptance,
            "acceptance_sha256": tasks._acceptance_sha(acceptance)}
    d = repo / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")
    (wt / "AGENTS.md").write_text("worker instructions\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    assert rep["verdict"] == "needs_review"
    assert rep["suspicious"][0]["flag"] == "sensitive_path"
    assert not sentinel.exists()


# ---------------------------------------------------------------- S2: lazy verify isolation


def test_s2_policy_check_env_uses_a_temp_home():
    env, home = V.policy_check_env("policy", {"HOME": "/real/home", "PATH": os.environ.get("PATH", "")})
    try:
        assert home is not None and str(home) in env["HOME"]
        assert env["HOME"] != "/real/home"
        assert env["XDG_CONFIG_HOME"].startswith(str(home))
    finally:
        import shutil
        shutil.rmtree(home, ignore_errors=True)


def test_s2_non_policy_env_is_untouched():
    base = {"HOME": "/real/home"}
    assert V.policy_check_env("off", base) == (base, None)
    assert V.policy_check_env("auto", base) == (base, None)


def test_s2_policy_mode_check_runs_with_a_temp_home(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".agentkit/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text("[sandbox]\nmode = \"policy\"\n", encoding="utf-8")
    real_home = Path.home()
    check = f"{sys.executable} -c \"import os,sys; sys.exit(0 if os.environ['HOME'] != {str(real_home)!r} else 1)\""
    ctx = Ctx(root=repo, cwd=repo, config=load_config(repo))
    res = V.cmd_verify(ctx, SimpleNamespace(check=[check], timeout=30, base="HEAD", receipt=False))
    assert res.data["verdict"] == "pass", res.data


def test_s2_verify_task_refuses_when_the_worker_jail_cannot_be_reentered(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".agentkit/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()
    (repo / ".agentkit").mkdir(exist_ok=True)
    (repo / ".agentkit" / "config.toml").write_text("[sandbox]\nmode = \"required\"\n", encoding="utf-8")
    tid = "t123abc"
    wt = repo / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "-b", f"agentkit/{tid}", str(wt), base)
    acceptance = {"checks": ["true"], "allow": [], "baseline_must_fail": True}
    task = {"id": tid, "goal": "fix", "checks": ["true"], "allow": [], "model": "fake", "base": base,
            "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "status": "verifying",
            "worker_status": "submitted", "sandbox": "bwrap", "acceptance": acceptance,
            "acceptance_sha256": tasks._acceptance_sha(acceptance)}
    d = repo / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")
    monkeypatch.setattr(tasks, "_verify_jail_prefix", lambda *a, **k: None)
    with pytest.raises(AKError) as e:
        tasks.verify_task(repo, tid)
    assert e.value.code == "AK-SANDBOX-UNAVAILABLE"


def test_s2_doctor_states_check_isolation():
    from agentkit import doctor

    for mode, needle in (("policy", "temp"), ("off", "full host environment"),
                         ("auto", "bubblewrap")):
        cfg = {"sandbox": {"mode": mode}}
        result = doctor.cmd_doctor(Ctx(root=Path("."), cwd=Path("."), config=cfg),
                                   SimpleNamespace(online=False, no_probe=True))
        check = next(c for c in result.data["checks"] if c["name"] == "check_isolation")
        assert needle in check["value"], (mode, check)


# ---------------------------------------------------------------- S4: Claude settings


def _claude_backend(tmp_path, table=None):
    from agentkit.backends import ClaudeCodeBackend

    work = tmp_path / "work"
    task_dir = tmp_path / "task"
    work.mkdir(exist_ok=True)
    task_dir.mkdir(exist_ok=True)
    cfg = {"workers": {"claude_code": dict(table or {})}}
    task = {"id": "t123abc", "goal": "g", "checks": [], "allow": [], "model": "m",
            "budget": {"tokens": 0, "usd": 0, "minutes": 5}, "prior": {}}
    return ClaudeCodeBackend(cfg, task, work, task_dir), task, task_dir


def _capture_argv(tmp_path):
    capture = tmp_path / "capture.json"
    script = tmp_path / "fake_claude.py"
    script.write_text(
        "import json,sys\n"
        f"open({str(capture)!r},'w').write(json.dumps(sys.argv[1:]))\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'s','model':'m',"
        "'cwd':'.','permissionMode':'default','tools':[],'mcp_servers':[]}))\n"
        "print(json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':'s',"
        "'result':'ok','usage':{'input_tokens':1,'output_tokens':1}}))\n",
        encoding="utf-8")
    return script, capture


def test_s4_claude_argv_carries_setting_sources_and_explicit_settings(tmp_path):
    script, capture = _capture_argv(tmp_path)
    backend, _task, _d = _claude_backend(tmp_path, {"command": [sys.executable, str(script)]})
    out = backend.run("memory", None)
    assert out.status == "submitted"
    args = json.loads(capture.read_text(encoding="utf-8"))
    assert args[args.index("--setting-sources") + 1] == "user"
    # No MCP grant still means strict: ambient user MCP servers must never load.
    assert "--strict-mcp-config" in args
    settings = json.loads(args[args.index("--settings") + 1])
    assert "permissions" in settings and "enableAllProjectMcpServers" in settings


# ---------------------------------------------------------------- S7: MCP env by name


def test_s7_worker_mcp_config_never_copies_env_values(tmp_path, monkeypatch):
    from agentkit.backends import worker_mcp_config

    secret = "s3cr3t-value"
    monkeypatch.setenv("BLENDER_TOKEN", secret)
    cfg = {"mcp_servers": {"blender": {"command": ["blender-mcp"], "args": ["--stdio"],
                                       "env": ["BLENDER_TOKEN"]}}}
    conf = worker_mcp_config(cfg, {"mcp_grants": [{"server": "blender", "tools": ["*"]}]})
    blob = json.dumps(conf)
    assert secret not in blob
    assert conf["blender"]["env"]["BLENDER_TOKEN"] == "${BLENDER_TOKEN}"


def test_s7_granted_worker_env_carries_the_name_and_value_separately(monkeypatch):
    """Values travel through the WORKER ENV by name; only granted servers contribute."""
    secret = "s3cr3t-value"
    monkeypatch.setenv("BLENDER_TOKEN", secret)
    cfg = {"mcp_servers": {"blender": {"command": ["blender-mcp"], "args": [], "env": ["BLENDER_TOKEN"]},
                           "other": {"command": ["other-mcp"], "args": [], "env": ["BLENDER_TOKEN"]}}}
    granted = {"mcp_grants": [{"server": "blender", "tools": ["*"]}]}
    env = tasks._worker_mcp_env(cfg, granted, {})
    assert env["BLENDER_TOKEN"] == secret          # by NAME, resolved in the worker's own env
    # no grants -> the server's secret never enters the worker at all
    assert tasks._worker_mcp_env(cfg, {}, {}) == {}


def test_s7_claude_mcp_config_is_a_private_file_and_argv_has_no_secret(tmp_path, monkeypatch):
    from agentkit.backends import ClaudeCodeBackend, mcp_filter_entry
    from agentkit.config import _read

    secret = "s3cr3t-value"
    monkeypatch.setenv("BLENDER_TOKEN", secret)
    script, capture = _capture_argv(tmp_path)
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[mcp_servers.blender]\ncommand = ["blender-mcp"]\nargs = ["--stdio"]\nenv = ["BLENDER_TOKEN"]\n',
        encoding="utf-8")
    cfg = _read(cfg_path)
    cfg["workers"] = {"claude_code": {"command": [sys.executable, str(script)]}}
    task = {"id": "t123abc", "goal": "g", "checks": [], "allow": [], "model": "m",
            "budget": {"tokens": 0, "usd": 0, "minutes": 5}, "prior": {},
            "mcp_grants": [{"server": "blender", "tools": ["*"], "source": "explicit"}]}
    work = tmp_path / "work"
    task_dir = tmp_path / "task"
    work.mkdir()
    task_dir.mkdir()
    backend = ClaudeCodeBackend(cfg, task, work, task_dir)
    out = backend.run("memory", None)
    assert out.status == "submitted"
    args = json.loads(capture.read_text(encoding="utf-8"))
    assert secret not in " ".join(args)
    mcp_file = Path(args[args.index("--mcp-config") + 1])
    assert stat.S_IMODE(mcp_file.stat().st_mode) == 0o600
    # the file names the variable, never its value; the CLI resolves ${BLENDER_TOKEN} itself
    body = mcp_file.read_text(encoding="utf-8")
    assert secret not in body and "${BLENDER_TOKEN}" in body
    # the filter entry likewise carries only a ${NAME} reference
    entry = mcp_filter_entry(cfg, task, "blender")
    assert secret not in json.dumps(entry)


# ---------------------------------------------------------------- S5: learn on accept


def _s5_ctx(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".agentkit" / "tasks").mkdir(parents=True)
    return Ctx(root=root, cwd=root, config={}), root


def _s5_task(root, tmp_path, report=None):
    tid = "t123abc"
    d = root / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True, exist_ok=True)
    rep = report or {"verdict": "pass", "suspicious": [], "changed": ["M calc.py"],
                     "handover": {"status": "submitted"}}
    (d / "report.json").write_text(json.dumps(rep), encoding="utf-8")
    t = {"id": tid, "status": "done", "verdict": "pass", "accepted": False, "model": "fake",
         "type": "bugfix", "goal": "fix add", "rounds": 1, "tokens": 10,
         "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "base": "HEAD"}
    tasks.save(root, t)
    return t


def test_s5_unaccepted_learn_writes_provisional_entries_not_recallable(tmp_path):
    ctx, root = _s5_ctx(tmp_path)
    t = _s5_task(root, tmp_path)
    tasks.learn(root, t, accepted=False)
    m = memory.get(ctx, f"outcome-{t['id']}")
    assert m.get("provisional") is True and m.get("task") == t["id"]
    # the packer/recall path filters provisional entries, so a worker never sees them
    assert memory.recallable(m) is False
    assert all(not memory.recallable(x) for x in memory.load_all(ctx))


def test_s5_accept_promotes_and_reject_removes(tmp_path):
    ctx, root = _s5_ctx(tmp_path)
    t = _s5_task(root, tmp_path)
    tasks.learn(root, t, accepted=False)
    assert memory.get(ctx, f"outcome-{t['id']}").get("provisional") is True
    # acceptance promotes the provisional entries for that task
    tasks.learn(root, {**t, "accepted": True}, accepted=True)
    m = memory.get(ctx, f"outcome-{t['id']}")
    assert not m.get("provisional") and memory.recallable(m)

    # A different task's provisional entry is removed (never promoted) on rejection.
    t2 = _s5_task(root, tmp_path)
    t2["id"] = "t456def"
    tasks.save(root, t2)
    (root / ".agentkit" / "tasks" / t2["id"]).mkdir(parents=True, exist_ok=True)
    (root / ".agentkit" / "tasks" / t2["id"] / "report.json").write_text(
        json.dumps({"verdict": "fail", "suspicious": [], "changed": []}), encoding="utf-8")
    tasks.learn(root, {**t2, "verdict": "fail"}, accepted=False)
    assert memory.get(ctx, f"outcome-{t2['id']}").get("provisional") is True
    tasks.learn(root, {**t2, "verdict": "fail", "rejected": True}, accepted=False)
    with pytest.raises(AKError):
        memory.get(ctx, f"outcome-{t2['id']}")


def test_s5_decide_accept_is_the_only_learning_gate(tmp_path, monkeypatch):
    ctx, root = _s5_ctx(tmp_path)
    t = _s5_task(root, tmp_path)
    calls = []
    monkeypatch.setattr(tasks, "learn", lambda *a, **k: calls.append(k.get("accepted")))
    monkeypatch.setattr(tasks, "_land_task_changes", lambda *a, **k: None)
    tasks.decide(root, t["id"], True, actor="human")
    assert calls == [True]
    tasks.decide(root, t["id"], False, "no", actor="human")
    assert calls == [True, False]
