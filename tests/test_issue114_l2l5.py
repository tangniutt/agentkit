"""Issue #114 b9: L2 status garbage cleanup + L5 forged-done no-loop.

L2: atomic status writers can leave ``status.json.*.tmp`` behind, and a
directory status.json is quarantined as ``status.json.corrupt-*``.  The
status/list/supervise paths must clean stale tmp files (never a fresh tmp
belonging to a concurrent writer) and cap quarantine dirs to the newest N.

L5: a forged ``done`` status with no usable patch.diff must not make
``run result`` point ``next`` back at itself.  The terminal fact remains
authoritative; status.json alone is telemetry.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from conftest import base_env, make_repo, run_cli
from agentkit.store import RunStore

CORRUPT_KEEP = 3


def _write_run(
    runs_dir: Path,
    run_id: str,
    *,
    state: str = "failed",
    patch: str | bytes | None = None,
    repo: Path | None = None,
    terminal_fact: dict | None = None,
) -> Path:
    rd = runs_dir / run_id
    rd.mkdir(parents=True, exist_ok=True)
    (rd / ".agentkit-run").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    now = time.time()
    status = {
        "run_id": run_id,
        "state": state,
        "step": 1,
        "started_at": now - 10,
        "finished_at": now - 1,
        "elapsed_s": 9,
        "wall_limit_s": 3600,
        "reason": "crash" if state == "failed" else None,
    }
    (rd / "status.json").write_text(json.dumps(status), encoding="utf-8")
    brief = {"run_id": run_id, "task": "test", "repo": str(repo or rd)}
    (rd / "brief.json").write_text(json.dumps(brief), encoding="utf-8")
    if patch is not None:
        if isinstance(patch, bytes):
            (rd / "patch.diff").write_bytes(patch)
        else:
            (rd / "patch.diff").write_text(patch, encoding="utf-8")
    if terminal_fact is not None:
        (rd / "terminal.json").write_text(json.dumps(terminal_fact), encoding="utf-8")
    return rd


def _result_next_is_self(out: dict, run_id: str) -> bool:
    nxt = out.get("next")
    return isinstance(nxt, str) and nxt.startswith(f"agentkit run result {run_id}")


def _run_status_list_supervise_argv(which: str, run_id: str, runs_dir: Path) -> list[str]:
    if which == "status":
        return ["run", "status", run_id, "--runs-dir", str(runs_dir)]
    if which == "list":
        return ["run", "list", "--runs-dir", str(runs_dir)]
    if which == "supervise":
        return ["supervise", "--once", "--runs-dir", str(runs_dir)]
    raise AssertionError(which)


# ---------------------------------------------------------------------------
# L2: stale status.json.*.tmp cleanup on status/list/supervise
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("which", ["status", "list", "supervise"])
def test_l2_stale_status_tmp_cleaned_fresh_tmp_kept(tmp_path: Path, which: str):
    runs_dir = tmp_path / "runs"
    run_id = f"r114-l2-{which}"
    run_dir = _write_run(runs_dir, run_id, state="failed")

    old = time.time() - 7200
    stale_a = run_dir / "status.json.oldwriter.tmp"
    stale_b = run_dir / "status.json.314159.tmp"
    fresh = run_dir / "status.json.livewriter.tmp"
    for path in (stale_a, stale_b, fresh):
        path.write_text("{}", encoding="utf-8")
    os.utime(stale_a, (old, old))
    os.utime(stale_b, (old, old))

    rc, out, raw, err = run_cli(
        _run_status_list_supervise_argv(which, run_id, runs_dir),
        env=base_env(),
    )
    assert out is not None, (rc, raw, err)
    assert not stale_a.exists(), (which, raw, err)
    assert not stale_b.exists(), (which, raw, err)
    assert fresh.exists(), f"{which} deleted a fresh tmp file from a live writer"


# ---------------------------------------------------------------------------
# L2: corrupt quarantine dirs capped at N newest under repeated corruption
# ---------------------------------------------------------------------------


def test_l2_corrupt_quarantine_capped_newest_under_iterations(tmp_path: Path):
    runs_dir = tmp_path / "runs"
    run_id = "r114-l2-cap"
    run_dir = _write_run(runs_dir, run_id, state="failed")

    store = RunStore(runs_dir)
    base_ns = 1_900_000_000_000_000_000
    created: list[Path] = []
    for i in range(20):
        d = run_dir / f"status.json.corrupt-1234-{base_ns + i}"
        d.mkdir()
        os.utime(d, (i + 1, i + 1))
        created.append(d)

        # Drive the same production cleanup path used by status/list/supervise.
        store.cleanup_status_garbage(run_id)
        live = sorted(
            (p for p in run_dir.iterdir() if p.name.startswith("status.json.corrupt-")),
            key=lambda p: int(p.name.rsplit("-", 1)[-1]),
        )
        assert len(live) <= CORRUPT_KEEP, (i, [p.name for p in live])
        if i >= CORRUPT_KEEP - 1:
            expected = [p.name for p in created[-CORRUPT_KEEP:]]
            assert [p.name for p in live] == expected, (i, live, expected)

    # And the CLI list path enforces the same cap on existing garbage.
    for j in range(20, 23):
        d = run_dir / f"status.json.corrupt-1234-{base_ns + j}"
        d.mkdir()
        created.append(d)
    rc, out, raw, err = run_cli(
        ["run", "list", "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert out is not None, (rc, raw, err)
    live = sorted(
        (p for p in run_dir.iterdir() if p.name.startswith("status.json.corrupt-")),
        key=lambda p: int(p.name.rsplit("-", 1)[-1]),
    )
    assert [p.name for p in live] == [p.name for p in created[-CORRUPT_KEEP:]], live


# ---------------------------------------------------------------------------
# L5: forged done / patch variants / genuine control
# ---------------------------------------------------------------------------


def test_l5_forged_done_missing_patch_does_not_loop(tmp_path: Path):
    runs_dir = tmp_path / "runs"
    run_id = "r114-l5-missing"
    _write_run(runs_dir, run_id, state="done", patch=None)

    rc, out, raw, err = run_cli(
        ["run", "result", run_id, "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert out is not None, (rc, raw, err)
    assert not _result_next_is_self(out, run_id), (rc, out)
    assert out.get("state") != "done", (rc, out)
    assert "patch" not in out, (rc, out)
    assert out.get("next") is None or isinstance(out.get("next"), str)

    # run status must not advertise the same self-loop as the next step.
    src, sout, sraw, serr = run_cli(
        ["run", "status", run_id, "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert sout is not None, (src, sraw, serr)
    assert not _result_next_is_self(sout, run_id), (src, sout)


@pytest.mark.parametrize(
    "patch",
    [
        pytest.param("", id="empty"),
        pytest.param(b"\xff\xfe\x00not-a-diff", id="corrupt-bytes"),
    ],
)
def test_l5_done_unusable_patch_no_loop(tmp_path: Path, patch):
    runs_dir = tmp_path / "runs"
    run_id = "r114-l5-unusable"
    _write_run(runs_dir, run_id, state="done", patch=patch)

    rc, out, raw, err = run_cli(
        ["run", "result", run_id, "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert out is not None, (rc, raw, err)
    assert not _result_next_is_self(out, run_id), (rc, out)
    assert out.get("state") != "done", (rc, out)
    assert "patch" not in out, (rc, out)


def test_l5_genuine_done_with_patch_unchanged(tmp_path: Path):
    repo = make_repo(tmp_path / "repo")
    runs_dir = tmp_path / "runs"
    run_id = "r114-l5-genuine"
    good_patch = (
        "diff --git a/hello.txt b/hello.txt\n"
        "--- a/hello.txt\n"
        "+++ b/hello.txt\n"
        "@@ -1 +1 @@\n"
        "-hello\n"
        "+hello world\n"
    )
    run_dir = _write_run(runs_dir, run_id, state="done", patch=good_patch, repo=repo)

    rc, out, raw, err = run_cli(
        ["run", "result", run_id, "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert rc == 0, (rc, out, raw, err)
    assert out["state"] == "done", out
    assert out["patch"] == str((run_dir / "patch.diff").resolve()), out
    assert out["next"].startswith("git -C "), out
    assert "apply --check" in out["next"], out


def test_l5_terminal_fact_still_wins_over_forged_done_status(tmp_path: Path):
    """Guardian/terminal fact remains authoritative; forged status is telemetry."""
    runs_dir = tmp_path / "runs"
    run_id = "r114-l5-authority"
    fact = {
        "run_id": run_id,
        "kind": "terminal",
        "state": "failed",
        "reason": "crash",
        "finished_at": time.time(),
        "elapsed_s": 1,
        "step": 0,
    }
    _write_run(runs_dir, run_id, state="done", patch=None, terminal_fact=fact)

    rc, out, raw, err = run_cli(
        ["run", "result", run_id, "--runs-dir", str(runs_dir)],
        env=base_env(),
    )
    assert out is not None, (rc, raw, err)
    assert out.get("state") == "failed", (rc, out, raw, err)
    assert rc == 1, (rc, out, raw, err)
