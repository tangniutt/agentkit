# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Per-task round cap as a resumable checkpoint (pi-style maxTurns).

Runs with sandbox.mode = "policy" so tests work in containers without bwrap userns.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from conftest import git

PY = sys.executable
KEY = "fk" + "-" + "caps" + "5" * 20
CHECK = f"{PY} -m pytest -q -p no:cacheprovider tests"
POLICY = '\n[sandbox]\nmode = "policy"\n'

FIX_STEPS = [
    {"call": "read", "args": {"spec": "calc.py"}},
    {"call": "read", "args": {"spec": "tests/test_calc.py"}},
    {"call": "edit", "args": {"path": "calc.py", "old": "a - b", "new": "a + b"}},
    {"call": "run", "args": {"command": CHECK}},
    {"call": "finish", "args": {"summary": "fixed"}},
]


def _setup_repo(repo: Path, ak, fake, extra_cfg: str = ""):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\n"
        "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    ak.env["XDG_CONFIG_HOME"] = str(repo.parent / "xdg-config")
    ak.env["FAKE_KEY"] = KEY
    r = ak("model", "add", "fake", "--base-url", fake.url, "--key-env", "FAKE_KEY",
           "--price-in", "1", "--price-out", "2", "--context", "32000")
    assert r["ok"], r
    cfg_path = repo / ".agentkit" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8") + "\n[worker]\nbackoff_s = 0.05\n" + extra_cfg + "\n" + POLICY,
        encoding="utf-8",
    )


def _task_json(repo: Path, tid: str) -> dict:
    return json.loads((repo / ".agentkit" / "tasks" / tid / "task.json").read_text(encoding="utf-8"))


def _fake_claude_script(tmp_path: Path, n_turns: int) -> Path:
    """Fake claude_code stream-json CLI that emits n_turns assistant tool turns then a result."""
    script = tmp_path / "fake_claude_turns.py"
    script.write_text(f'''import json, os, sys
from pathlib import Path

wt = Path.cwd()
log = os.environ.get("AK_TURN_LOG")
def record(msg):
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(msg) + "\\n")

print(json.dumps({{"type": "system", "subtype": "init", "session_id": "ses-1", "cwd": str(wt),
                  "model": "m", "permissionMode": "default", "tools": [], "mcp_servers": []}}), flush=True)
for i in range(1, {n_turns} + 1):
    # Tool runs and writes a marker file to prove the current round's tool finishes
    (wt / f"turn_{{i}}.txt").write_text(f"ran turn {{i}}\\n", encoding="utf-8")
    record({{"turn": i}})
    print(json.dumps({{
        "type": "assistant",
        "message": {{
            "id": f"msg_{{i}}",
            "role": "assistant",
            "content": [{{"type": "tool_use", "id": f"tu_{{i}}", "name": "Read", "input": {{"file_path": "calc.py"}}}}],
            "usage": {{"input_tokens": 10, "output_tokens": 5}},
        }},
    }}), flush=True)
    print(json.dumps({{
        "type": "user",
        "message": {{
            "role": "user",
            "content": [{{"type": "tool_result", "tool_use_id": f"tu_{{i}}", "content": "ok"}}],
        }},
    }}), flush=True)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "session_id": "ses-1",
                  "result": "done", "usage": {{"input_tokens": 10, "output_tokens": 5}}}}), flush=True)
''', encoding="utf-8")
    return script


def test_max_rounds_validation(ak, repo, fake):
    _setup_repo(repo, ak, fake)
    for bad in ("0", "-1", "-5"):
        r = ak("task", "create", "bad cap", "--check", CHECK, "--max-rounds", bad)
        assert not r["ok"], r
        assert r["error"]["code"] == "AK-USAGE", r


def test_builtin_max_rounds_stops_after_round_tools_and_resumes_fresh(ak, repo, fake):
    _setup_repo(repo, ak, fake)
    # 5 steps total: 2 reads, 1 edit, 1 run, 1 finish.
    # Cap at 2 rounds -> stops after round 2 with AK-TURN-LIMIT (edit not yet done).
    # Resume with fresh budget of 2 -> runs rounds 1..2 of segment 2 (does edit + run), stops again.
    # Resume with --max-rounds 2 -> finishes in segment 3 and passes!
    fake.add("[CAP-BUILTIN]", FIX_STEPS)
    cr = ak("task", "create", "fix add [CAP-BUILTIN]", "--check", CHECK, "--max-rounds", "2")
    assert cr["ok"], cr
    tid = cr["data"]["id"]

    w1 = ak("task", "wait", tid, "--timeout", "90", "--no-report")
    assert w1["data"]["done"], w1
    t1 = w1["data"]["tasks"][0]
    assert t1["status"] == "stopped", t1
    assert t1["code"] == "AK-TURN-LIMIT", t1
    assert t1.get("max_rounds") == 2, t1
    assert t1.get("segment_rounds") == 2, t1

    rep1 = ak("task", "report", tid)
    assert rep1["ok"], rep1
    assert rep1["data"]["max_rounds"] == 2, rep1["data"]
    assert rep1["data"]["segment_rounds"] == 2, rep1["data"]
    assert rep1["data"]["error"]["code"] == "AK-TURN-LIMIT", rep1["data"]
    assert "resume" in (rep1.get("next") or ""), rep1

    tj1 = _task_json(repo, tid)
    assert tj1.get("stopped") == "turn_limit", tj1
    assert tj1["rounds"] == 2, tj1

    # Current round's tool actually ran before stopping (2 read calls recorded in round_details or transcript)
    transcript = (repo / ".agentkit" / "tasks" / tid / "transcript.jsonl").read_text(encoding="utf-8")
    tool_lines = [json.loads(line) for line in transcript.splitlines() if line.strip()]
    read_results = [l for l in tool_lines if l.get("role") == "tool"]
    assert len(read_results) == 2, read_results

    # Resume gets a fresh budget of 2 rounds (override test later; here inherit max_rounds=2)
    fake.add("[CAP-BUILTIN]", FIX_STEPS[2:])
    rs = ak("task", "resume", tid)
    assert rs["ok"], rs

    w2 = ak("task", "wait", tid, "--timeout", "90", "--no-report")
    assert w2["data"]["done"], w2
    t2 = w2["data"]["tasks"][0]
    assert t2["status"] == "stopped", t2
    assert t2["code"] == "AK-TURN-LIMIT", t2
    assert t2.get("max_rounds") == 2, t2
    assert t2.get("segment_rounds") == 2, t2
    tj2 = _task_json(repo, tid)
    assert tj2["rounds"] == 4, tj2

    # Resume with --max-rounds 3 override -> finishes cleanly
    rs2 = ak("task", "resume", tid, "--max-rounds", "3")
    assert rs2["ok"], rs2
    w3 = ak("task", "wait", tid, "--timeout", "90")
    assert w3["data"]["done"], w3
    assert w3["data"]["verdict"] == "pass", w3["data"]
    assert w3["data"]["max_rounds"] == 3, w3["data"]
    assert w3["data"]["segment_rounds"] >= 1, w3["data"]


def test_builtin_unset_max_rounds_has_no_cap(ak, repo, fake):
    _setup_repo(repo, ak, fake)
    # 5 steps, no --max-rounds -> completes without hitting any cap
    fake.add("[NOCAP]", FIX_STEPS)
    cr = ak("task", "create", "fix add [NOCAP]", "--check", CHECK)
    assert cr["ok"], cr
    tid = cr["data"]["id"]
    w = ak("task", "wait", tid, "--timeout", "90")
    assert w["data"]["done"], w
    assert w["data"]["verdict"] == "pass", w["data"]
    assert w["data"].get("max_rounds") is None, w["data"]


def test_claude_code_supervisor_enforces_max_rounds(ak, repo, fake, tmp_path):
    _setup_repo(repo, ak, fake)
    script = _fake_claude_script(tmp_path, n_turns=6)
    cfg_path = repo / ".agentkit" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + f'\n[workers.claude_code]\ncommand = [{json.dumps(PY)}, {json.dumps(str(script))}]\n',
        encoding="utf-8",
    )
    turn_log = tmp_path / "turns.jsonl"
    ak.env["AK_TURN_LOG"] = str(turn_log)

    cr = ak("task", "create", "fix via claude_code", "--check", CHECK,
            "--backend", "claude_code", "--max-rounds", "2")
    assert cr["ok"], cr
    tid = cr["data"]["id"]

    w = ak("task", "wait", tid, "--timeout", "90", "--no-report")
    assert w["data"]["done"], w
    t = w["data"]["tasks"][0]
    assert t["status"] == "stopped", t
    assert t["code"] == "AK-TURN-LIMIT", t
    assert t.get("max_rounds") == 2, t
    assert t.get("segment_rounds") == 2, t

    tj = _task_json(repo, tid)
    assert tj.get("stopped") == "turn_limit", tj

    # Round 2's tool finished before stop (turn_2.txt exists in worktree)
    wt = repo / ".agentkit" / "worktrees" / tid
    assert (wt / "turn_1.txt").exists()
    assert (wt / "turn_2.txt").exists()
