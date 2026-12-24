"""Acceptance 1: golden replay against bare vendored mini DefaultAgent."""

import json
import os
import subprocess
import sys
from pathlib import Path

from conftest import NEXT, VENDOR, base_env, run_cli, start_with_stub, wait_terminal, write_stub

COMMANDS = [
    "printf 'def add(a, b):\\n    return a + b + 0\\n' > app.py",
    "echo note > notes.txt",
    "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
]


def _commands_from_trajectory(traj: dict) -> list[str]:
    cmds = []
    for msg in traj.get("messages", []):
        if msg.get("role") == "assistant":
            for action in msg.get("extra", {}).get("actions", []):
                if "command" in action:
                    cmds.append(action["command"])
    return cmds


def _run_bare_mini(repo: Path, tmp_path: Path, stub: Path) -> tuple[dict, str]:
    """Run bare vendored DefaultAgent with DeterministicModel in a fresh worktree."""
    import shutil

    base = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    wt = tmp_path / "bare-wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(wt), base], check=True,
                   capture_output=True)
    traj_path = tmp_path / "bare_traj.json"
    script = r"""
import json, sys, yaml
from pathlib import Path
from minisweagent.agents.default import DefaultAgent
from minisweagent.environments.local import LocalEnvironment
from minisweagent.models.test_models import DeterministicModel

wt, stub, traj_path, task = sys.argv[1:5]
config_dir = Path(__import__("minisweagent").__file__).resolve().parent / "config"
cfg = yaml.safe_load((config_dir / "mini.yaml").read_text())
outputs = json.loads(Path(stub).read_text())
model = DeterministicModel(outputs=outputs)
env = LocalEnvironment(cwd=wt, env=dict(cfg.get("environment", {}).get("env", {})),
                       timeout=int(cfg.get("environment", {}).get("timeout", 30)))
a = cfg.get("agent", {})
agent = DefaultAgent(
    model, env,
    system_template=a["system_template"],
    instance_template=a["instance_template"],
    step_limit=250,
    cost_limit=0.0,
    wall_time_limit_seconds=0,
    max_consecutive_format_errors=int(a.get("max_consecutive_format_errors", 3)),
    output_path=Path(traj_path),
    context=dict(a.get("context") or {}),
)
info = agent.run(task)
print(json.dumps({"exit_status": info.get("exit_status"), "submission": info.get("submission")}))
"""
    env = base_env()
    proc = subprocess.run(
        [sys.executable, "-c", script, str(wt), str(stub), str(traj_path), "make the change"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    traj = json.loads(traj_path.read_text())
    # Extract bare diff the same way the wrapper does (marker excluded; bare has none)
    subprocess.run(["git", "-C", str(wt), "add", "-A", "--", ".", ":(exclude).agentkit-run"], check=True,
                   capture_output=True)
    diff = subprocess.run(
        ["git", "-C", str(wt), "diff", "--cached", "--binary", base, "--", ".", ":(exclude).agentkit-run"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    shutil.rmtree(wt, ignore_errors=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "prune"], capture_output=True)
    return traj, diff


def test_golden_replay_matches_bare_mini(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(tmp_path, repo, COMMANDS)
    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "done", final
    rc, res, _, _ = run_cli(["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env)
    assert rc == 0
    patch_path = Path(res["patch"])
    wrapper_patch = patch_path.read_text()

    stub = tmp_path / "stub.json"
    assert stub.is_file()
    bare_traj, bare_patch = _run_bare_mini(repo, tmp_path, stub)

    wrapper_traj = json.loads((runs_dir / run_id / "trajectory.json").read_text())
    assert _commands_from_trajectory(wrapper_traj) == COMMANDS
    assert _commands_from_trajectory(wrapper_traj) == _commands_from_trajectory(bare_traj)
    assert wrapper_traj["info"]["exit_status"] == bare_traj["info"]["exit_status"] == "Submitted"
    assert wrapper_patch == bare_patch
    assert res["files"] == ["app.py", "notes.txt"]
    assert "app.py" in res["diffstat"]


def test_golden_replay_repeatable(tmp_path, repo):
    """Same transcript twice gives identical patch (deterministic, no network)."""
    patches = []
    for i in range(2):
        sub = tmp_path / f"run{i}"
        sub.mkdir()
        run_id, runs_dir, env = start_with_stub(sub, repo, COMMANDS)
        final = wait_terminal(runs_dir, run_id, env)
        assert final["state"] == "done"
        patches.append((runs_dir / run_id / "patch.diff").read_text())
    assert patches[0] == patches[1]
