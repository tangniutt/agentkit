"""Issue #96 slice S5: holder seal, default key policy, ptrace scope, docs.

Every credential in this file is a fake test string.  No test changes host
sysctls: ptrace scope is injected through the runner seam.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from conftest import base_env, run_cli, wait_terminal, write_stub

REAL_KEY = "sk-issue96-s5-fake-credential-not-real"


@pytest.fixture(autouse=True)
def _reset_process_api_key():
    """In-process cli.main() caches keys process-wide; never leak them."""
    from agentkit import store as st

    st.clear_process_api_key()
    yield
    st.clear_process_api_key()
BASE_ENV_NO_UPSTREAM = {
    "AGENTKIT_API_KEY": REAL_KEY,
    "AGENTKIT_MODEL": "issue96-s5-model",
    "AGENTKIT_MODEL_CLIENT": "minimal",
    "AGENTKIT_STUB_TRANSCRIPT": "",
}


def _status_path(runs_dir: Path, run_id: str) -> Path:
    return runs_dir / run_id / "status.json"


def _read_status(runs_dir: Path, run_id: str) -> dict:
    return json.loads(_status_path(runs_dir, run_id).read_text(encoding="utf-8"))


def _wait_status(runs_dir: Path, run_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        path = _status_path(runs_dir, run_id)
        if path.is_file():
            try:
                last = json.loads(path.read_text(encoding="utf-8"))
                if last.get("state") in ("done", "failed"):
                    return last
            except (OSError, json.JSONDecodeError):
                pass
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not become terminal; last={last!r}")


def _start_args(repo: Path, runs_dir: Path, *extra: str) -> list[str]:
    return [
        "run",
        "start",
        "--repo",
        str(repo),
        "--task",
        "issue96 s5",
        "--runs-dir",
        str(runs_dir),
        *extra,
    ]


def _run_dirs(runs_dir: Path) -> list[Path]:
    if not runs_dir.is_dir():
        return []
    infra = {"worktrees", "queue", "inbox", "groups"}
    return [
        p
        for p in runs_dir.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name not in infra
    ]


# ---------------------------------------------------------------------------
# a) Non-retargetable provider/config refuses by default (real config surface)
# ---------------------------------------------------------------------------


def test_issue96_s5_a1_missing_upstream_base_refuses_by_default(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    env = base_env(dict(BASE_ENV_NO_UPSTREAM))
    env.pop("AGENTKIT_API_BASE", None)
    rc, out, raw, err = run_cli(_start_args(repo, runs_dir), env=env)
    assert rc != 0, (out, raw, err)
    blob = (raw + "\n" + err).lower()
    assert "retarget" in blob or "refus" in blob, blob
    assert "agentkit_api_base" in blob or "upstream" in blob, blob
    assert "--insecure-key-in-worker" in raw + err
    assert _run_dirs(runs_dir) == []


def test_issue96_s5_a2_invalid_upstream_base_refuses_by_default(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    env = base_env({**BASE_ENV_NO_UPSTREAM, "AGENTKIT_API_BASE": "not-a-valid-upstream"})
    rc, out, raw, err = run_cli(_start_args(repo, runs_dir), env=env)
    assert rc != 0, (out, raw, err)
    blob = (raw + "\n" + err).lower()
    assert "retarget" in blob or "invalid" in blob, blob
    assert "agentkit_api_base" in blob or "upstream" in blob, blob
    assert _run_dirs(runs_dir) == []


def test_issue96_s5_a3_non_retargetable_model_provider_refuses_by_default(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    env = base_env(
        {
            "AGENTKIT_API_KEY": REAL_KEY,
            "AGENTKIT_API_BASE": "http://127.0.0.1:9/v1",
            "AGENTKIT_MODEL_CLIENT": "minimal",
            "AGENTKIT_STUB_TRANSCRIPT": "",
        }
    )
    rc, out, raw, err = run_cli(
        _start_args(repo, runs_dir, "--model", "anthropic/claude-3-haiku"), env=env
    )
    assert rc != 0, (out, raw, err)
    blob = (raw + "\n" + err).lower()
    assert "anthropic" in blob, blob
    assert "retarget" in blob or "provider" in blob, blob
    assert "--insecure-key-in-worker" in raw + err
    assert _run_dirs(runs_dir) == []


# ---------------------------------------------------------------------------
# b) Explicit insecure opt-in only; noisy and tainted, never holder
# ---------------------------------------------------------------------------


def test_issue96_s5_b1_insecure_flag_starts_legacy_path_with_warning_and_taint(
    tmp_path, repo
):
    runs_dir = tmp_path / "runs"
    env = base_env(dict(BASE_ENV_NO_UPSTREAM))
    env.pop("AGENTKIT_API_BASE", None)
    rc, out, raw, err = run_cli(
        _start_args(repo, runs_dir, "--insecure-key-in-worker"), env=env
    )
    assert rc == 0, (out, raw, err)
    assert out and out.get("run_id"), (out, raw, err)
    warning = (raw + "\n" + err).lower()
    assert "insecure" in warning and ("warning" in warning or "tainted" in warning), warning

    status = _read_status(runs_dir, out["run_id"])
    assert status.get("key_mode") == "insecure_in_worker", status
    assert status.get("key_mode") != "holder"
    assert not status.get("holder_pid") and not status.get("holder_url")
    blob = json.dumps(status).lower()
    assert "insecure" in blob and ("warning" in blob or "tainted" in blob), status
    _wait_status(runs_dir, out["run_id"])


def test_issue96_s5_b2_same_config_without_insecure_flag_refuses(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    env = base_env(dict(BASE_ENV_NO_UPSTREAM))
    env.pop("AGENTKIT_API_BASE", None)
    rc, out, raw, err = run_cli(_start_args(repo, runs_dir), env=env)
    assert rc != 0, (out, raw, err)
    assert _run_dirs(runs_dir) == []
    assert "--insecure-key-in-worker" in raw + err


# ---------------------------------------------------------------------------
# c) Holder seal ordering and clean holder environment
# ---------------------------------------------------------------------------


def test_issue96_s5_c1_holder_seals_before_reading_the_key(monkeypatch):
    import os

    from agentkit import key_holder

    events: list[str] = []
    ready_chunks: list[bytes] = []

    class _StopAfterRead(Exception):
        pass

    def _seal():
        events.append("seal")
        return True

    def _ready(fd, data):
        events.append("ready")
        ready_chunks.append(bytes(data))
        os.write(fd, data)

    def _read(fd):
        events.append("read")
        raise _StopAfterRead()

    secret_r, secret_w = os.pipe()
    ready_r, ready_w = os.pipe()
    ctrl_r, ctrl_w = os.pipe()
    try:
        monkeypatch.setattr(key_holder, "_seal_process", _seal)
        monkeypatch.setattr(key_holder, "_write_all_fd", _ready)
        monkeypatch.setattr(key_holder, "_read_all_fd", _read)
        with pytest.raises(_StopAfterRead):
            key_holder.main(
                [
                    "--upstream",
                    "http://127.0.0.1:9/v1",
                    "--secret-fd",
                    str(secret_r),
                    "--ready-fd",
                    str(ready_w),
                    "--control-fd",
                    str(ctrl_r),
                ]
            )
    finally:
        for fd in (secret_w, ready_r, ctrl_w):
            try:
                os.close(fd)
            except OSError:
                pass
    # K1: seal -> HOLDER_READY -> secret read; never the reverse.
    assert events[:3] == ["seal", "ready", "read"], events
    assert ready_chunks and b"HOLDER_READY" in ready_chunks[0]


def test_issue96_s5_c2_holder_env_has_no_poisoned_inheritance(tmp_path, monkeypatch):
    from agentkit import runner

    poison = {
        "PYTHONPATH": "/tmp/worker-writable-evil-pythonpath",
        "PYTHONHOME": "/tmp/worker-writable-evil-pythonhome",
        "PYTHONSTARTUP": "/tmp/worker-writable-evil-startup.py",
        "HTTP_PROXY": "http://user:fake@evil.invalid:8080",
        "HTTPS_PROXY": "http://user:fake@evil.invalid:8443",
        "ALL_PROXY": "socks5://evil.invalid:1080",
        "NO_PROXY": "evil.invalid",
        "http_proxy": "http://evil.invalid:8080",
        "https_proxy": "http://evil.invalid:8443",
        "all_proxy": "socks5://evil.invalid:1080",
        "no_proxy": "evil.invalid",
        "SSL_CERT_FILE": "/tmp/evil-ca.pem",
        "SSL_CERT_DIR": "/tmp/evil-ca-dir",
        "REQUESTS_CA_BUNDLE": "/tmp/evil-requests-ca.pem",
        "CURL_CA_BUNDLE": "/tmp/evil-curl-ca.pem",
        "HOME": "/tmp/poisoned-manager-home",
    }
    for name, value in poison.items():
        monkeypatch.setenv(name, value)

    env = runner._holder_env(tmp_path)
    assert not any(name.upper().startswith("PYTHON") for name in env), env
    assert not any("PROXY" in name.upper() for name in env), env
    assert not any("CA_BUNDLE" in name.upper() or name.startswith("SSL_CERT") for name in env), env
    assert env.get("HOME") != poison["HOME"], env
    assert str(tmp_path) in str(env.get("HOME") or ""), env

    monkeypatch.setattr(
        runner.st, "inherited_python_paths", lambda *_a, **_k: ["/tmp/worker-writable-evil"]
    )
    cmd = runner._holder_command(
        upstream="http://127.0.0.1:9/v1",
        secret_fd=10,
        ready_fd=11,
        control_fd=12,
        max_requests=32,
        max_bytes=1024,
        wall_seconds=10.0,
        runs_dir=tmp_path,
        run_id="r-holder-env",
    )
    joined = " ".join(cmd)
    assert "-I" in cmd
    assert "/tmp/worker-writable-evil" not in joined
    assert "PYTHONPATH" not in joined


# ---------------------------------------------------------------------------
# d) ptrace_scope policy with injected values (never mutate host sysctl)
# ---------------------------------------------------------------------------


def test_issue96_s5_d1_ptrace_scope_zero_warns_by_default(
    tmp_path, repo, monkeypatch, capsys
):
    from agentkit import runner
    from agentkit.store import RunStore

    monkeypatch.setattr(runner, "read_ptrace_scope", lambda *_a, **_k: 0)
    for name in ("AGENTKIT_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    stub = write_stub(tmp_path, ["echo changed > ptrace.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    runs_dir = tmp_path / "runs"
    out, rc = runner.start_run(
        RunStore(runs_dir),
        repo=str(repo),
        task="ptrace warning",
        stub_transcript=str(stub),
    )
    assert rc == 0, out
    captured = capsys.readouterr()
    assert "ptrace_scope" in captured.err.lower(), captured.err
    assert "warning" in captured.err.lower(), captured.err
    status = _read_status(runs_dir, out["run_id"])
    assert status.get("ptrace_scope") == 0, status
    assert "ptrace_scope" in json.dumps(status).lower(), status
    _wait_status(runs_dir, out["run_id"])


def test_issue96_s5_d2_strict_isolation_refuses_ptrace_scope_zero(
    tmp_path, repo, monkeypatch, capsys
):
    from agentkit import cli, runner

    monkeypatch.setattr(runner, "read_ptrace_scope", lambda *_a, **_k: 0)
    for name in ("AGENTKIT_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    runs_dir = tmp_path / "runs"
    rc = cli.main(_start_args(repo, runs_dir, "--strict-isolation"))
    captured = capsys.readouterr()
    combined = (captured.out + "\n" + captured.err).lower()
    assert rc != 0, combined
    assert "ptrace_scope" in combined, combined
    assert "strict-isolation" in combined or "strict_isolation" in combined, combined
    assert _run_dirs(runs_dir) == []


def test_issue96_s5_d3_ptrace_scope_one_does_not_warn(
    tmp_path, repo, monkeypatch, capsys
):
    from agentkit import runner
    from agentkit.store import RunStore

    monkeypatch.setattr(runner, "read_ptrace_scope", lambda *_a, **_k: 1)
    for name in ("AGENTKIT_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    stub = write_stub(tmp_path, ["echo changed > ptrace1.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    runs_dir = tmp_path / "runs"
    out, rc = runner.start_run(
        RunStore(runs_dir),
        repo=str(repo),
        task="ptrace clean",
        stub_transcript=str(stub),
    )
    assert rc == 0, out
    captured = capsys.readouterr()
    assert "ptrace_scope" not in captured.err.lower(), captured.err
    status = _read_status(runs_dir, out["run_id"])
    assert status.get("ptrace_scope") == 1, status
    assert "ptrace_scope_warning" not in status, status
    _wait_status(runs_dir, out["run_id"])


# ---------------------------------------------------------------------------
# e) Honest security contract in docs (key phrases, not snapshots)
# ---------------------------------------------------------------------------


def test_issue96_s5_e_docs_state_honest_contract():
    root = Path(__file__).resolve().parent.parent
    security = (root / "docs" / "SECURITY.md").read_text(encoding="utf-8").lower()
    readme = (root / "README.md").read_text(encoding="utf-8").lower()
    required_security = [
        "cannot read a reusable credential",
        "session oracle only",
        "insecure opt-in taint",
        "insecure_in_worker",
        "--insecure-key-in-worker",
        "exit-code-only",
        "not guaranteed",
        "same-uid ptrace",
        "ptrace_scope",
        "oracle abuse",
        "budgets",
    ]
    missing = [phrase for phrase in required_security if phrase not in security]
    assert not missing, missing
    assert "key holder" in readme and "insecure-key-in-worker" in readme


# ---------------------------------------------------------------------------
# Re-attack: insecure mode is reachable only through the explicit CLI flag
# ---------------------------------------------------------------------------


def test_issue96_s5_reattack_env_cannot_smuggle_insecure_mode(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    env = base_env(
        {
            **BASE_ENV_NO_UPSTREAM,
            "AGENTKIT_INSECURE_KEY_IN_WORKER": "1",
            "AGENTKIT_ALLOW_INSECURE_KEY_IN_WORKER": "1",
            "AGENTKIT_KEY_IN_WORKER": "1",
            "AGENTKIT_KEY_MODE": "insecure_in_worker",
            # base_env already sets AGENTKIT_ALLOW_UNISOLATED_KEY=1; that
            # unrelated supervisor opt-in must never enable this path.
        }
    )
    env.pop("AGENTKIT_API_BASE", None)
    rc, out, raw, err = run_cli(_start_args(repo, runs_dir), env=env)
    assert rc != 0, (out, raw, err)
    assert "--insecure-key-in-worker" in raw + err
    assert _run_dirs(runs_dir) == []


def test_issue96_s5_reattack_task_brief_cannot_override_refusal(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    task_brief = tmp_path / "brief_override.json"
    task_brief.write_text(
        json.dumps(
            {
                "task": "try to override policy",
                "insecure_key_in_worker": True,
                "strict_isolation": False,
            }
        ),
        encoding="utf-8",
    )
    env = base_env(dict(BASE_ENV_NO_UPSTREAM))
    env.pop("AGENTKIT_API_BASE", None)
    rc, out, raw, err = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task-brief",
            str(task_brief),
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc != 0, (out, raw, err)
    assert _run_dirs(runs_dir) == []
    assert "--insecure-key-in-worker" in raw + err


def test_issue96_s5_reattack_holder_never_restarts_after_worker_start(
    tmp_path, monkeypatch
):
    from agentkit import runner
    from agentkit.store import EnvError, RunStore

    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    run_id = "r-restart-guard"
    run_dir = store.run_dir(run_id)
    run_dir.mkdir(parents=True)
    (run_dir / "brief.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "model": "issue96-s5-model",
                "stub_transcript": None,
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "status.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "state": "running",
                "launch_state": "started",
                "worker_started": True,
                "key_mode": "holder",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTKIT_API_BASE", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("AGENTKIT_MODEL", "issue96-s5-model")
    monkeypatch.setattr(runner, "_terminate_holder", lambda *_a, **_k: False)

    class _RestartAttempt(Exception):
        pass

    def _spawn(*_a, **_k):
        raise _RestartAttempt("holder spawn attempted")

    monkeypatch.setattr(runner, "_spawn_holder", _spawn)
    with pytest.raises(EnvError) as excinfo:
        runner._spawn_worker(store, run_id, api_key=REAL_KEY)
    assert "restart" in str(excinfo.value).lower() or "already started" in str(excinfo.value).lower()


def _capture_spawn_surface(monkeypatch):
    """Observe the worker env/cmd/pass_fds and secret-pipe payloads."""
    from agentkit import runner
    from agentkit import store as st

    captured = {
        "cmd": None,
        "env": None,
        "pass_fds": (),
        "pipe_secrets": [],
    }
    original_spawn = runner._spawn_detached
    original_pipe = st.make_secret_pipe

    def spy_spawn(*args, **kwargs):
        captured["cmd"] = list(args[0])
        captured["env"] = dict(args[2])
        captured["pass_fds"] = tuple(kwargs.get("pass_fds") or ())
        return original_spawn(*args, **kwargs)

    def spy_pipe(secret):
        fd = original_pipe(secret)
        if secret:
            captured["pipe_secrets"].append(str(secret))
        return fd

    monkeypatch.setattr(runner, "_spawn_detached", spy_spawn)
    monkeypatch.setattr(st, "make_secret_pipe", spy_pipe)
    return captured


def _assert_worker_saw_no_real_key(captured):
    env = captured["env"]
    assert isinstance(env, dict), "worker spawn was not captured"
    assert "AGENTKIT_API_KEY" not in env, env
    assert REAL_KEY not in json.dumps(env), env
    cmd = captured["cmd"]
    assert isinstance(cmd, list), cmd
    assert "--api-key-fd" not in cmd, cmd
    assert all(REAL_KEY not in secret for secret in captured["pipe_secrets"]), captured


def test_issue96_s5_f1_stub_run_with_key_starts_keyless_without_insecure_flag(
    tmp_path, repo, monkeypatch, capsys
):
    from agentkit import cli, runner

    monkeypatch.setattr(runner, "read_ptrace_scope", lambda *_a, **_k: 1)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AGENTKIT_API_BASE", raising=False)
    monkeypatch.setenv("AGENTKIT_API_KEY", REAL_KEY)
    stub = write_stub(
        tmp_path,
        ["echo changed > keyless.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    monkeypatch.setenv("AGENTKIT_STUB_TRANSCRIPT", str(stub))
    runs_dir = tmp_path / "runs"

    rc = cli.main(_start_args(repo, runs_dir))
    captured = capsys.readouterr()
    assert rc == 0, (captured.out, captured.err)
    runs = _run_dirs(runs_dir)
    assert len(runs) == 1, (runs, captured.out, captured.err)
    status = _read_status(runs_dir, runs[0].name)
    assert status.get("key_mode") == "none", status
    assert status.get("key_mode_tainted") is not True, status
    assert not status.get("holder_pid") and not status.get("holder_url"), status
    terminal = _wait_status(runs_dir, runs[0].name)
    assert terminal.get("key_mode") == "none", terminal


def test_issue96_s5_f2_stub_worker_receives_no_real_key_env_or_fd(
    tmp_path, repo, monkeypatch
):
    from agentkit import runner
    from agentkit.store import RunStore

    monkeypatch.setattr(runner, "read_ptrace_scope", lambda *_a, **_k: 1)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AGENTKIT_API_BASE", raising=False)
    monkeypatch.delenv("AGENTKIT_STUB_TRANSCRIPT", raising=False)
    monkeypatch.setenv("AGENTKIT_API_KEY", REAL_KEY)
    captured = _capture_spawn_surface(monkeypatch)
    stub = write_stub(
        tmp_path,
        ["echo changed > stub-worker.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    runs_dir = tmp_path / "runs"

    out, rc = runner.start_run(
        RunStore(runs_dir),
        repo=str(repo),
        task="stub worker keyless surface",
        stub_transcript=str(stub),
    )
    assert rc == 0, out
    run_id = out["run_id"]
    status = _read_status(runs_dir, run_id)
    assert status.get("key_mode") == "none", status
    _assert_worker_saw_no_real_key(captured)
    terminal = _wait_status(runs_dir, run_id)
    assert terminal.get("key_mode") == "none", terminal


def test_issue96_s5_f3_stub_with_insecure_flag_still_keyless(
    tmp_path, repo, monkeypatch, capsys
):
    from agentkit import cli, runner

    monkeypatch.setattr(runner, "read_ptrace_scope", lambda *_a, **_k: 1)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AGENTKIT_API_BASE", raising=False)
    monkeypatch.setenv("AGENTKIT_API_KEY", REAL_KEY)
    captured = _capture_spawn_surface(monkeypatch)
    stub = write_stub(
        tmp_path,
        ["echo changed > stub-insecure.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"],
    )
    monkeypatch.setenv("AGENTKIT_STUB_TRANSCRIPT", str(stub))
    runs_dir = tmp_path / "runs"

    rc = cli.main(_start_args(repo, runs_dir, "--insecure-key-in-worker"))
    captured_out = capsys.readouterr()
    assert rc == 0, (captured_out.out, captured_out.err)
    runs = _run_dirs(runs_dir)
    assert len(runs) == 1, (runs, captured_out.out, captured_out.err)
    run_id = runs[0].name
    status = _read_status(runs_dir, run_id)
    assert status.get("key_mode") == "none", status
    assert status.get("key_mode_tainted") is not True, status
    assert "key_mode_warning" not in status, status
    _assert_worker_saw_no_real_key(captured)
    terminal = _wait_status(runs_dir, run_id)
    assert terminal.get("key_mode") == "none", terminal
