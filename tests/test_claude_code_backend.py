# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Claude Code CLI adapter: argv construction, stream-json parsing, stop and failure mapping."""
import json
import sys
import time
from pathlib import Path

import pytest

from agentkit.backends import (ClaudeCodeBackend, backend_capabilities, claude_code_available,
                               claude_code_config, claude_code_prices, claude_code_usd_budget_known)


def _script(tmp_path: Path, mode: str = "ok") -> Path:
    path = tmp_path / "fake_claude.py"
    path.write_text(f'''import json, os, sys
from pathlib import Path
mode = {mode!r}
args = sys.argv[1:]
prompt = args[args.index("-p") + 1] if "-p" in args else ""
capture = os.environ.get("AK_TEST_CAPTURE")
if capture:
    with open(capture, "a", encoding="utf-8") as f:
        f.write(json.dumps({{"args": args, "prompt": prompt,
            "api_key": os.environ.get("ANTHROPIC_API_KEY"),
            "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
            "cwd": os.getcwd()}}) + "\\n")
p = Path("calc.py")
p.write_text(p.read_text().replace("a - b", "a + b"))
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "ses_claude",
    "cwd": os.getcwd(), "model": "fake-model", "permissionMode": "default",
    "tools": ["Read", "Edit", "Bash"], "mcp_servers": []}}))
if mode == "noresult":
    sys.exit(0)
if mode == "exit1":
    sys.stderr.write("the CLI failed to start\\n")
    sys.exit(1)
if mode == "crash":
    print(json.dumps({{"type": "result", "subtype": "error_during_execution", "is_error": True,
        "session_id": "ses_claude", "result": "boom"}}))
    sys.exit(2)
if mode == "auth":
    print(json.dumps({{"type": "result", "subtype": "error_during_execution", "is_error": True,
        "session_id": "ses_claude", "result": "401 Unauthorized: invalid api key"}}))
    sys.exit(1)
if mode == "maxturns":
    print(json.dumps({{"type": "result", "subtype": "error_max_turns", "is_error": True,
        "session_id": "ses_claude", "result": "hit the turn limit"}}))
    sys.exit(0)
print(json.dumps({{"type": "assistant", "session_id": "ses_claude",
    "message": {{"id": "msg_1", "role": "assistant", "content": [
        {{"type": "text", "text": "fixed"}},
        {{"type": "tool_use", "id": "toolu_1", "name": "Edit", "input": {{}}}}]}}}}))
if mode == "stop":
    import time
    time.sleep(30)
usage = {{"input_tokens": 100, "output_tokens": 20,
    "cache_read_input_tokens": 11, "cache_creation_input_tokens": 13}}
result = {{"type": "result", "subtype": "success", "is_error": False,
    "session_id": "ses_claude", "result": "fixed", "usage": usage}}
if mode != "nocost":
    result["total_cost_usd"] = 0.25
print(json.dumps(result))
''', encoding="utf-8")
    return path


def _run(tmp_path: Path, *, mode="ok", budget=None, prior=None, session="",
         prices=(0, 0), cost_known=False, model="fake-model", key_env="", allowed_tools=None,
         resume=False, check_stop=None):
    work = tmp_path / "work"
    task_dir = tmp_path / "task"
    work.mkdir(exist_ok=True)
    task_dir.mkdir(exist_ok=True)
    (work / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    script = _script(tmp_path, mode)
    table = {"command": [sys.executable, str(script)], "model": model,
             "price_in": prices[0], "price_out": prices[1], "cost_known": cost_known,
             "key_env": key_env}
    if allowed_tools is not None:
        table["allowed_tools"] = allowed_tools
    cfg = {"workers": {"claude_code": table}}
    task = {"id": "t123abc", "goal": "fix add", "checks": ["pytest -q"], "allow": [], "model": model,
            "budget": budget or {"tokens": 0, "usd": 0, "minutes": 5},
            "prior": prior or {}, "backend_session": session, "resumes": resume}
    backend = ClaudeCodeBackend(cfg, task, work, task_dir,
                                check_stop=check_stop or (lambda: None))
    return backend, backend.run("memory", None), work, task_dir


def test_claude_code_stream_json_success_usage_and_session(tmp_path):
    backend, outcome, work, task_dir = _run(tmp_path)
    assert outcome.status == "submitted" and outcome.claim == "fixed"
    assert "a + b" in (work / "calc.py").read_text(encoding="utf-8")
    assert backend.session_id == "ses_claude" and backend.rounds == 1
    # input = input_tokens + cache_read + cache_creation; output = output_tokens
    assert backend.tokens_in == 124 and backend.tokens_out == 20
    assert backend.usd == pytest.approx(0.25)
    assert backend.cost_known is True
    events = [json.loads(x) for x in
              (task_dir / "claude-code-events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events[-1]["type"] == "result"


def test_claude_code_resume_passes_session_and_adds_prior_usage(tmp_path):
    backend, outcome, _work, _task_dir = _run(
        tmp_path, session="ses_old", resume=True,
        prior={"tokens_in": 1000, "tokens_out": 500, "usd": 0.01, "rounds": 3})
    assert outcome.status == "submitted"
    assert backend.tokens_in == 1124 and backend.tokens_out == 520
    assert backend.usd == pytest.approx(0.26) and backend.rounds == 4


def test_claude_code_argv_and_prompt(tmp_path, monkeypatch):
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AK_TEST_CAPTURE", str(capture))
    monkeypatch.setenv("CC_TEST_KEY", "cc-secret")
    _backend, outcome, _work, _task_dir = _run(
        tmp_path, model="claude-sonnet-4-5", key_env="CC_TEST_KEY",
        allowed_tools="Read,Edit,Bash")
    assert outcome.status == "submitted"
    call = json.loads(capture.read_text(encoding="utf-8").splitlines()[0])
    args = call["args"]
    # headless, streamed, no interactive/skip-permission flags
    assert args[0] == "-p"
    assert args[args.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in args
    assert args[args.index("--allowedTools") + 1] == "Read,Edit,Bash"
    # no round cap is passed to the CLI; rounds are telemetry only
    assert "--max-turns" not in args
    assert args[args.index("--model") + 1] == "claude-sonnet-4-5"
    assert "--resume" not in args
    assert "--dangerously-skip-permissions" not in args
    # dedicated key becomes ANTHROPIC_API_KEY; no shared key is leaked
    assert call["api_key"] == "cc-secret"
    assert call["cwd"] == str(tmp_path / "work")
    assert "Do not commit or push" in call["prompt"]
    assert "fix add" in call["prompt"]
    assert "pytest -q" in call["prompt"]
    assert "AgentKit will independently re-run" in call["prompt"]


def test_claude_code_resume_argv_carries_session(tmp_path, monkeypatch):
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AK_TEST_CAPTURE", str(capture))
    _run(tmp_path, session="ses_old", resume=True)
    args = json.loads(capture.read_text(encoding="utf-8").splitlines()[0])["args"]
    assert args[args.index("--resume") + 1] == "ses_old"


def test_claude_code_without_resume_does_not_pass_session(tmp_path, monkeypatch):
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AK_TEST_CAPTURE", str(capture))
    # a bare continue-with-brief run must not silently resume with --resume
    _run(tmp_path)
    args = json.loads(capture.read_text(encoding="utf-8").splitlines()[0])["args"]
    assert "--resume" not in args


def test_claude_code_stream_json_emits_tool_events(tmp_path):
    records = []

    class Events:
        def emit(self, event, **extra):
            records.append({"event": event, **extra})

    work = tmp_path / "work"
    task_dir = tmp_path / "task"
    work.mkdir()
    task_dir.mkdir()
    backend = ClaudeCodeBackend({"workers": {"claude_code": {}}}, {"id": "t123abc"}, work, task_dir, events=Events())
    backend._consume({"type": "system", "subtype": "init", "session_id": "ses_1", "model": "m"})
    backend._consume({"type": "assistant", "session_id": "ses_1", "message": {
        "id": "msg_1", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Edit", "input": {}}]}})
    kinds = [r["event"] for r in records]
    assert "backend_init" in kinds and "tool" in kinds
    tool = next(r for r in records if r["event"] == "tool")
    assert tool["tool"] == "Edit" and tool["session_id"] == "ses_1"
    assert tool["turn_id"] == "msg_1" and tool["item_id"] == "toolu_1"


def test_claude_code_rounds_are_counted_without_a_cap(tmp_path):
    """Rounds are telemetry: progress is reported every round, and no round count stops the worker."""
    progresses = []
    work = tmp_path / "work"
    task_dir = tmp_path / "task"
    work.mkdir()
    task_dir.mkdir()
    backend = ClaudeCodeBackend({"workers": {"claude_code": {}}}, {"id": "t123abc"},
                                work, task_dir, on_progress=progresses.append)
    first = backend._consume({"type": "assistant", "session_id": "s",
                              "message": {"content": [{"type": "text", "text": "a"}]}})
    assert first is None and backend.rounds == 1 and progresses
    second = backend._consume({"type": "assistant", "session_id": "s",
                               "message": {"content": [{"type": "text", "text": "b"}]}})
    assert second is None and backend.rounds == 2


def test_claude_code_result_max_turns_is_not_a_round_cap_stop(tmp_path):
    """A turn-limit result is an ordinary failure now; the worker is not stopped as 'rounds'
    (AgentKit passes no --max-turns, so the cap it reports was never ours)."""
    backend, outcome, _work, _task_dir = _run(tmp_path, mode="maxturns")
    assert outcome.stopped != "rounds"
    assert outcome.code != "AK-WORKER-ROUNDS"
    assert outcome.status == "failed" and outcome.code == "AK-MODEL-BAD-RESPONSE"


def test_claude_code_result_error_maps_to_failure(tmp_path):
    backend, outcome, _work, _task_dir = _run(tmp_path, mode="crash")
    assert outcome.status == "failed" and outcome.code == "AK-MODEL-BAD-RESPONSE"
    assert backend.completed is True


def test_claude_code_result_auth_error_is_not_a_capability_verdict(tmp_path):
    backend, outcome, _work, _task_dir = _run(tmp_path, mode="auth")
    assert outcome.status == "failed" and outcome.code == "AK-MODEL-AUTH"
    assert outcome.code != "AK-VERIFY-FAIL"


def test_claude_code_missing_result_event_is_failure(tmp_path):
    backend, outcome, _work, _task_dir = _run(tmp_path, mode="noresult")
    assert outcome.status == "failed" and outcome.code == "AK-MODEL-BAD-RESPONSE"
    assert backend.completed is False


def test_claude_code_nonzero_exit_is_infra_failure(tmp_path):
    backend, outcome, _work, _task_dir = _run(tmp_path, mode="exit1")
    assert outcome.status == "failed" and outcome.code == "AK-WORKER-CRASH"
    assert "the CLI failed to start" in outcome.reason


def test_worker_death_mid_stream_fails_fast(tmp_path):
    """A dead worker whose grandchild holds stdout open must fail, not hang."""
    work = tmp_path / "work"
    task_dir = tmp_path / "task"
    work.mkdir()
    task_dir.mkdir()
    (work / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    script = tmp_path / "dying_claude.py"
    script.write_text('''import json, subprocess, sys
print(json.dumps({"type": "system", "subtype": "init", "session_id": "ses_dead",
    "cwd": ".", "model": "fake-model", "permissionMode": "default",
    "tools": ["Bash"], "mcp_servers": []}))
sys.stdout.flush()
# A detached grandchild inherits stdout and keeps the pipe's write end open.
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"],
                 stdout=sys.stdout, stderr=sys.stderr, start_new_session=True)
sys.stderr.write("worker died abruptly\\n")
sys.stderr.flush()
sys.exit(1)
''', encoding="utf-8")
    cfg = {"workers": {"claude_code": {"command": [sys.executable, str(script)],
                                       "model": "fake-model", "price_in": 0, "price_out": 0,
                                       "cost_known": False, "key_env": ""}}}
    task = {"id": "t123abc", "goal": "fix add", "checks": [], "allow": [],
            "budget": {"tokens": 0, "usd": 0, "minutes": 5}, "prior": {}}
    backend = ClaudeCodeBackend(cfg, task, work, task_dir)
    started = time.monotonic()
    outcome = backend.run("memory", None)
    elapsed = time.monotonic() - started
    assert elapsed < 20
    assert outcome.status == "failed" and outcome.code == "AK-WORKER-CRASH"
    assert "died mid-stream" in outcome.reason and "worker died abruptly" in outcome.reason


def test_claude_code_stop_requested_before_start(tmp_path):
    backend, outcome, _work, _task_dir = _run(tmp_path, check_stop=lambda: "cancelled")
    assert outcome.status == "stopped" and outcome.stopped == "cancelled"
    assert outcome.code == "AK-TASK-CANCELLED"


def test_claude_code_budget_stop_midstream(tmp_path):
    backend, outcome, _work, _task_dir = _run(
        tmp_path, mode="stop", budget={"tokens": 0, "usd": 0, "minutes": 5},
        check_stop=lambda: "budget")
    assert outcome.status == "stopped" and outcome.stopped == "budget"
    assert outcome.code == "AK-BUDGET"


def test_claude_code_token_budget_reports_stopped_budget(tmp_path):
    backend, outcome, _work, _task_dir = _run(
        tmp_path, budget={"tokens": 100, "usd": 0, "minutes": 5})
    assert outcome.status == "stopped" and outcome.stopped == "budget"
    assert backend.tokens_in + backend.tokens_out >= 100


def test_claude_code_no_reported_cost_and_no_prices_is_unknown(tmp_path):
    backend, outcome, _work, _task_dir = _run(tmp_path, mode="nocost")
    assert outcome.status == "submitted"
    assert backend.cost_known is False
    assert backend.usd == 0


def test_claude_code_price_fallback_computes_usd(tmp_path):
    backend, outcome, _work, _task_dir = _run(tmp_path, mode="nocost", prices=(2, 3))
    assert outcome.status == "submitted" and backend.cost_known is True
    assert backend.usd == pytest.approx((124 * 2 + 20 * 3) / 1_000_000)


def test_claude_code_capabilities_are_truthful():
    caps = backend_capabilities("claude_code")
    assert caps["backend"] == "claude_code"
    assert caps["event_protocol"] == "jsonl"
    assert caps["headless"] is True and caps["streaming"] is True
    assert caps["session_resume"] is True and caps["cancel"] is True
    assert caps["api_key"] is True and caps["usage_reporting"] is True
    # the CLI reports usage but its cost figure is not authoritative by default
    assert caps["cost_reporting"] is False
    # image input is not verified for this adapter
    assert caps["image_input"] is False


def test_claude_code_config_prices_and_availability(tmp_path):
    assert claude_code_available({"workers": {"claude_code": {"command": [sys.executable]}}})
    assert not claude_code_available({"workers": {"claude_code": {"command": []}}})
    assert claude_code_prices({"workers": {"claude_code": {"price_in": 2, "price_out": 3}}}) == (2.0, 3.0)
    with pytest.raises(ValueError, match="non-negative"):
        claude_code_prices({"workers": {"claude_code": {"price_in": "nope"}}})
    with pytest.raises(ValueError, match="non-negative"):
        claude_code_prices({"workers": {"claude_code": {"price_out": -1}}})
    assert claude_code_config({"workers": {"claude_code": {"model": "m"}}})["model"] == "m"
    assert claude_code_config({}) == {}
    # zero prices are unknown cost; declared free is known; explicit prices are known
    assert claude_code_usd_budget_known({}) is False
    assert claude_code_usd_budget_known({"workers": {"claude_code": {"cost_known": True}}}) is True
    assert claude_code_usd_budget_known({"workers": {"claude_code": {"price_in": 1}}}) is True
    with pytest.raises(ValueError, match="cost_known must be true or false"):
        claude_code_usd_budget_known({"workers": {"claude_code": {"cost_known": "yes"}}})
