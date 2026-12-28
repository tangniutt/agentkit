import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

NEXT = Path(__file__).resolve().parent.parent
VENDOR = NEXT / "vendor"

# Make the in-process tests import this slice's `agentkit` + vendored mini even
# when pytest is invoked from the repo root (where an older `agentkit` exists).
for _p in (str(NEXT), str(VENDOR)):
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)


def base_env(extra: dict | None = None) -> dict:
    env = dict(os.environ)
    parts = [str(NEXT), str(VENDOR)]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["MSWEA_SILENT_STARTUP"] = "1"
    env["MSWEA_COST_TRACKING"] = "ignore_errors"
    env.pop("AGENTKIT_RUNS_DIR", None)
    env.pop("AGENTKIT_STUB_TRANSCRIPT", None)
    # Issue #73: existing tests carry fake API keys and expect credentialed
    # supervisor follow-ups.  Explicitly opt in here (test helper only); the
    # production default remains refuse-unisolated-key-handoff.  Tests that
    # exercise the default pop this variable.
    env.setdefault("AGENTKIT_ALLOW_UNISOLATED_KEY", "1")
    if extra:
        env.update(extra)
    return env


def run_cli(args: list[str], env: dict | None = None, cwd: str | Path | None = None, timeout: float = 30):
    """Run `python -m agentkit ...`; returns (rc, parsed_json_or_None, raw_stdout, stderr)."""
    proc = subprocess.run(
        [sys.executable, "-m", "agentkit", *args],
        capture_output=True,
        text=True,
        env=env or base_env(),
        cwd=str(cwd) if cwd else str(NEXT),
        timeout=timeout,
    )
    out = proc.stdout.strip()
    parsed = None
    if out:
        # contract: single-line JSON on stdout
        assert len(out.splitlines()) == 1, f"expected single-line JSON, got: {out!r}"
        parsed = json.loads(out)
    return proc.returncode, parsed, proc.stdout, proc.stderr


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True, env=env)
    (path / "hello.txt").write_text("hello\n", encoding="utf-8")
    (path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True, env=env)
    return path


def stub_outputs(commands: list[str]) -> list[dict]:
    """DeterministicModel output messages: one canned bash command each."""
    return [
        {"role": "assistant", "content": "", "extra": {"actions": [{"command": c}], "cost": 0.0}}
        for c in commands
    ]


def write_stub(tmp_path: Path, commands: list[str], name: str = "stub.json") -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(stub_outputs(commands)), encoding="utf-8")
    return p


def start_with_stub(tmp_path: Path, repo: Path, commands: list[str], extra_args: list[str] | None = None):
    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, commands)
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    args = [
        "run",
        "start",
        "--repo",
        str(repo),
        "--task",
        "make the change",
        "--runs-dir",
        str(runs_dir),
        *(extra_args or []),
    ]
    rc, out, _, err = run_cli(args, env=env)
    assert rc == 0, (out, err)
    return out["run_id"], runs_dir, env


def wait_terminal(runs_dir: Path, run_id: str, env: dict, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        rc, out, _, _ = run_cli(
            ["run", "status", run_id, "--runs-dir", str(runs_dir)], env=env, timeout=15
        )
        last = out
        if out and out.get("state") in ("done", "failed"):
            return out
        time.sleep(0.15)
    raise AssertionError(f"run {run_id} did not finish within {timeout}s; last={last}")


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo")
