"""Acceptance 7: janitor never deletes anything outside runs dir / without marker."""

import json
import shutil
from pathlib import Path

from conftest import base_env, run_cli, start_with_stub, wait_terminal


def test_janitor_removes_only_orphaned_marked_worktrees(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    # decoy outside runs dir with the marker: must survive
    decoy_out = tmp_path / "decoy-outside"
    decoy_out.mkdir()
    (decoy_out / ".agentkit-run").write_text(json.dumps({"kind": "worktree", "run_id": "x"}))
    (decoy_out / "keep.txt").write_text("precious")

    store = __import__("agentkit.store", fromlist=["RunStore"]).RunStore(runs_dir)
    store.ensure()
    # decoy inside runs_dir without marker: must survive
    decoy_in = runs_dir / "not-ours"
    decoy_in.mkdir()
    (decoy_in / "keep.txt").write_text("precious")
    # orphan marked worktree (run dir gone, state not running) -> removed
    orphan_wt = runs_dir / "worktrees" / "orphan1"
    orphan_wt.mkdir(parents=True)
    (orphan_wt / ".agentkit-run").write_text(json.dumps({"kind": "worktree", "run_id": "orphan1"}))
    (orphan_wt / "junk.txt").write_text("junk")
    # symlink escape with marker -> refused (target survives)
    escape_target = tmp_path / "escape-target"
    escape_target.mkdir()
    (escape_target / ".agentkit-run").write_text("{}")
    (escape_target / "keep.txt").write_text("precious")
    symlink_wt = runs_dir / "worktrees" / "evil"
    symlink_wt.symlink_to(escape_target)

    removed = store.janitor()
    assert str(orphan_wt) in removed
    assert not orphan_wt.exists()
    assert decoy_out.is_dir() and (decoy_out / "keep.txt").exists()
    assert decoy_in.is_dir() and (decoy_in / "keep.txt").exists()
    assert escape_target.is_dir() and (escape_target / "keep.txt").exists()
    assert symlink_wt.is_symlink()


def test_janitor_runs_before_start_and_keeps_active(tmp_path, repo):
    run_id, runs_dir, env = start_with_stub(
        tmp_path, repo, ["sleep 3", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
    )
    # decoy next to runs dir; a second start triggers janitor
    decoy = tmp_path / "outside"
    decoy.mkdir()
    (decoy / ".agentkit-run").write_text("{}")
    (decoy / "keep").write_text("x")
    rc, out, _, _ = run_cli(
        [
            "run",
            "start",
            "--repo",
            str(repo),
            "--task",
            "second",
            "--runs-dir",
            str(runs_dir),
        ],
        env=env,
    )
    assert rc == 0
    # active run's worktree and dir survive
    assert (runs_dir / "worktrees" / run_id).is_dir()
    assert (runs_dir / run_id / "status.json").is_file()
    assert decoy.is_dir() and (decoy / "keep").exists()
    wait_terminal(runs_dir, run_id, env, timeout=20)


def test_janitor_refuses_symlinked_run_dir(tmp_path):
    store = __import__("agentkit.store", fromlist=["RunStore"]).RunStore(tmp_path / "runs")
    store.ensure()
    target = tmp_path / "target"
    target.mkdir()
    (target / ".agentkit-run").write_text("{}")
    (target / "keep").write_text("x")
    link = store.runs_dir / "linkrun"
    link.symlink_to(target)
    store.janitor()
    assert target.is_dir() and (target / "keep").exists()
