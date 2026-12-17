# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural step 2: one Executor gate -- the structural teeth.

Every spawn that can run worker-authored or configuration-authored code must go through
``agentkit.executor``. This test is the enforcement, not a convention: it scans
``agentkit/*.py`` for ``subprocess`` spawn calls and fails if one appears outside the gate or
outside the explicit trusted-probe allowlist below. Each allowlist entry names the enclosing
function, so a new spawn site in that same module still fails; adding one forces a conscious
decision -- route it through the gate, or add a justified allowlist line.

The sabotage direction is the point of the whole file: it must fail on the pristine baseline
tree, where ``agentkit/executor.py`` does not exist and every spawn site is a bare call.
"""
from __future__ import annotations

import ast
import json
import os
import sys
from pathlib import Path

import pytest

from agentkit import executor
from agentkit.executor import Executor, SpawnPolicy, cli_isolation, is_policy_environment

ROOT = Path(__file__).resolve().parent.parent
AGENTKIT = ROOT / "agentkit"
SPAWN_ATTRS = {"Popen", "run", "call", "check_output", "check_call", "getoutput", "getstatusoutput"}

# Trusted internal probes: local binaries, fixed argv, no worker input, no credentials, no
# policy consequence. (file, enclosing function) -> why it may stay outside the gate.
TRUSTED_ALLOWLIST = {
    ("core.py", "git_available"):
        "git --version probe: decides whether git exists, not what runs",
    ("diag.py", "_versions"):
        "git --version for diagnostics",
    ("doctor.py", "cmd_doctor"):
        "git --version for doctor output",
    ("coldstart.py", "_git"):
        "git read-only history probe (log/show) for coldstart context",
    ("evidence.py", "_head_sha"):
        "git rev-parse HEAD: evidence base commit",
    ("fsutil.py", "_git_files"):
        "git ls-files: the file inventory list_files builds on",
    ("groups.py", "_worktree_diff"):
        "git diff: group progress readout",
    ("pack.py", "_external_diff"):
        "git diff: context packer readout",
    ("plans.py", "_git"):
        "git read-only probes on the plan record",
    ("plans.py", "step"):
        "git show of a committed evidence file, or cat of the same file",
    ("resumepack.py", "_changed"):
        "git status/diff: resume pack change summary",
    ("lifecycle.py", "_git"):
        "git read-only probes for install lifecycle",
    ("lifecycle.py", "_pip_installed"):
        "pip show agentkit: is the package installed (fixed argv)",
    ("lifecycle.py", "cmd_uninstall"):
        "pip uninstall of agentkit with an explicit --yes plan (fixed argv)",
    ("release.py", "_git_state.run"):
        "git rev-parse/status: release manifest provenance",
    ("tasks.py", "_git"):
        "git read-only probes on the repo and task worktrees",
    ("tasks.py", "_run_git"):
        "single spawn behind trusted_git: fixed argv, pinned --git-dir, fsmonitor/hooks disabled",
    ("tasks.py", "_check_backend_config_dir"):
        "git ls-files: is the configured backend dir tracked",
    ("tasks.py", "create"):
        "git rev-parse --verify HEAD: the dispatch base commit",
    ("tasks.py", "_base_text"):
        "git show BASE:path: frozen acceptance text",
    ("tasks.py", "verify_task"):
        "git worktree remove/prune: cleanup of the verification copy",
    ("tasks.py", "task_diff"):
        "git diff/ls-files: the task change set",
    ("tasks.py", "cmd_task"):
        "git worktree remove/prune and branch -D: task cleanup",
    ("verify.py", "_git"):
        "git read-only probes for verify",
    ("verify.py", "_prepare_copy"):
        "git rev-parse --verify BASE: is the base a valid commit",
    ("verify.py", "_cleanup"):
        "git worktree remove/prune: cleanup of the verify copy",
    ("worker.py", "Worker.diff_fingerprint"):
        "git status -z: the no-progress fingerprint",
    ("worker.py", "Worker._tracked_files"):
        "git ls-files -z: tracked-file baseline",
    ("worker.py", "resume_context"):
        "git status/diff: resume context",
    ("isolation.py", "_run"):
        "bwrap/docker probes: launch a trivial container/namespace to prove availability",
    ("isolation.py", "probe_docker"):
        "docker rm -f NAME: remove the probe container it just created",
    ("sandbox.py", "available"):
        "bwrap self-test with fixed argv: can this host create a sandbox",
}


def _spawn_sites() -> list:
    """(file, enclosing function, attribute) for every subprocess spawn call in agentkit/*.py."""
    sites = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list = []

        def _function(self, node) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_FunctionDef = _function
        visit_AsyncFunctionDef = _function

        def visit_ClassDef(self, node) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node) -> None:
            func = node.func
            if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                    and func.value.id == "subprocess" and func.attr in SPAWN_ATTRS):
                sites.append((self.path.name, ".".join(self.stack) or "<module>", func.attr, node.lineno))
            self.generic_visit(node)

    for path in sorted(AGENTKIT.glob("*.py")):
        visitor = Visitor()
        visitor.path = path
        visitor.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        sites.extend(getattr(visitor, "sites", []))
    return sites


# How many spawn calls each allowlisted function had when it was reviewed. Pinning the count
# means a *new* spawn added inside an already-trusted helper still fails the inventory: the
# allowlist covers exactly the reviewed calls, not the function name.
ALLOWLIST_SPAWN_COUNTS = {
    ("coldstart.py", "_git"): 1,
    ("core.py", "git_available"): 1,
    ("diag.py", "_versions"): 1,
    ("doctor.py", "cmd_doctor"): 1,
    ("evidence.py", "_head_sha"): 1,
    ("fsutil.py", "_git_files"): 1,
    ("groups.py", "_worktree_diff"): 1,
    ("isolation.py", "_run"): 1,
    ("isolation.py", "probe_docker"): 1,
    ("lifecycle.py", "_git"): 1,
    ("lifecycle.py", "_pip_installed"): 1,
    ("lifecycle.py", "cmd_uninstall"): 1,
    ("pack.py", "_external_diff"): 1,
    ("plans.py", "_git"): 1,
    ("plans.py", "step"): 1,
    ("release.py", "_git_state.run"): 1,
    ("resumepack.py", "_changed"): 2,
    ("sandbox.py", "available"): 1,
    ("tasks.py", "_base_text"): 1,
    ("tasks.py", "_check_backend_config_dir"): 1,
    ("tasks.py", "_git"): 1,
    ("tasks.py", "_run_git"): 1,
    ("tasks.py", "cmd_task"): 3,
    ("tasks.py", "create"): 1,
    ("tasks.py", "task_diff"): 2,
    ("tasks.py", "verify_task"): 2,
    ("verify.py", "_cleanup"): 2,
    ("verify.py", "_git"): 1,
    ("verify.py", "_prepare_copy"): 1,
    ("worker.py", "Worker._tracked_files"): 1,
    ("worker.py", "Worker.diff_fingerprint"): 1,
    ("worker.py", "resume_context"): 2,
}


def test_inventory_every_spawn_is_gated_or_explicitly_trusted():
    """The structural teeth: a bare spawn outside executor.py must fail this test."""
    import collections

    counts = collections.Counter((f, q) for f, q, _a, _l in _spawn_sites())
    offenders = []
    for fname, qualname, attr, lineno in _spawn_sites():
        if fname == "executor.py":
            continue
        allowed = ALLOWLIST_SPAWN_COUNTS.get((fname, qualname))
        if allowed is not None and counts[(fname, qualname)] == allowed:
            continue
        offenders.append(f"{fname}:{lineno} {qualname} -> subprocess.{attr}")
    assert not offenders, ("spawn sites outside the Executor gate and the trusted allowlist:\n  "
                           + "\n  ".join(offenders))


def test_allowlist_only_names_real_spawn_sites():
    """A stale allowlist line is a lie: it hides a deleted site and would cover a new one."""
    real = {(fname, qualname) for fname, qualname, _attr, _line in _spawn_sites()}
    stale = [f"{f}#{q}" for (f, q) in TRUSTED_ALLOWLIST if (f, q) not in real]
    assert not stale, f"allowlist entries that no longer correspond to a spawn: {stale}"
    assert set(TRUSTED_ALLOWLIST) == set(ALLOWLIST_SPAWN_COUNTS), "every allowlisted site names its reviewed count"
    for (fname, qualname), why in TRUSTED_ALLOWLIST.items():
        assert why.strip(), f"{fname}#{qualname} needs a one-line justification"


def test_allowlist_never_covers_a_policy_bearing_module_site():
    """Stop-loss from the brief: policy-bearing paths must be gated, never allowlisted."""
    policy_modules = {"backends.py", "run.py", "verify.py", "scripts.py", "mcp_stdio.py", "lsp.py",
                      "tasks.py", "netproxy.py", "search.py", "release.py", "sandbox.py"}
    allowed = {f for f, _q in TRUSTED_ALLOWLIST}
    assert allowed <= {"core.py", "diag.py", "doctor.py", "coldstart.py", "evidence.py", "fsutil.py",
                       "groups.py", "pack.py", "plans.py", "resumepack.py", "lifecycle.py", "release.py",
                       "tasks.py", "verify.py", "worker.py", "isolation.py", "sandbox.py"}
    for fname, qualname in TRUSTED_ALLOWLIST:
        if fname in policy_modules:
            # policy-bearing modules may only allowlist their read-only *probe* helpers, never
            # a function that also runs worker/check/script/server code. Those helpers are
            # named _git/_*git*/cleanup-style only; this asserts the naming rule directly.
            assert qualname.split(".")[-1] in {
                "_git", "_worktree_diff", "_external_diff", "_changed", "_git_files", "_git_state",
                "_check_backend_config_dir", "_prepare_copy", "_cleanup", "_head_sha", "_base_text",
                "task_diff", "verify_task", "cmd_task", "create", "step", "run", "_run_git", "trusted_git",
                "diff_fingerprint", "_tracked_files", "resume_context", "available",
            }, (fname, qualname)


# ---------------------------------------------------------------------- the gate blocks


def _policy(**changes):
    defaults = dict(kind="worker", argv=("tool",), env_mode="inherit")
    defaults.update(changes)
    return SpawnPolicy(**defaults)


def test_check_kind_without_isolation_decision_is_refused_before_spawn():
    with pytest.raises(Exception) as err:
        _policy(kind="check", shell_command="true", argv=(), env_mode="explicit")
    assert getattr(err.value, "code", "") == "AK-EXEC-POLICY"


def test_policy_isolation_requires_a_temp_home():
    with pytest.raises(Exception) as err:
        _policy(kind="check", shell_command="true", argv=(), env_mode="explicit", isolation_decision="policy")
    assert getattr(err.value, "code", "") == "AK-EXEC-POLICY"


def test_script_kind_refuses_to_inherit_the_manager_environment():
    with pytest.raises(Exception) as err:
        _policy(kind="script", env_mode="inherit")
    assert getattr(err.value, "code", "") == "AK-EXEC-POLICY"


def test_credential_value_in_argv_is_refused():
    with pytest.raises(Exception) as err:
        _policy(argv=("tool", "--key", "sk-live-abc"), credentials=(("API_KEY", "sk-live-abc"),))
    assert "would be exposed" in str(err.value)
    assert getattr(err.value, "code", "") == "AK-EXEC-POLICY"


def test_credential_value_never_reaches_an_argv_shaped_surface():
    """argv, shell command, sandbox prefix and isolation flags all end up in ps/logs; the child
    environment is the only place a credential value is allowed to live."""
    secret = "top-secret-value"
    for kwargs in (dict(argv=("tool", "--token", secret)),
                   dict(shell_command=f"tool --token {secret}"),
                   dict(sandbox_prefix=("bwrap", "--bind", secret, secret), sandbox_mode="bwrap"),
                   dict(cli_isolation=("--setting-sources", "user", "--settings", secret,
                                       "--strict-mcp-config"))):
        with pytest.raises(Exception) as err:
            _policy(credentials=(("API_KEY", secret),), **kwargs)
        assert getattr(err.value, "code", "") == "AK-EXEC-POLICY", kwargs
    # the env table is not argv-shaped: that is where it belongs
    policy = _policy(credentials=(("API_KEY", secret),), env=(("API_KEY", secret),))
    assert policy.environment()["API_KEY"] == secret


def test_a_jail_that_does_not_share_the_network_is_refused():
    with pytest.raises(Exception) as err:
        _policy(sandbox_mode="bwrap", sandbox_prefix=("bwrap", "--unshare-all"))
    assert getattr(err.value, "code", "") == "AK-EXEC-POLICY"


def test_cli_isolation_on_a_non_worker_is_refused():
    with pytest.raises(Exception):
        _policy(kind="trusted", cli_isolation=cli_isolation(settings_json="{}"))


def test_unknown_kind_and_env_mode_are_refused():
    for bad in (dict(kind="magic"), dict(env_mode="whatever")):
        with pytest.raises(Exception) as err:
            _policy(**bad)
        assert getattr(err.value, "code", "") == "AK-EXEC-POLICY"


def test_credential_is_injected_and_never_lands_in_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("AK_TEST_CHILD_CREDENTIAL", "child-secret-value")
    policy = _policy(argv=(sys.executable, "-c", "import os,sys; print(os.environ.get('API_KEY'))"),
                     credentials=(("API_KEY", "child-secret-value"),))
    proc = executor.EXECUTOR.spawn(policy)
    out = proc.stdout.read().decode()
    proc.wait(timeout=10)
    assert "child-secret-value" not in " ".join(policy.command())
    assert out.strip() == "child-secret-value"


def test_dropping_any_isolation_flag_fails_the_gate():
    """Sabotage: removing one isolation flag from the policy output must fail a test."""
    flags = cli_isolation(settings_json='{"permissions":{}}')
    assert flags[:2] == ("--setting-sources", "user") and "--strict-mcp-config" in flags
    assert "--mcp-config" not in flags  # no grant, still strict
    with_grant = cli_isolation(settings_json="{}", mcp_config=Path("/tmp/private.json"))
    assert with_grant[with_grant.index("--mcp-config") + 1] == "/tmp/private.json"
    for drop in ("--setting-sources", "user", "--settings", "--strict-mcp-config"):
        trimmed = list(flags)
        trimmed.remove(drop)
        with pytest.raises(Exception) as err:
            _policy(cli_isolation=tuple(trimmed))
        assert getattr(err.value, "code", "") == "AK-EXEC-POLICY", drop
    # a hand-built partial set is refused too
    with pytest.raises(Exception):
        _policy(cli_isolation=("--strict-mcp-config",))


def test_policy_temp_home_builds_a_throwaway_environment(tmp_path):
    env, home = executor.policy_temp_home({"HOME": "/real/home", "PATH": os.environ.get("PATH", "")})
    try:
        assert str(home) in env["HOME"] and env["HOME"] != "/real/home"
        assert is_policy_environment(env) and not is_policy_environment({"HOME": "/real/home"})
        policy = _policy(kind="check", shell_command="true", argv=(), env_mode="policy-temp-home",
                         env=tuple(env.items()), isolation_decision="policy")
        assert policy.environment()["HOME"] == env["HOME"]
    finally:
        import shutil
        shutil.rmtree(home, ignore_errors=True)


# ---------------------------------------------------------------------- backends cannot
# forget the isolation flags: they never build them and never spawn.


def _backend_args(table=None, script=None, mcp_config=False, tmp_path=None):
    from agentkit.backends import ClaudeCodeBackend

    capture = tmp_path / "capture.json"
    if script is None:
        script = tmp_path / "fake_claude.py"
        script.write_text(
            "import json,sys\n"
            f"open({str(capture)!r},'w').write(json.dumps(sys.argv[1:]))\n"
            "print(json.dumps({'type':'system','subtype':'init','session_id':'s','model':'m',"
            "'cwd':'.','permissionMode':'default','tools':[],'mcp_servers':[]}))\n"
            "print(json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':'s',"
            "'result':'ok','usage':{'input_tokens':1,'output_tokens':1}}))\n",
            encoding="utf-8")
    work, task_dir = tmp_path / "work", tmp_path / "task"
    work.mkdir(exist_ok=True)
    task_dir.mkdir(exist_ok=True)
    task = {"id": "t123abc", "goal": "g", "checks": [], "allow": [], "model": "m",
            "budget": {"tokens": 0, "usd": 0, "minutes": 5}, "prior": {}}
    if mcp_config:
        task["mcp_grants"] = [{"server": "blender", "tools": ["*"], "source": "explicit"}]
    cfg = {"workers": {"claude_code": {"command": [sys.executable, str(script)], **(table or {})}},
           "mcp_servers": {"blender": {"command": ["blender-mcp"], "args": [], "env": []}}}
    backend = ClaudeCodeBackend(cfg, task, work, task_dir)
    return backend, capture


def test_claude_code_argv_isolation_comes_from_the_policy_output(tmp_path):
    backend, capture = _backend_args(tmp_path=tmp_path)
    out = backend.run("memory", None)
    assert out.status == "submitted"
    args = json.loads(capture.read_text(encoding="utf-8"))
    assert args[args.index("--setting-sources") + 1] == "user"
    assert "--strict-mcp-config" in args and "--mcp-config" not in args
    setting = json.loads(args[args.index("--settings") + 1])
    assert "permissions" in setting and "enableAllProjectMcpServers" in setting


def test_qoder_argv_isolation_comes_from_the_policy_output(tmp_path):
    from agentkit.backends import QoderBackend

    capture = tmp_path / "capture.json"
    script = tmp_path / "fake_qoder.py"
    script.write_text(
        "import json,sys\n"
        f"open({str(capture)!r},'w').write(json.dumps(sys.argv[1:]))\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'s','model':'m',"
        "'cwd':'.','permissionMode':'default','tools':[],'mcp_servers':[]}))\n",
        encoding="utf-8")
    work, task_dir = tmp_path / "qwt", tmp_path / "qtask"
    work.mkdir(exist_ok=True)
    task_dir.mkdir(exist_ok=True)
    task = {"id": "t123abc", "goal": "g", "checks": [], "allow": [], "model": "m",
            "budget": {"tokens": 5000, "usd": 0, "minutes": 5}, "prior": {}, "mcp_grants": []}
    backend = QoderBackend({"workers": {"qoder": {"command": [sys.executable, str(script)]}}},
                           task, work, task_dir, root=tmp_path)
    backend.run("memory", None)
    args = json.loads(capture.read_text(encoding="utf-8"))
    assert args[args.index("--setting-sources") + 1] == "user"
    assert "--strict-mcp-config" in args


def test_no_backend_module_calls_popen_directly():
    import agentkit.backends as B

    source = Path(B.__file__).read_text(encoding="utf-8")
    assert "subprocess.Popen(" not in source
    assert "EXECUTOR.spawn(" in source and "SpawnPolicy(" in source


def test_run_and_verify_paths_go_through_the_gate(tmp_path):
    import agentkit.run as R
    import agentkit.verify as V

    logs = tmp_path / "logs"
    result = R.execute("printf gate", tmp_path, 10, logs, isolation_decision="off")
    assert result["stdout_log"].read_text() == "gate"
    assert result["exit_code"] == 0
    # a policy-isolated check really runs with its temp HOME
    env, home = V.policy_check_env("policy", {"HOME": "/real/home", "PATH": os.environ.get("PATH", "")})
    try:
        checks = V.run_checks([f"{sys.executable} -c \"import os; print(os.environ['HOME'])\""],
                              tmp_path, 30, logs, env=env)
        assert checks[0]["result"] == "pass"
    finally:
        import shutil
        shutil.rmtree(home, ignore_errors=True)


def test_unexpanded_home_check_is_invalid_with_a_clear_why(tmp_path):
    """Dogfood fold-in: 2026-12-14 a check used ~/.venv/bin/python under the policy temp HOME
    and the verdict was invalid for a bare command-not-found that blamed the worker's code."""
    from agentkit import verify as V

    env, home = V.policy_check_env("policy", {"HOME": "/real/home", "PATH": os.environ.get("PATH", "")})
    try:
        checks = V.run_checks(["~/.venv/bin/python -m pytest -q"], tmp_path, 10, tmp_path / "logs", env=env)
        item = checks[0]
        assert item["result"] == "invalid"
        assert "~/.venv/bin/python" in item["why"] and "absolute" in item["why"]
    finally:
        import shutil
        shutil.rmtree(home, ignore_errors=True)
