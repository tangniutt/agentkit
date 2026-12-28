"""Tests for terminal events and the deterministic one-shot supervisor."""

import json
import shlex
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from conftest import base_env, run_cli, write_stub


def _run_dirs(runs_dir: Path) -> list[Path]:
    if not runs_dir.is_dir():
        return []
    return sorted(
        p
        for p in runs_dir.iterdir()
        if p.is_dir()
        and p.name not in ("worktrees", "queue", "inbox")
        and (p / "status.json").is_file()
    )


def _terminal_events(run_dir: Path) -> list[dict]:
    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [e for e in events if e.get("kind") == "terminal"]


def _wait_for(predicate, timeout: float = 20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("condition not reached before timeout")


def _synthetic_terminal_run(
    runs_dir: Path,
    repo: Path,
    run_id: str,
    *,
    state: str,
    reason: str | None,
    key: str | None,
    detail: str = "WORKER_FREE_TEXT_MUST_NOT_LEAK",
    diffstat: str = "",
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)
    brief = {
        "run_id": run_id,
        "repo": str(repo),
        "task": "synthetic task",
        "key": key,
        "base": "HEAD",
        "wall_minutes": 1,
    }
    (run_dir / "brief.json").write_text(json.dumps(brief), encoding="utf-8")
    status = {
        "run_id": run_id,
        "state": state,
        "reason": reason,
        "detail": detail,
        "diffstat": diffstat,
        "elapsed_s": 1,
        "wall_limit_s": 60,
    }
    (run_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
    event = {
        "v": 1,
        "id": f"{run_id}:1",
        "seq": 1,
        "ts": 1.0,
        "run_id": run_id,
        "kind": "terminal",
        "state": state,
        "reason": reason,
        "next": f"agentkit run result {run_id}",
        "paths": {
            "status": str((run_dir / "status.json").resolve()),
            "patch": str((run_dir / "patch.diff").resolve()),
        },
        "diffstat": diffstat,
    }
    (run_dir / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    return run_dir


def test_terminal_event_written_without_free_text(tmp_path, repo):
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    runs_dir = tmp_path / "runs"
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--key", "k1",
         "--runs-dir", str(runs_dir)],
        env=env,
    )
    assert rc == 0, (out, err)
    run_id = out["run_id"]
    deadline = time.time() + 20
    while time.time() < deadline:
        status = json.loads((runs_dir / run_id / "status.json").read_text())
        if status["state"] in ("done", "failed"):
            break
        time.sleep(0.1)
    events = [json.loads(l) for l in (runs_dir / run_id / "events.jsonl").read_text().splitlines() if l.strip()]
    terms = [e for e in events if e["kind"] == "terminal"]
    assert len(terms) == 1
    ev = terms[0]
    assert ev["v"] == 1
    assert ev["id"] == f"{run_id}:{ev['seq']}"
    assert ev["run_id"] == run_id and ev["state"] == "failed"
    assert ev["paths"]["status"] == str((runs_dir / run_id / "status.json").resolve())
    assert set(ev) == {
        "v", "id", "seq", "ts", "run_id", "kind", "state", "reason", "next",
        "paths", "diffstat",
    }
    assert "detail" not in ev


def test_non_infra_failure_writes_card_only(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_terminal_run(
        runs_dir, repo, "r-fail", state="failed", reason="wall_limit", key="k-wall"
    )
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert rc == 0, (out, raw, err)
    assert len(raw.splitlines()) == 1
    assert out["drained"] == 1
    assert len(_run_dirs(runs_dir)) == 1
    card_path = runs_dir / "inbox" / "r-fail.json"
    assert card_path.is_file()
    card = json.loads(card_path.read_text())
    assert card["run_id"] == "r-fail"
    assert card["event_id"] == "r-fail:1"
    assert card["reason"] == "wall_limit"
    assert card["retry_count"] == 0
    assert "WORKER_FREE_TEXT_MUST_NOT_LEAK" not in card_path.read_text()
    assert set(card) == {
        "run_id", "event_id", "kind", "reason", "duty_actions", "retry_count",
        "diffstat", "paths", "recommended_next",
    }
    state = json.loads((runs_dir / "r-fail" / "supervisor-state.json").read_text())
    assert set(state) == {
        "acked_id", "actions", "retry_count", "restart_used", "next_started",
    }
    assert state["acked_id"] == "r-fail:1"


def test_supervise_duplicate_invoke_is_noop(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_terminal_run(
        runs_dir, repo, "r-dup", state="failed", reason="empty_submission", key="k-dup"
    )
    rc1, out1, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc1 == 0 and out1["drained"] == 1
    card = runs_dir / "inbox" / "r-dup.json"
    before = card.read_text()
    rc2, out2, raw2, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc2 == 0 and out2["drained"] == 0, out2
    assert len(raw2.splitlines()) == 1
    assert card.read_text() == before
    assert len(_run_dirs(runs_dir)) == 1


def test_infra_death_restarts_once_then_escalates(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_terminal_run(
        runs_dir, repo, "r-orig", state="failed", reason="model_error", key="job-1"
    )
    env = base_env({"AGENTKIT_MODEL": "", "AGENTKIT_API_BASE": "", "AGENTKIT_MODEL_CLIENT": "minimal"})
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, raw, err)
    dirs = _run_dirs(runs_dir)
    assert len(dirs) == 2, [d.name for d in dirs]
    retry_dirs = [
        d for d in dirs
        if json.loads((d / "brief.json").read_text()).get("key") == "job-1-retry1"
    ]
    assert len(retry_dirs) == 1
    retry_dir = retry_dirs[0]
    orig_state = json.loads((runs_dir / "r-orig" / "supervisor-state.json").read_text())
    assert orig_state["restart_used"] is True
    assert orig_state["retry_count"] == 1

    # Wait for the retry run to die from the same (model) error; its terminal
    # hook should escalate rather than start a third run.
    deadline = time.time() + 20
    while time.time() < deadline:
        status = json.loads((retry_dir / "status.json").read_text())
        if status.get("state") == "failed":
            break
        time.sleep(0.1)
    card_path = runs_dir / "inbox" / f"{retry_dir.name}.json"
    _wait_for(lambda: card_path.is_file())
    assert len(_run_dirs(runs_dir)) == 2
    card = json.loads(card_path.read_text())
    assert card["reason"] == "model_error"
    assert card["retry_count"] == 1


def test_done_launches_queued_brief_once(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    queue_dir = runs_dir / "queue"
    queue_dir.mkdir(parents=True)
    (queue_dir / "001.json").write_text(
        json.dumps({"key": "queued-head", "repo": str(repo), "task": "head task",
                    "wall_minutes": 2}),
        encoding="utf-8",
    )
    (queue_dir / "002.json").write_text(
        json.dumps({"key": "queued-tail", "repo": str(repo), "task": "tail task",
                    "wall_minutes": 2}),
        encoding="utf-8",
    )
    # The supervisor-launched head uses the same stub as the first run.  Use a
    # marker so the first run completes immediately while the head worker blocks
    # until the test releases it; this removes the legitimate fast-chain timing
    # race in the assertions below (issue #74).
    head_started = tmp_path / "head-started.flag"
    release_head = tmp_path / "release-head.flag"
    gate = (
        f"if [ ! -f {shlex.quote(str(head_started))} ]; then "
        f"touch {shlex.quote(str(head_started))}; "
        f"else while [ ! -f {shlex.quote(str(release_head))} ]; do sleep 0.02; done; fi"
    )
    stub = write_stub(tmp_path, [gate, "printf 'x\\n' >> hello.txt",
                                 "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    try:
        rc, out, raw, err = run_cli(
            ["run", "start", "--repo", str(repo), "--task", "first", "--key", "head-run",
             "--runs-dir", str(runs_dir)],
            env=env,
        )
        assert rc == 0, (out, err)
        first_id = out["run_id"]
        deadline = time.time() + 20
        while time.time() < deadline:
            rc_status, status, _, _ = run_cli(
                ["run", "status", first_id, "--runs-dir", str(runs_dir)], env=env
            )
            if status and status.get("state") in ("done", "failed"):
                break
            time.sleep(0.1)
        # Head queue item is consumed exactly once; tail stays.
        assert not (queue_dir / "001.json").exists()
        assert (queue_dir / "002.json").exists()
        launched = [
            d for d in _run_dirs(runs_dir)
            if json.loads((d / "brief.json").read_text()).get("key") == "queued-head"
        ]
        assert len(launched) == 1
        state = json.loads((runs_dir / first_id / "supervisor-state.json").read_text())
        assert state["next_started"] is True

        # Duplicate invoke must not launch a new run or consume the tail item.
        rc2, out2, _, _ = run_cli(
            ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
        )
        assert rc2 == 0 and out2["drained"] == 0
        assert (queue_dir / "002.json").exists()
    finally:
        release_head.write_text("go", encoding="utf-8")


def test_quota_model_errors_escalate_without_restart(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    cases = [
        ("r-quota-ratelimit", "RateLimitError: request throttled"),
        ("r-quota-rate-limit", "rate limit exceeded"),
        ("r-quota-quota", "insufficient QUOTA for this billing period"),
        ("r-quota-http", "model HTTP 429: too many requests"),
    ]
    for run_id, detail in cases:
        _synthetic_terminal_run(
            runs_dir,
            repo,
            run_id,
            state="failed",
            reason="model_error",
            key=f"key-{run_id}",
            detail=detail,
        )

    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert rc == 0, (out, raw, err)
    assert out["drained"] == len(cases), out
    assert out["restarts"] == [], out
    assert out["actions"] == ["escalate"], out
    assert len(_run_dirs(runs_dir)) == len(cases)

    for run_id, _detail in cases:
        card_path = runs_dir / "inbox" / f"{run_id}.json"
        assert card_path.is_file()
        card = json.loads(card_path.read_text())
        assert card["reason"] == "model_error"
        assert card["duty_actions"] == ["escalate"]
        assert card["retry_count"] == 0
        # Worker free text (including the rate-limit message) never enters cards.
        text = card_path.read_text()
        assert "RateLimit" not in text
        assert "rate limit" not in text.lower()
        assert "429" not in text
        state = json.loads(
            (runs_dir / run_id / "supervisor-state.json").read_text()
        )
        assert state["restart_used"] is False
        assert state["retry_count"] == 0
        assert state["acked_id"]


def _failing_model_server():
    calls: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 (stdlib naming)
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            calls.append(
                {
                    "authorization": self.headers.get("Authorization"),
                    "model": body.get("model"),
                }
            )
            payload = b'{"error":{"message":"simulated upstream failure"}}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, calls


def test_restart_child_inherits_supervisor_agentkit_env(tmp_path, repo):
    server, calls = _failing_model_server()
    secret = "sk-restart-secret-value"
    try:
        runs_dir = tmp_path / "runs"
        env = base_env(
            {
                "AGENTKIT_MODEL": "restart-model",
                "AGENTKIT_API_BASE": f"http://127.0.0.1:{server.server_address[1]}/v1",
                "AGENTKIT_API_KEY": secret,
                "AGENTKIT_MODEL_CLIENT": "minimal",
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
                "job-env-restart",
                "--runs-dir",
                str(runs_dir),
            ],
            env=env,
        )
        assert rc == 0, (out, raw, err)
        original_id = out["run_id"]

        # The first attempt fails model_error -> supervisor auto-restarts; the
        # retry worker must reach the endpoint with the inherited credentials.
        _wait_for(lambda: len(calls) >= 2, timeout=25.0)
        retry_dirs = [d for d in _run_dirs(runs_dir) if d.name != original_id]
        assert len(retry_dirs) == 1, [d.name for d in _run_dirs(runs_dir)]
        retry_dir = retry_dirs[0]
        card_path = runs_dir / "inbox" / f"{retry_dir.name}.json"
        _wait_for(lambda: card_path.is_file(), timeout=20.0)
        assert len(calls) == 2, calls

        assert calls[0]["authorization"] == f"Bearer {secret}"
        assert calls[1]["authorization"] == f"Bearer {secret}"
        assert calls[1]["model"] == "restart-model"

        # The key must live only in process environment, never on disk.
        for path in runs_dir.rglob("*"):
            if path.is_file():
                assert secret not in path.read_text(encoding="utf-8", errors="ignore")
    finally:
        server.shutdown()
        server.server_close()
