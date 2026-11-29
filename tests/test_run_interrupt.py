# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

import pytest

from conftest import git

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")


def _reset_sigint():
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except FileNotFoundError:
        return False


def _wait_dead(pid, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return
        time.sleep(0.05)
    assert not _alive(pid), f"child {pid} survived interruption"


def _wait_child(repo, proc):
    path = repo / "child.pid"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        if proc.poll() is not None:
            out, err = proc.communicate()
            pytest.fail(f"agentkit exited before child start: {out} {err}")
        time.sleep(0.05)
    pytest.fail("child did not start")


def _assert_interrupted(env, reason, mcp=False):
    expected = {"ok", "data", "error", "truncated", "next"}
    if mcp:
        expected.add("next_tool")
    assert set(env) == expected
    if mcp:
        assert env["next_tool"] is None
    assert env["ok"] is False and env["data"] is None and env["truncated"] is False and env["next"] is None
    assert set(env["error"]) == {"what", "why", "next", "code", "run"}
    assert env["error"]["what"] == "interrupted"
    assert env["error"]["code"] == "AK-RUN-INTERRUPTED"
    assert reason in env["error"]["why"] and "child process group" in env["error"]["why"]
    assert env["error"]["next"] is None
    assert re.fullmatch(r"r\d{10}[0-9a-f]{4}", env["error"]["run"])


@pytest.mark.parametrize("kind", ["run", "verify"])
@pytest.mark.parametrize("sig,reason,code", [(signal.SIGINT, "SIGINT", 130), (signal.SIGTERM, "SIGTERM", 143)])
def test_cli_signal_kills_check_process_group(gitrepo, kind, sig, reason, code):
    if kind == "verify":
        git(gitrepo, "commit", "--allow-empty", "-qm", "init")
    pid_file = gitrepo / "child.pid"
    command = f"echo $$ > {shlex.quote(str(pid_file))}; exec sleep 30"
    argv = [sys.executable, "-m", "agentkit"]
    argv += ["run", command] if kind == "run" else ["verify", "--check", command]
    proc = subprocess.Popen(argv, cwd=gitrepo, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", start_new_session=True, preexec_fn=_reset_sigint)
    child = None
    try:
        child = _wait_child(gitrepo, proc)
        if sig == signal.SIGINT:
            os.killpg(proc.pid, sig)
        else:
            proc.send_signal(sig)
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == code and err == ""
        assert out.count("\n") == 1
        _assert_interrupted(json.loads(out), reason)
        _wait_dead(child)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        if child is not None and _alive(child):
            os.killpg(child, signal.SIGKILL)


def _meta():
    return {"_meta": {"io.modelcontextprotocol/protocolVersion": "2025-11-25"}}


def _send(proc, message):
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()


def _start_mcp(repo):
    proc = subprocess.Popen([sys.executable, "-m", "agentkit", "--root", str(repo), "mcp"],
                            cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", start_new_session=True, preexec_fn=_reset_sigint)
    messages = queue.Queue()

    def read_stdout():
        for line in proc.stdout:
            messages.put(line)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    try:
        _send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                                "clientInfo": {"name": "test", "version": "1"}}})
        initialized = json.loads(messages.get(timeout=10))
        assert initialized["id"] == 1 and "result" in initialized
        _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": _meta()})
        return proc, messages, reader
    except BaseException:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        raise


@pytest.mark.parametrize("mode,reason,code", [
    ("exit", "MCP server exit", 0),
    ("cancel", "MCP cancellation", 0),
    ("sigint", "SIGINT", 130),
    ("sigterm", "SIGTERM", 143),
])
def test_mcp_cleanup_kills_tool_process_group(repo, mode, reason, code):
    proc, messages, reader = _start_mcp(repo)
    child = None
    try:
        command = f"echo $$ > {shlex.quote(str(repo / 'child.pid'))}; exec sleep 30"
        _send(proc, {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                     "params": {**_meta(), "name": "agentkit_run", "arguments": {"command": command}}})
        child = _wait_child(repo, proc)
        if mode == "exit":
            _send(proc, {"jsonrpc": "2.0", "method": "exit", "params": _meta()})
        elif mode == "cancel":
            _send(proc, {"jsonrpc": "2.0", "method": "notifications/cancelled",
                         "params": {**_meta(), "requestId": 7}})
            proc.stdin.close()
            proc.stdin = None
        elif mode == "sigint":
            proc.send_signal(signal.SIGINT)
        else:
            proc.send_signal(signal.SIGTERM)
        response = json.loads(messages.get(timeout=15))
        assert response["id"] == 7 and "result" in response, response
        env = response["result"]["structuredContent"]
        _assert_interrupted(env, reason, mcp=True)
        assert response["result"]["isError"] is True
        proc.wait(timeout=15)
        assert proc.returncode == code
        assert proc.stderr.read() == ""
        _wait_dead(child)
        reader.join(timeout=2)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
        if child is not None and _alive(child):
            os.killpg(child, signal.SIGKILL)


def test_mcp_cancellation_covers_child_launch_race(repo):
    proc, messages, reader = _start_mcp(repo)
    reason = "MCP cancellation"
    try:
        command = f"echo $$ > {shlex.quote(str(repo / 'child.pid'))}; exec sleep 30"
        _send(proc, {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                     "params": {**_meta(), "name": "agentkit_run", "arguments": {"command": command}}})
        _send(proc, {"jsonrpc": "2.0", "method": "notifications/cancelled",
                     "params": {**_meta(), "requestId": 8}})
        proc.stdin.close()
        proc.stdin = None
        response = json.loads(messages.get(timeout=15))
        assert response["id"] == 8 and "result" in response, response
        _assert_interrupted(response["result"]["structuredContent"], reason, mcp=True)
        proc.wait(timeout=15)
        assert proc.returncode == 0 and proc.stderr.read() == ""
        path = repo / "child.pid"
        if path.exists() and path.read_text().strip():
            _wait_dead(int(path.read_text()))
        reader.join(timeout=2)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
        path = repo / "child.pid"
        if path.exists() and path.read_text().strip():
            child = int(path.read_text())
            if _alive(child):
                os.killpg(child, signal.SIGKILL)


def test_mcp_piped_requests_complete_on_eof(repo):
    payload = "".join(json.dumps(message) + "\n" for message in [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": _meta()},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {**_meta(), "name": "agentkit_run", "arguments": {"command": "sleep 1; echo done"}}},
    ])
    proc = subprocess.run([sys.executable, "-m", "agentkit", "--root", str(repo), "mcp"],
                          input=payload, capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert proc.returncode == 0 and proc.stderr == ""
    responses = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [response["id"] for response in responses] == [1, 2]
    result = responses[1]["result"]
    env = result["structuredContent"]
    assert result["isError"] is False
    assert env["ok"] is True and env["error"] is None
    assert env["data"]["exit_code"] == 0 and "done" in env["data"]["stdout_tail"]
