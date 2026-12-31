"""Regression tests for GitHub issue #63.

Covers:
1. user-run ``supervise --once`` must not leave a key-holding parent above the
   supervisor: the outer CLI execs into the clean child instead of waiting;
2. same-uid key holders set ``PR_SET_DUMPABLE=0``; doctor warns about the lack
   of sandbox/uid separation;
3. worker/daemon env is a minimal whitelist (not a secret-name blacklist), and
   Docker forwarding uses the same safe set;
4. API-base credentials and base64/hex encodings of the key are redacted from
   trajectory, patch, events, worker log, and inbox cards.
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import NEXT, base_env, make_repo, run_cli, start_with_stub, wait_terminal, write_stub

SECRET = "sk-test-FAKE-issue63-secret-value"
OPENAI_SECRET = "sk-test-FAKE-issue63-openai-fallback"
URL_USER = "issue63user"
URL_PASS = "issue63pass-FAKE"
URL_QUERY_SECRET = "query-FAKE-issue63-secret"
NON_BLACKLIST_VARS = {
    "AWS_SECRET_ACCESS_KEY": "aws-secret-FAKE-issue63",
    "AWS_ACCESS_KEY_ID": "AKIAFAKEISSUE63",
    "LITELLM_MASTER_KEY": "litellm-master-FAKE-issue63",
    "DB_PASSWORD": "db-password-FAKE-issue63",
}
ALT_SPELLINGS = {
    "aws_secret_access_key": "aws-secret-lower-FAKE",
    "aws_access_key_id": "aws-id-lower-FAKE",
    "litellm_master_key": "litellm-lower-FAKE",
    "db_password": "db-password-lower-FAKE",
}


def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not reached before timeout")


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _synthetic_done(
    runs_dir: Path,
    repo: Path,
    run_id: str,
    *,
    key: str = "k-issue63",
    diffstat: str = "1 file changed",
) -> Path:
    rd = runs_dir / run_id
    rd.mkdir(parents=True, exist_ok=True)
    _write_json(
        rd / "brief.json",
        {
            "run_id": run_id,
            "repo": str(repo),
            "task": "t",
            "key": key,
            "base": "HEAD",
            "wall_minutes": 1,
        },
    )
    _write_json(
        rd / "status.json",
        {
            "run_id": run_id,
            "state": "done",
            "reason": None,
            "detail": "",
            "diffstat": diffstat,
            "elapsed_s": 1,
            "wall_limit_s": 60,
        },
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
        "diffstat": diffstat,
    }
    (rd / "events.jsonl").write_text(json.dumps(ev) + "\n", encoding="utf-8")
    (rd / "patch.diff").write_text("", encoding="utf-8")
    return rd


def _proc_cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()


def _proc_ppid(pid: int) -> int:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return int(raw.rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# 1. User-run supervise --once: execve clean, no key-holding grandparent
# ---------------------------------------------------------------------------

_SEALED_TREE_PROBE = r'''
import json, os, sys

out, secret_path = sys.argv[1], sys.argv[2]
secret = open(secret_path, "rb").read().strip()

def read_bytes(path):
    try:
        return open(path, "rb").read()
    except OSError as exc:
        return ("<denied:%s>" % type(exc).__name__).encode()

def ppid_of(pid):
    try:
        stat = open("/proc/%d/stat" % pid).read()
        return int(stat.rsplit(")", 1)[1].split()[1])
    except Exception:
        return 0

ancestors = []
pid = os.getppid()
seen = set()
for _ in range(32):
    if pid <= 1 or pid in seen:
        break
    seen.add(pid)
    cmd = read_bytes("/proc/%d/cmdline" % pid).replace(b"\0", b" ").decode("utf-8", "replace").strip()
    env = read_bytes("/proc/%d/environ" % pid)
    ancestors.append({
        "pid": pid,
        "cmd": cmd,
        "env_readable": not env.startswith(b"<denied:"),
        "env_hit": secret in env,
    })
    pid = ppid_of(pid)

# Sibling/other-process environ sweep: only report pids, never env contents.
hits = []
for name in os.listdir("/proc"):
    if not name.isdigit():
        continue
    raw = read_bytes("/proc/%s/environ" % name)
    if not raw.startswith(b"<denied:") and secret in raw:
        hits.append(int(name))

json.dump({"ancestors": ancestors, "hits": hits}, open(out, "w"))
'''


def test_user_supervise_execs_clean_no_key_holding_grandparent(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_done(runs_dir, repo, "r-exec-clean")
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True)
    probe_out = tmp_path / "tree_probe.json"
    probe = tmp_path / "tree_probe.py"
    probe.write_text(_SEALED_TREE_PROBE, encoding="utf-8")
    secret_file = tmp_path / "probe_secret.txt"
    secret_file.write_text(SECRET, encoding="utf-8")
    cmd = [sys.executable, str(probe), str(probe_out), str(secret_file)]
    _write_json(
        qdir / "001.json",
        {"run_id": "r-exec-clean", "sealed_checks": {"cmd": cmd, "cwd": "/tmp", "timeout_s": 20}},
    )
    env = base_env(
        {
            "AGENTKIT_API_KEY": SECRET,
            "OPENAI_API_KEY": OPENAI_SECRET,
            "NON_BLACKLISTED_AWS_SECRET_ACCESS_KEY": "aws-extra-FAKE",
        }
    )
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env, timeout=30
    )
    assert rc == 0, (out, raw, err)
    assert out["drained"] == 1
    data = json.loads(probe_out.read_text(encoding="utf-8"))
    assert data["hits"] == [], "a readable process environment still held the key"
    for anc in data["ancestors"]:
        assert anc["env_hit"] is False, anc
    supervise_ancestors = [
        a
        for a in data["ancestors"]
        if "-m agentkit supervise" in a["cmd"] and str(runs_dir) in a["cmd"]
    ]
    # Before the execve fix there were two: the outer waiting CLI (with the
    # key in its env) and the inner clean supervisor.
    assert len(supervise_ancestors) <= 1, [a["pid"] for a in supervise_ancestors]


# ---------------------------------------------------------------------------
# 2. Same-uid memory/environ: dumpable=0 while key-holding; doctor warning
# ---------------------------------------------------------------------------

def _find_process_with_arg(arg: str) -> list[int]:
    out = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if arg in _proc_cmdline(pid):
            out.append(pid)
    return out


class _SleepyModelServer:
    """Local OpenAI-compatible endpoint returning a blocking bash tool call."""

    def __init__(self, command: str = "sleep 20"):
        self.command = command
        self.calls: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                outer.calls.append(
                    {
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                    }
                )
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_issue63_sleep",
                                            "type": "function",
                                            "function": {
                                                "name": "bash",
                                                "arguments": json.dumps(
                                                    {"command": outer.command}
                                                ),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        port = int(self.server.server_address[1])
        return f"http://127.0.0.1:{port}/v1"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def test_key_holding_worker_is_dumpable_zero_and_sibling_guardian_env_clean(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    with _SleepyModelServer("sleep 20") as model:
        env = base_env(
            {
                "AGENTKIT_MODEL": "issue63-fake-model",
                "AGENTKIT_API_BASE": model.base,
                "AGENTKIT_API_KEY": SECRET,
                "AGENTKIT_MODEL_CLIENT": "minimal",
                **NON_BLACKLIST_VARS,
            }
        )
        rc, out, raw, err = run_cli(
            ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir), "--insecure-key-in-worker"],
            env=env,
        )
        assert rc == 0, (out, raw, err)
        run_id = out["run_id"]
        status_path = runs_dir / run_id / "status.json"
        status = _wait_for(
            lambda: (s := json.loads(status_path.read_text())) if status_path.is_file() and json.loads(status_path.read_text()).get("pid") else None,
            timeout=15,
        )
        worker_pid = int(status["pid"])
        assert status.get("key_mode") == "insecure_in_worker", status
        # The endpoint sees the real key only after the worker reads it from
        # the private --api-key-fd pipe on the legacy insecure path.
        assert _wait_for(lambda: bool(model.calls), timeout=15)
        assert model.calls[0]["authorization"] == f"Bearer {SECRET}", model.calls
        try:
            worker_cmdline = Path(f"/proc/{worker_pid}/cmdline").read_bytes()
            assert b"--api-key-fd" in worker_cmdline
            assert SECRET.encode() not in worker_cmdline

            # The worker is actively holding the key in memory.  On Linux,
            # PR_SET_DUMPABLE=0 makes /proc/<pid>/environ root-owned/unreadable.
            proc_env = Path(f"/proc/{worker_pid}/environ")
            if os.getuid() != 0:
                _wait_for(
                    lambda: os.stat(proc_env).st_uid != os.getuid(),
                    timeout=10,
                )
            try:
                raw_env = proc_env.read_bytes()
            except PermissionError:
                raw_env = b""
            assert SECRET.encode() not in raw_env
            for value in NON_BLACKLIST_VARS.values():
                assert value.encode() not in raw_env

            # Find the guardian (sibling of the worker) and verify its env is
            # readable, clean, and does not carry the non-blacklisted credentials.
            guardians = [
                pid for pid in _find_process_with_arg("--guardian") if run_id in _proc_cmdline(pid)
            ]
            assert guardians, "guardian sibling not found"
            guardian = guardians[0]
            genv = Path(f"/proc/{guardian}/environ").read_bytes()
            blob = genv.decode("utf-8", "replace")
            assert SECRET not in blob
            for name in NON_BLACKLIST_VARS:
                assert name not in blob, f"{name} leaked to guardian env"

            # /proc/<pid>/mem: when Yama allows access to a non-key-holding
            # sibling, the key holder must still be blocked by dumpable=0.
            try:
                fd = os.open(f"/proc/{guardian}/mem", os.O_RDONLY)
                os.close(fd)
                yama_allows = True
            except PermissionError:
                yama_allows = False
            if yama_allows:
                with pytest.raises(PermissionError):
                    fd = os.open(f"/proc/{worker_pid}/mem", os.O_RDONLY)
                    os.close(fd)
            elif os.getuid() != 0:
                assert os.stat(proc_env).st_uid != os.getuid()
        finally:
            run_cli(["run", "cancel", run_id, "--runs-dir", str(runs_dir)], env=env)


def test_user_supervise_supervisor_is_dumpable_zero_and_only_one_supervise_process(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_done(runs_dir, repo, "r-sup-dump")
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True)
    marker = tmp_path / "sealed_started"
    check = [
        sys.executable,
        "-c",
        f"import pathlib,time; pathlib.Path({str(marker)!r}).write_text('1'); time.sleep(2.0)",
    ]
    _write_json(
        qdir / "001.json",
        {"run_id": "r-sup-dump", "sealed_checks": {"cmd": check, "cwd": "/tmp", "timeout_s": 20}},
    )
    env = base_env({"AGENTKIT_API_KEY": SECRET, "OPENAI_API_KEY": OPENAI_SECRET})
    proc = subprocess.Popen(
        [sys.executable, "-m", "agentkit", "supervise", "--once", "--runs-dir", str(runs_dir)],
        env=env,
        cwd=str(NEXT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for(marker.exists, timeout=15)
        supervise_pids = []
        for pid in _find_process_with_arg("supervise"):
            cmd = _proc_cmdline(pid)
            if str(runs_dir) in cmd and "agentkit" in cmd:
                supervise_pids.append(pid)
        assert len(supervise_pids) == 1, [(_p, _proc_cmdline(_p)) for _p in supervise_pids]
        sup_pid = supervise_pids[0]
        try:
            raw_env = Path(f"/proc/{sup_pid}/environ").read_bytes()
        except PermissionError:
            raw_env = b""
        assert SECRET.encode() not in raw_env
        assert b"AGENTKIT_API_KEY" not in raw_env
        if os.getuid() != 0:
            # key-holding supervisor is dumpable=0
            assert os.stat(f"/proc/{sup_pid}/environ").st_uid != os.getuid()
    finally:
        stdout, stderr = proc.communicate(timeout=25)
    assert proc.returncode == 0, (stdout, stderr)
    assert json.loads(stdout.strip())["drained"] == 1


def test_doctor_warns_no_sandbox_or_uid_separation(tmp_path):
    env = base_env(
        {
            "AGENTKIT_MODEL": "m",
            "AGENTKIT_API_BASE": "http://127.0.0.1:9/v1",
            "AGENTKIT_API_KEY": SECRET,
        }
    )
    rc, report, raw, err = run_cli(
        ["doctor", "--runs-dir", str(tmp_path / "runs")], env=env
    )
    assert rc == 0, (raw, err)
    blob = raw.lower()
    assert "sandbox" in blob
    assert "uid" in blob
    assert "warning" in blob or "warn" in blob


# ---------------------------------------------------------------------------
# 3. Worker env whitelist + Docker forwarding
# ---------------------------------------------------------------------------

def test_store_worker_env_is_whitelist_and_blocks_non_blacklisted_names():
    from pathlib import Path

    from agentkit import store as st

    base = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/tester",
        "LANG": "C.UTF-8",
        "TERM": "xterm-256color",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": "/tmp",
        "UNLISTED_SAFE_LOOKING_VAR": "must-not-pass",
        **NON_BLACKLIST_VARS,
        **ALT_SPELLINGS,
        "AGENTKIT_API_KEY": SECRET,
        "OPENAI_API_KEY": OPENAI_SECRET,
        "MY_GITHUB_TOKEN": "ghp_test_issue63",
    }
    env = st.worker_env(base)
    assert env.get("PATH") == "/usr/bin:/bin"
    # Issue #96: HOME is no longer passed through from the manager; worker_env
    # pins a fresh private isolated HOME instead.
    assert Path(env["HOME"]) != Path("/home/tester")
    assert Path(env["HOME"]).is_dir()
    assert env.get("LANG") == "C.UTF-8"
    assert env.get("TERM") == "xterm-256color"
    assert "UNLISTED_SAFE_LOOKING_VAR" not in env
    leaked_values = {SECRET, OPENAI_SECRET, "ghp_test_issue63", *NON_BLACKLIST_VARS.values(), *ALT_SPELLINGS.values()}
    serialized = json.dumps(env)
    for value in leaked_values:
        assert value not in serialized, "credential leaked into worker_env"
    for name in (*NON_BLACKLIST_VARS, *ALT_SPELLINGS):
        assert name not in env


def test_worker_env_integration_blocks_non_blacklisted_vars(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    stub = write_stub(
        tmp_path, ["env > env_dump.txt", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
    )
    env = base_env(
        {
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            "AGENTKIT_API_KEY": SECRET,
            **NON_BLACKLIST_VARS,
            **ALT_SPELLINGS,
        }
    )
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir), "--insecure-key-in-worker"],
        env=env,
    )
    assert rc == 0, (out, raw, err)
    final = wait_terminal(runs_dir, out["run_id"], env)
    assert final["state"] in ("done", "failed")
    dump = (runs_dir / "worktrees" / out["run_id"] / "env_dump.txt").read_text(
        encoding="utf-8", errors="replace"
    )
    for name, value in {**NON_BLACKLIST_VARS, **ALT_SPELLINGS}.items():
        assert name not in dump, f"{name} reached worker bash"
        assert value not in dump, f"value of {name} reached worker bash"
    assert SECRET not in dump
    assert "PATH=" in dump


def test_docker_forwarding_uses_same_safe_whitelist():
    from agentkit import runner

    spec = {
        "class": "docker",
        "image": "img:1",
        "cwd": "/testbed",
        "forward_env": [
            "SAFE_FORWARD",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_ACCESS_KEY_ID",
            "LITELLM_MASTER_KEY",
            "DB_PASSWORD",
            "AGENTKIT_API_KEY",
        ],
    }
    snapshot = {
        "SAFE_FORWARD": "visible",
        **NON_BLACKLIST_VARS,
        "AGENTKIT_API_KEY": SECRET,
    }
    kwargs = runner._docker_environment_kwargs(spec, {}, snapshot, brief={})
    forwarded = kwargs["forward_env"]
    assert "SAFE_FORWARD" in forwarded
    for bad in (*NON_BLACKLIST_VARS, "AGENTKIT_API_KEY"):
        assert bad not in forwarded
    assert kwargs["env"] == {}


# ---------------------------------------------------------------------------
# 4. Redaction: API_BASE creds + encoded key forms everywhere
# ---------------------------------------------------------------------------

def test_redact_secrets_url_credentials_and_base64_hex_forms():
    import agentkit.runner as runner

    b64 = base64.b64encode(SECRET.encode()).decode()
    b64url = base64.urlsafe_b64encode(SECRET.encode()).decode()
    hx = SECRET.encode().hex()
    api_base = f"http://{URL_USER}:{URL_PASS}@example.test/v1?api-key={URL_QUERY_SECRET}"
    payload = {
        "api_base": api_base,
        "plain": f"key={SECRET}",
        "b64": b64,
        "b64url": b64url,
        "hex": hx,
        "HEX": hx.upper(),
        "nested": {"token": SECRET, "note": [SECRET, b64, hx]},
    }
    out = runner.redact_secrets(payload, SECRET)
    blob = json.dumps(out)
    for leaked in (
        SECRET,
        b64,
        b64url,
        hx,
        hx.upper(),
        URL_USER,
        URL_PASS,
        URL_QUERY_SECRET,
    ):
        assert leaked not in blob, f"leaked {leaked!r}: {out}"


def test_minimal_model_serialization_redacts_api_base_credentials():
    import agentkit.runner as runner

    api_base = f"http://{URL_USER}:{URL_PASS}@example.test/v1?api-key={URL_QUERY_SECRET}"
    model = runner.build_model(
        {"context_window": 1000},
        {
            "AGENTKIT_MODEL": "fake-model",
            "AGENTKIT_API_BASE": api_base,
            "AGENTKIT_API_KEY": SECRET,
            "AGENTKIT_MODEL_CLIENT": "minimal",
        },
    )
    blob = json.dumps(model.serialize())
    for leaked in (SECRET, URL_USER, URL_PASS, URL_QUERY_SECRET):
        assert leaked not in blob, blob


def _write_encoded_secret_script(path: Path, secret: str) -> None:
    b64 = base64.b64encode(secret.encode()).decode()
    hx = secret.encode().hex()
    path.write_text(
        "import pathlib\n"
        f"s = {secret!r}\n"
        f"b64 = {b64!r}\n"
        f"hx = {hx!r}\n"
        "pathlib.Path('hello.txt').write_text('\\n'.join([s, b64, hx]) + '\\n')\n"
        "pathlib.Path('leak-' + hx + '.txt').write_text('x\\n')\n"
        "print(s)\n"
        "print(b64)\n"
        "print(hx)\n",
        encoding="utf-8",
    )


class _CommandUpstream:
    """Tiny OpenAI-compatible upstream returning one bash tool call."""

    def __init__(self, command: str):
        self.command = command
        self.calls: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.calls.append({"path": self.path, "body": body})
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {
                                                "name": "bash",
                                                "arguments": json.dumps(
                                                    {"command": outer.command}
                                                ),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def test_encoded_key_and_url_credentials_redacted_from_run_artifacts(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    script = tmp_path / "write_encoded.py"
    _write_encoded_secret_script(script, SECRET)
    # Associate a sealed check so the supervisor writes an inbox card whose
    # diffstat includes the hex-named leaked file.
    (runs_dir / "queue").mkdir(parents=True)
    _write_json(
        runs_dir / "queue" / "001.json",
        {
            "key": "job-issue63-redact",
            "sealed_checks": {
                "cmd": [sys.executable, "-c", "import sys; sys.exit(0)"],
                "cwd": "/tmp",
                "timeout_s": 20,
            },
        },
    )
    # Issue #112 K3: a polling `run status` process must not read the key.  Use
    # a real keyed worker run (not a stub) so the key-holding worker itself
    # detects the exact process-key occurrences in data artifacts.
    command = f"echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT; {sys.executable} {script}"
    with _CommandUpstream(command) as up:
        env = base_env(
            {
                "AGENTKIT_MODEL": "fake-model",
                "AGENTKIT_MODEL_CLIENT": "minimal",
                "AGENTKIT_API_KEY": SECRET,
                "AGENTKIT_API_BASE": (
                    f"http://{URL_USER}:{URL_PASS}@127.0.0.1:{up.port}/v1"
                    f"?api-key={URL_QUERY_SECRET}"
                ),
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
                "job-issue63-redact",
                "--insecure-key-in-worker",
                "--runs-dir",
                str(runs_dir),
            ],
            env=env,
        )
        assert rc == 0, (out, raw, err)
        run_id = out["run_id"]
        status_path = runs_dir / run_id / "status.json"
        status = None
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                status = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                status = None
            if isinstance(status, dict) and status.get("state") in ("done", "failed"):
                break
            time.sleep(0.05)
        assert isinstance(status, dict) and status.get("state") == "done", status
        # The key-holding worker set the flag at finalize, BEFORE any polling
        # CLI (which now has no key) reads status.
        assert status.get("artifact_secret_detected") is True, status
        assert "patch.diff" in status.get("artifact_secret_paths", []), status
        assert status.get("artifact_secret_warning"), status
        assert up.calls, "keyed worker never reached the pinned upstream"

        final = wait_terminal(runs_dir, run_id, env)
        assert final["state"] == "done", final
        card = runs_dir / "inbox" / f"{run_id}.json"
        _wait_for(card.is_file, timeout=20)
        run_dir = runs_dir / run_id
    b64 = base64.b64encode(SECRET.encode()).decode()
    hx = SECRET.encode().hex()
    forms = [SECRET, b64, hx, hx.upper(), URL_USER, URL_PASS, URL_QUERY_SECRET]
    # Issue #100 data-artifact contract: patch.diff is data, not a log.  An
    # exact process-key occurrence is never silently rewritten; it stays
    # byte-exact and is flagged loudly in status instead.
    patch_text = (run_dir / "patch.diff").read_text(encoding="utf-8", errors="replace")
    assert SECRET in patch_text and b64 in patch_text and hx in patch_text
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    assert status.get("artifact_secret_detected") is True, status
    assert "patch.diff" in status.get("artifact_secret_paths", []), status
    assert status.get("artifact_secret_warning"), status
    # Log/free-text surfaces still redact every known-secret form.
    targets = [
        run_dir / "trajectory.json",
        run_dir / "events.jsonl",
        run_dir / "worker.log",
        card,
    ]
    for path in targets:
        text = path.read_text(encoding="utf-8", errors="replace")
        for form in forms:
            assert form not in text, f"leak in {path.name}: {form!r}"


class _LeakyErrorServer:
    def __init__(self, response_text: str):
        self.response_text = response_text
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = outer.response_text.encode()
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def test_worker_log_and_error_artifacts_redact_encoded_key(tmp_path, repo):
    b64 = base64.b64encode(SECRET.encode()).decode()
    hx = SECRET.encode().hex()
    response = f"server echoed {SECRET} {b64} {hx}"
    with _LeakyErrorServer(response) as srv:
        runs_dir = tmp_path / "runs"
        port = srv.server.server_address[1]
        env = base_env(
            {
                "AGENTKIT_MODEL": "fake-model",
                "AGENTKIT_API_BASE": f"http://127.0.0.1:{port}/v1",
                "AGENTKIT_API_KEY": SECRET,
                "AGENTKIT_MODEL_CLIENT": "minimal",
            }
        )
        rc, out, raw, err = run_cli(
            ["run", "start", "--repo", str(repo), "--task", "t", "--runs-dir", str(runs_dir)],
            env=env,
        )
        assert rc == 0, (out, raw, err)
        final = wait_terminal(runs_dir, out["run_id"], env, timeout=30)
        assert final["state"] == "failed" and final["reason"] == "model_error", final
        def _cards():
            inbox = runs_dir / "inbox"
            return sorted(inbox.glob("*.json")) if inbox.is_dir() else []

        _wait_for(lambda: bool(_cards()), timeout=20)
        # The first model_error may trigger one deterministic retry; scan every
        # run artifact and every escalation card produced by the chain.
        targets = list((runs_dir / out["run_id"]).rglob("*"))
        for rd in runs_dir.iterdir():
            if rd.is_dir() and rd.name not in ("worktrees", "queue", "inbox", "groups"):
                targets.extend(rd.rglob("*"))
        targets.extend(_cards())
        for path in targets:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for form in (SECRET, b64, hx):
                assert form not in text, f"leak in {path}: {form!r}"


def test_submit_marker_trailing_output_is_not_terminal_before_slice_b(tmp_path):
    """Slice A preserves vendor leading-marker semantics only.

    #114 owns any terminal/trailing-marker changes.  Here, output that merely
    ends with the submission marker must not raise Submitted.
    """
    from minisweagent.exceptions import Submitted

    from agentkit.runner import SUBMIT_MARKER, _make_local_environment

    worker_env = _make_local_environment(str(tmp_path), {}, tmp_path)
    with pytest.raises(Submitted):
        worker_env._check_finished(
            {"output": f"{SUBMIT_MARKER}\n", "returncode": 0}
        )
    worker_env._check_finished(
        {
            "output": f"pre-marker output\n{SUBMIT_MARKER}\n",
            "returncode": 0,
        }
    )


def test_redact_structured_scrubs_artifact_secret_warning_and_preserves_bool():
    """Secret-flagged warning text redacts; boolean flags stay booleans."""
    from agentkit import store

    fake_key = "sk-test-FAKE-artifact-warning-secret-0123456789"
    for flag in (True, False):
        payload = {
            "artifact_secret_detected": flag,
            "artifact_secret_warning": f"known process API key found: {fake_key}",
        }
        redacted = store.redact_structured(payload, extra_secrets=[fake_key])
        assert redacted["artifact_secret_detected"] is flag
        assert fake_key not in str(redacted["artifact_secret_warning"])
        assert redacted["artifact_secret_warning"] != payload["artifact_secret_warning"]
