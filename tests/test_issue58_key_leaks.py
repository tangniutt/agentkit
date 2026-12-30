"""Regression tests for issue #58: the model API key must not leak to the worker.

Three leak paths are exercised:
  1. trajectory.json / template context (vendor model config serialization),
  2. worker/daemon subprocess environments (/proc/<ppid>/environ),
  3. sealed-check subprocess environments.

Every test actively tries to extract the key and asserts it is absent.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from conftest import (
    NEXT,
    VENDOR,
    base_env,
    run_cli,
    start_with_stub,
    wait_terminal,
    write_stub,
)

SECRET = "sk-issue58-super-secret-value"
OPENAI_SECRET = "sk-issue58-openai-fallback"

# A tiny fake litellm module: lets us exercise the vendored LitellmModel
# (the path that serializes model_kwargs) without a real litellm install.
_FAKE_LITELLM = r'''
import json


class _Fn:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments


class _TC:
    def __init__(self, ident, fn):
        self.id = ident
        self.function = fn


class _Msg:
    def __init__(self, content, tool_calls):
        self.content = content
        self.tool_calls = tool_calls

    def model_dump(self):
        return {
            "role": "assistant",
            "content": self.content,
            "tool_calls": [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                for tc in (self.tool_calls or [])
            ],
        }


class _Choice:
    def __init__(self, message, finish_reason):
        self.message = message
        self.finish_reason = finish_reason


class _Response:
    def __init__(self, message, finish_reason="tool_calls"):
        self.choices = [_Choice(message, finish_reason)]
        self.usage = None

    def model_dump(self):
        return {
            "choices": [
                {"message": self.choices[0].message.model_dump(),
                 "finish_reason": self.choices[0].finish_reason}
            ]
        }


CALLS = []


def completion(**kwargs):
    CALLS.append({k: v for k, v in kwargs.items() if k in ("model", "api_key", "api_base")})
    cmd = 'echo changed > issue58_change.txt; echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT'
    tc = _TC("call_1", _Fn("bash", json.dumps({"command": cmd})))
    return _Response(_Msg("", [tc]))


def completion_cost(response, model=None):
    return 0.0


def get_model_info(name):
    return {"max_input_tokens": 100000}


class exceptions:
    class UnsupportedParamsError(Exception): pass
    class NotFoundError(Exception): pass
    class PermissionDeniedError(Exception): pass
    class ContextWindowExceededError(Exception): pass
    class AuthenticationError(Exception):
        def __init__(self, *a, **k):
            super().__init__(*a)
            self.message = str(a[0]) if a else ""


class utils:
    @staticmethod
    def register_model(*a, **k):
        return None
'''


def _write_fake_litellm(tmp_path: Path) -> Path:
    d = tmp_path / "fake_litellm_root"
    d.mkdir(parents=True, exist_ok=True)
    (d / "litellm.py").write_text(_FAKE_LITELLM, encoding="utf-8")
    return d


# ---------------------------------------------------------------------------
# Path 1: trajectory.json / template context
# ---------------------------------------------------------------------------

def test_litellm_model_config_redacts_api_key(tmp_path, monkeypatch):
    """LitellmModel must not serialize the key into config or template vars."""
    fake_root = _write_fake_litellm(tmp_path)
    monkeypatch.syspath_prepend(str(fake_root))
    monkeypatch.syspath_prepend(str(VENDOR))

    # Ensure we import the fake litellm and the vendored model fresh.
    for name in list(sys.modules):
        if name == "litellm" or name.startswith("litellm.") or name.startswith("minisweagent.models.litellm_model"):
            sys.modules.pop(name, None)

    import agentkit.runner as runner

    env = {
        "AGENTKIT_MODEL": "fake-model",
        "AGENTKIT_API_BASE": "http://127.0.0.1:9/v1",
        "AGENTKIT_API_KEY": SECRET,
        "AGENTKIT_MODEL_CLIENT": "litellm",
    }
    model = runner.build_model({"context_window": 1000}, env)

    serialized = json.dumps(model.serialize())
    template_vars = json.dumps(model.get_template_vars())
    assert SECRET not in serialized
    assert SECRET not in template_vars
    # The key is not in the pydantic config at all.
    assert "api_key" not in json.dumps(model.config.model_kwargs)
    # ...but the model still actually uses the key when querying the API.
    import litellm

    try:
        model._query([])
    except Exception:
        pass
    assert litellm.CALLS and litellm.CALLS[-1]["api_key"] == SECRET


def test_api_key_absent_from_template_context_and_agent_trajectory(tmp_path, monkeypatch):
    fake_root = _write_fake_litellm(tmp_path)
    monkeypatch.syspath_prepend(str(fake_root))
    monkeypatch.syspath_prepend(str(VENDOR))
    for name in list(sys.modules):
        if name == "litellm" or name.startswith("litellm.") or name.startswith("minisweagent.models.litellm_model"):
            sys.modules.pop(name, None)

    import yaml
    import agentkit.runner as runner
    from agentkit import store as st

    runs = tmp_path / "runs"
    (runs / "r1").mkdir(parents=True)
    (runs / "r1" / "status.json").write_text(json.dumps({"started_at": 1.0}))
    store = st.RunStore(runs)

    env = {
        "AGENTKIT_MODEL": "fake-model",
        "AGENTKIT_API_BASE": "http://127.0.0.1:9/v1",
        "AGENTKIT_API_KEY": SECRET,
        "AGENTKIT_MODEL_CLIENT": "litellm",
    }
    model = runner.build_model({"context_window": 1000}, env)

    cfg = yaml.safe_load((VENDOR / "minisweagent" / "config" / "mini.yaml").read_text(encoding="utf-8"))
    # A template that would expose model config if it were not redacted.
    cfg["agent"]["instance_template"] = "task={{task}} kwargs={{ model_kwargs }}"
    st.set_process_api_key(SECRET)
    try:
        agent, _, _ = runner._make_supervised_agent(store, "r1", model, None, "t", True, configuration=cfg)

        class _DummyEnv:
            def get_template_vars(self, **kw):
                return {"api_key": SECRET}

            def serialize(self):
                return {"info": {"config": {"environment": {"api_key": SECRET}}}}

        agent.env = _DummyEnv()
        agent.extra_template_vars = {"task": "t"}
        rendered = agent._render_template(agent.config.instance_template)
        assert SECRET not in rendered
        # Agent serialization (what trajectory.json is built from) is scrubbed too.
        assert SECRET not in json.dumps(agent.serialize())
    finally:
        st.set_process_api_key(None)


def test_litellm_end_to_end_trajectory_has_no_key(tmp_path, repo):
    """Full worker run over the fake litellm path: trajectory.json has no key."""
    fake_root = _write_fake_litellm(tmp_path)
    runs_dir = tmp_path / "runs"
    env = base_env(
        {
            "PYTHONPATH": os.pathsep.join(
                [str(fake_root), str(NEXT), str(VENDOR), os.environ.get("PYTHONPATH", "")]
            ),
            "AGENTKIT_MODEL": "fake-model",
            "AGENTKIT_API_BASE": "http://127.0.0.1:9/v1",
            "AGENTKIT_API_KEY": SECRET,
            "AGENTKIT_MODEL_CLIENT": "litellm",
        }
    )
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
        env=env,
    )
    assert rc == 0, (out, raw, err)
    final = wait_terminal(runs_dir, out["run_id"], env)
    assert final["state"] == "done", final
    run_dir = runs_dir / out["run_id"]
    for path in run_dir.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert SECRET not in text, f"key leaked into {path}"
            assert OPENAI_SECRET not in text
    traj = json.loads((run_dir / "trajectory.json").read_text())
    assert "api_key" not in json.dumps(traj["info"]["config"]["model"])


def test_minimal_model_serialization_has_no_key():
    import agentkit.runner as runner

    model = runner.build_model(
        {"context_window": 1000},
        {
            "AGENTKIT_MODEL": "fake-model",
            "AGENTKIT_API_BASE": "http://127.0.0.1:9/v1",
            "AGENTKIT_API_KEY": SECRET,
            "AGENTKIT_MODEL_CLIENT": "minimal",
        },
    )
    assert SECRET not in json.dumps(model.serialize())
    assert SECRET not in json.dumps(model.get_template_vars())


def test_redact_secrets_helper():
    import agentkit.runner as runner

    nested = {
        "api_key": "abc",
        "CONFIG": {"model_kwargs": {"api_key": "def", "api_base": "http://x"}},
        "list": [{"token": "ghi"}, {"nested": {"secret": "jkl"}}],
        "note": "echo sk-literal",
    }
    out = runner.redact_secrets(nested, "sk-literal")
    text = json.dumps(out)
    for leaked in ("abc", "def", "ghi", "jkl", "sk-literal"):
        assert leaked not in text, text
    assert out["CONFIG"]["model_kwargs"]["api_base"] == "http://x"


# ---------------------------------------------------------------------------
# Path 2: worker/daemon /proc/<ppid>/environ
# ---------------------------------------------------------------------------

_PROBE = r'''
import json, os, sys
out = sys.argv[1]
info = {
    "env": dict(os.environ),
    "ppid": os.getppid(),
    "ppid_environ": open(f"/proc/{os.getppid()}/environ").read(),
    "self_environ": open("/proc/self/environ").read(),
}
open(out, "w").write(json.dumps(info))
'''


def _assert_proc_environ_does_not_contain(pid: int, secret: str) -> None:
    """Assert a worker environ has no secret when the kernel lets us read it.

    ``PR_SET_DUMPABLE=0`` makes ``/proc/<pid>/environ`` unreadable to the same
    uid (PermissionError), and a pid race can make it disappear.  In those
    cases the environ is unobservable, which is the hardened outcome rather
    than a leak.  If the file *is* readable, the fake key must be absent.
    """
    try:
        env_bytes = Path(f"/proc/{pid}/environ").read_bytes()
    except (FileNotFoundError, PermissionError):
        return
    assert secret.encode() not in env_bytes


def test_worker_and_daemon_environ_never_contains_api_key(tmp_path, repo):
    probe_out = tmp_path / "worker_probe.json"
    probe_script = tmp_path / "probe.py"
    probe_script.write_text(_PROBE, encoding="utf-8")

    cmd = f'"{sys.executable}" "{probe_script}" "{probe_out}"; echo changed > issue58_probe.txt'
    stub = write_stub(
        tmp_path,
        [cmd, "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
        name="stub_key.json",
    )
    runs_dir2 = tmp_path / "runs_key"
    env2 = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "AGENTKIT_API_KEY": SECRET,
            "OPENAI_API_KEY": OPENAI_SECRET,
            "MY_GITHUB_TOKEN": "ghp_issue58_token",
            "APP_SECRET": "shh_issue58",
        }
    )
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir2), "--insecure-key-in-worker"],
        env=env2,
    )
    assert rc == 0, (out, raw, err)
    final = wait_terminal(runs_dir2, out["run_id"], env2)
    assert final["state"] == "done", final

    probe = json.loads(probe_out.read_text())
    # The bash child's direct parent is the worker (or the worker's shell).
    blob = json.dumps(probe)
    assert SECRET not in blob
    assert OPENAI_SECRET not in blob
    assert "ghp_issue58_token" not in blob
    assert "shh_issue58" not in blob
    for key in probe["env"]:
        assert not key.endswith("_API_KEY")
        assert not key.endswith("_TOKEN")
        assert not key.endswith("_SECRET")
    assert "AGENTKIT_API_KEY" not in probe["ppid_environ"]
    assert SECRET not in probe["ppid_environ"]
    assert SECRET not in probe["self_environ"]

    # Also make sure the worker pid recorded in status.json never had it in env.
    status = json.loads((runs_dir2 / out["run_id"] / "status.json").read_text())
    pid = status.get("pid")
    if pid:
        _assert_proc_environ_does_not_contain(pid, SECRET)


def test_guardian_process_environ_never_contains_api_key(tmp_path, repo, monkeypatch):
    """The guardian daemon is spawned clean too (it never needs the key)."""
    import contextlib
    import io

    import agentkit.cli as cli
    import agentkit.runner as runner

    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    runs_dir = tmp_path / "runs"
    monkeypatch.setenv("AGENTKIT_API_KEY", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_SECRET)
    monkeypatch.setenv("AGENTKIT_STUB_TRANSCRIPT", str(stub))
    monkeypatch.delenv("AGENTKIT_RUNS_DIR", raising=False)

    seen = {}
    orig = runner._spawn_detached

    def spy(cmd, cwd, env, log_path, **kw):
        if "--guardian" in cmd:
            seen["guardian_env"] = dict(env)
            seen["guardian_cmd"] = list(cmd)
        if "--worker" in cmd:
            seen["worker_env"] = dict(env)
            seen["worker_cmd"] = list(cmd)
        return orig(cmd, cwd, env, log_path, **kw)

    monkeypatch.setattr(runner, "_spawn_detached", spy)
    buf = io.StringIO()
    from agentkit import store as st
    try:
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir), "--insecure-key-in-worker"])
    finally:
        st.set_process_api_key(None)
    assert rc == 0, buf.getvalue()
    out = json.loads(buf.getvalue().strip())
    wait_terminal(runs_dir, out["run_id"], base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)}))

    for label in ("guardian_env", "worker_env"):
        child_env = seen.get(label)
        assert child_env is not None, label
        assert "AGENTKIT_API_KEY" not in child_env, label
        assert "OPENAI_API_KEY" not in child_env, label
        assert SECRET not in json.dumps(child_env), label
        assert OPENAI_SECRET not in json.dumps(child_env), label
    status = json.loads((runs_dir / out["run_id"] / "status.json").read_text())
    assert status.get("key_mode") == "none", status
    assert status.get("key_mode_tainted") is not True, status
    # Stub-transcript runs make no model call: neither sibling may receive a
    # key fd, and no secret value may appear in either argv.
    for label in ("guardian_cmd", "worker_cmd"):
        cmd = seen.get(label)
        assert cmd is not None, label
        assert SECRET not in " ".join(cmd), label
        assert OPENAI_SECRET not in " ".join(cmd), label
        assert "--api-key-fd" not in cmd, label


# ---------------------------------------------------------------------------
# Path 3: sealed-check environments
# ---------------------------------------------------------------------------

def _sealed_run_dir(runs_dir: Path, repo: Path, run_id: str) -> Path:
    rd = runs_dir / run_id
    rd.mkdir(parents=True)
    (rd / "brief.json").write_text(
        json.dumps({"run_id": run_id, "repo": str(repo), "task": "t", "key": run_id, "base": "HEAD", "wall_minutes": 1})
    )
    (rd / "status.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "state": "done",
                "reason": None,
                "detail": "",
                "diffstat": "1 file",
                "elapsed_s": 1,
                "wall_limit_s": 60,
            }
        )
    )
    ev = {
        "v": 1,
        "id": f"{run_id}:1",
        "seq": 1,
        "ts": 1.0,
        "run_id": run_id,
        "kind": "terminal",
        "state": "done",
        "reason": None,
        "next": "x",
        "paths": {
            "status": str((rd / "status.json").resolve()),
            "patch": str((rd / "patch.diff").resolve()),
        },
        "diffstat": "1 file",
    }
    (rd / "events.jsonl").write_text(json.dumps(ev) + "\n")
    return rd


def test_sealed_check_env_minimal_and_keyless_direct_cli(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _sealed_run_dir(runs_dir, repo, "r-sealed")
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True)
    out_file = tmp_path / "sealed_probe.json"
    cmd = [
        sys.executable,
        "-c",
        "import json,os,sys;open(sys.argv[1],'w').write(json.dumps({'env':dict(os.environ),'ppid_environ':open(f'/proc/{os.getppid()}/environ').read()}))",
        str(out_file),
    ]
    (qdir / "001.json").write_text(
        json.dumps({"run_id": "r-sealed", "sealed_checks": {"cmd": cmd, "cwd": "/tmp", "timeout_s": 20}})
    )
    env = base_env(
        {
            "AGENTKIT_API_KEY": SECRET,
            "OPENAI_API_KEY": OPENAI_SECRET,
            "AGENTKIT_MODEL": "m",
            "MY_GITHUB_TOKEN": "ghp_xyz",
        }
    )
    rc, out, raw, err = run_cli(["supervise", "--once", "--runs-dir", str(runs_dir)], env=env)
    assert rc == 0, (out, raw, err)
    assert out["drained"] == 1

    probe = json.loads(out_file.read_text())
    blob = json.dumps(probe)
    assert SECRET not in blob
    assert OPENAI_SECRET not in blob
    assert "ghp_xyz" not in blob
    assert "AGENTKIT_API_KEY" not in probe["env"]
    assert "OPENAI_API_KEY" not in probe["env"]
    assert SECRET not in probe["ppid_environ"]
    for key in probe["env"]:
        assert not key.startswith("AGENTKIT_"), key
        assert not key.endswith("_API_KEY")
        assert not key.endswith("_TOKEN")
        assert not key.endswith("_SECRET")


def test_sealed_check_from_worker_hook_is_keyless(tmp_path, repo):
    """Worker -> supervisor -> sealed check must not expose the key either."""
    runs_dir = tmp_path / "runs"
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True)
    out_file = tmp_path / "worker_sealed_probe.json"
    cmd = [
        sys.executable,
        "-c",
        "import json,os,sys;open(sys.argv[1],'w').write(json.dumps({'env':dict(os.environ),'ppid_environ':open(f'/proc/{os.getppid()}/environ').read()}))",
        str(out_file),
    ]
    # Associate the sealed check with the run key; it runs when the run is done.
    (qdir / "001.json").write_text(
        json.dumps(
            {
                "key": "job-sealed-58",
                "sealed_checks": {"cmd": cmd, "cwd": "/tmp", "timeout_s": 20},
            }
        )
    )
    stub = write_stub(
        tmp_path,
        ["printf 'x\\n' > issue58_sealed.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    env = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "AGENTKIT_API_KEY": SECRET,
            "OPENAI_API_KEY": OPENAI_SECRET,
        }
    )
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "t",
            "--key",
            "job-sealed-58",
            "--insecure-key-in-worker",
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0, (out, raw, err)
    final = wait_terminal(runs_dir, out["run_id"], env)
    assert final["state"] == "done", final

    card = runs_dir / "inbox" / f"{out['run_id']}.json"
    deadline = time.time() + 20
    while time.time() < deadline and not card.is_file():
        time.sleep(0.1)
    assert card.is_file(), "sealed check card was not written"
    probe = json.loads(out_file.read_text())
    blob = json.dumps(probe)
    assert SECRET not in blob
    assert OPENAI_SECRET not in blob
    assert "AGENTKIT_API_KEY" not in probe["env"]
    assert SECRET not in probe["ppid_environ"]
