"""Tests for notify/duty slice 4: best-of-N group winner pointer.

Contract:
  * optional ``group`` on queue/run metadata; runs launched from grouped
    queue items carry ``group`` in status.json;
  * two grouped fake done runs: the first sealed-pass becomes the immutable
    winner (groups/<group>.json + group_winner card); later grouped runs get
    group_loser (reason superseded) and never replace the winner;
  * all-fail grouped runs -> one group_failed card, no winner file;
  * re-running supervise is a no-op (no winner change, no double cards);
  * ungrouped runs behave exactly as S1-S3.
"""

import json
import sys
from pathlib import Path

from conftest import base_env, run_cli

PASS_CMD = [sys.executable, "-c", "import sys; sys.exit(0)"]
FAIL_CMD = [sys.executable, "-c", "import sys; sys.exit(3)"]


def _synthetic_grouped_run(
    runs_dir: Path,
    repo: Path,
    run_id: str,
    *,
    group: str | None,
    state: str = "done",
    reason: str | None = None,
    detail: str = "WORKER_FREE_TEXT_MUST_NOT_LEAK",
    diffstat: str = "1 file changed",
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)
    brief = {
        "run_id": run_id,
        "repo": str(repo),
        "task": "synthetic grouped task",
        "key": run_id,
        "base": "HEAD",
        "wall_minutes": 1,
    }
    status = {
        "run_id": run_id,
        "state": state,
        "reason": reason,
        "detail": detail,
        "diffstat": diffstat,
        "elapsed_s": 1,
        "wall_limit_s": 60,
    }
    if group is not None:
        brief["group"] = group
        status["group"] = group
    (run_dir / "brief.json").write_text(json.dumps(brief), encoding="utf-8")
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


def _queue_sealed(
    runs_dir: Path,
    name: str,
    *,
    run_id: str,
    group: str | None,
    cmd: list[str],
    timeout_s: int = 20,
) -> Path:
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True, exist_ok=True)
    item = {
        "run_id": run_id,
        "sealed_checks": {"cmd": cmd, "cwd": "/tmp", "timeout_s": timeout_s},
    }
    if group is not None:
        item["group"] = group
    path = qdir / name
    path.write_text(json.dumps(item), encoding="utf-8")
    return path


def _card(runs_dir: Path, run_id: str) -> dict:
    return json.loads((runs_dir / "inbox" / f"{run_id}.json").read_text())


def test_first_pass_is_winner_second_is_loser(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_grouped_run(runs_dir, repo, "r-a", group="g1")
    _synthetic_grouped_run(runs_dir, repo, "r-b", group="g1")
    _queue_sealed(runs_dir, "001.json", run_id="r-a", group="g1", cmd=PASS_CMD)
    _queue_sealed(runs_dir, "002.json", run_id="r-b", group="g1", cmd=PASS_CMD)

    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (out, raw, err)
    assert len(raw.splitlines()) == 1
    assert out["drained"] == 2

    winner_file = runs_dir / "groups" / "g1.json"
    assert winner_file.is_file()
    winner = json.loads(winner_file.read_text())
    assert set(winner) == {"group", "winner_run_id", "sealed", "ts"}
    assert winner["group"] == "g1"
    assert winner["winner_run_id"] == "r-a"
    assert winner["sealed"] == "pass"
    assert isinstance(winner["ts"], (int, float))

    card_a = _card(runs_dir, "r-a")
    assert card_a["kind"] == "group_winner"
    assert card_a["reason"] is None
    card_b = _card(runs_dir, "r-b")
    assert card_b["kind"] == "group_loser"
    assert card_b["reason"] == "superseded"
    # No free text leaks into cards.
    assert "WORKER_FREE_TEXT_MUST_NOT_LEAK" not in (runs_dir / "inbox" / "r-a.json").read_text()
    assert "WORKER_FREE_TEXT_MUST_NOT_LEAK" not in (runs_dir / "inbox" / "r-b.json").read_text()


def test_double_supervise_is_noop_and_winner_immutable(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_grouped_run(runs_dir, repo, "r-a", group="g1")
    _synthetic_grouped_run(runs_dir, repo, "r-b", group="g1")
    _queue_sealed(runs_dir, "001.json", run_id="r-a", group="g1", cmd=PASS_CMD)
    _queue_sealed(runs_dir, "002.json", run_id="r-b", group="g1", cmd=PASS_CMD)

    rc1, out1, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc1 == 0 and out1["drained"] == 2
    winner_before = (runs_dir / "groups" / "g1.json").read_text()
    cards_before = {
        p.name: p.read_text() for p in (runs_dir / "inbox").iterdir()
    }

    rc2, out2, raw2, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc2 == 0 and out2["drained"] == 0
    assert len(raw2.splitlines()) == 1
    assert (runs_dir / "groups" / "g1.json").read_text() == winner_before
    cards_after = {p.name: p.read_text() for p in (runs_dir / "inbox").iterdir()}
    assert cards_after == cards_before


def test_all_fail_group_emits_group_failed_once(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_grouped_run(runs_dir, repo, "r-a", group="gf")
    _synthetic_grouped_run(runs_dir, repo, "r-b", group="gf")
    _queue_sealed(runs_dir, "001.json", run_id="r-a", group="gf", cmd=FAIL_CMD)
    _queue_sealed(runs_dir, "002.json", run_id="r-b", group="gf", cmd=FAIL_CMD)

    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (out, raw, err)
    assert out["drained"] == 2

    assert not (runs_dir / "groups" / "gf.json").exists()
    cards = list((runs_dir / "inbox").iterdir())
    assert len(cards) == 1, [c.name for c in cards]
    card = json.loads(cards[0].read_text())
    assert card["kind"] == "group_failed"
    assert "WORKER_FREE_TEXT_MUST_NOT_LEAK" not in cards[0].read_text()

    # A second pass must not add another card.
    rc2, out2, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc2 == 0 and out2["drained"] == 0
    assert len(list((runs_dir / "inbox").iterdir())) == 1


def test_later_pass_never_replaces_winner(tmp_path, repo):
    """A peer that becomes terminal later cannot overwrite an existing winner."""
    runs_dir = tmp_path / "runs"
    _synthetic_grouped_run(runs_dir, repo, "r-a", group="g2")
    _synthetic_grouped_run(runs_dir, repo, "r-b", group="g2")
    _queue_sealed(runs_dir, "001.json", run_id="r-a", group="g2", cmd=PASS_CMD)
    _queue_sealed(runs_dir, "002.json", run_id="r-b", group="g2", cmd=PASS_CMD)

    # Hold r-b running so only r-a is settled first.
    b_dir = runs_dir / "r-b"
    status_b = json.loads((b_dir / "status.json").read_text())
    status_b["state"] = "running"
    (b_dir / "status.json").write_text(json.dumps(status_b), encoding="utf-8")
    (b_dir / "events.jsonl").write_text("", encoding="utf-8")

    rc, out, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0 and out["drained"] == 1
    winner = json.loads((runs_dir / "groups" / "g2.json").read_text())
    assert winner["winner_run_id"] == "r-a"

    # Now let r-b finish: it must lose and never replace r-a.
    status_b["state"] = "done"
    status_b["reason"] = None
    (b_dir / "status.json").write_text(json.dumps(status_b), encoding="utf-8")
    ev = {
        "v": 1, "id": "r-b:1", "seq": 1, "ts": 2.0, "run_id": "r-b",
        "kind": "terminal", "state": "done", "reason": None, "next": "x",
        "paths": {"status": str((b_dir / "status.json").resolve()), "patch": str((b_dir / "patch.diff").resolve())},
        "diffstat": "1 file changed",
    }
    (b_dir / "events.jsonl").write_text(json.dumps(ev) + "\n", encoding="utf-8")
    rc2, out2, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc2 == 0
    assert json.loads((runs_dir / "groups" / "g2.json").read_text())["winner_run_id"] == "r-a"
    card_b = _card(runs_dir, "r-b")
    assert card_b["kind"] == "group_loser" and card_b["reason"] == "superseded"


def test_losers_do_not_chain_next_queue_brief(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_grouped_run(runs_dir, repo, "r-a", group="g3")
    _synthetic_grouped_run(runs_dir, repo, "r-b", group="g3")
    _queue_sealed(runs_dir, "001.json", run_id="r-a", group="g3", cmd=PASS_CMD)
    _queue_sealed(runs_dir, "002.json", run_id="r-b", group="g3", cmd=PASS_CMD)
    # A plain next brief sits at the head; no chain-next may launch it.
    q_next = runs_dir / "queue" / "003.json"
    q_next.write_text(
        json.dumps({"key": "next-brief", "repo": str(repo), "task": "next", "wall_minutes": 1}),
        encoding="utf-8",
    )
    rc, out, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0
    assert not out["launches"], out
    assert q_next.exists()


def test_ungrouped_runs_unchanged_sealed_pass_and_fail(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_grouped_run(runs_dir, repo, "u-pass", group=None)
    _synthetic_grouped_run(runs_dir, repo, "u-fail", group=None)
    _queue_sealed(runs_dir, "001.json", run_id="u-pass", group=None, cmd=PASS_CMD)
    _queue_sealed(runs_dir, "002.json", run_id="u-fail", group=None, cmd=FAIL_CMD)
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (out, raw, err)
    assert out["drained"] == 2
    card_pass = _card(runs_dir, "u-pass")
    assert card_pass["kind"] == "sealed_pass"
    card_fail = _card(runs_dir, "u-fail")
    assert card_fail["kind"] == "sealed_fail"
    assert not (runs_dir / "groups").exists()


def test_group_field_carried_to_run_status(tmp_path, repo):
    """run start --group carries group into brief.json and status.json."""
    from conftest import write_stub

    runs_dir = tmp_path / "runs"
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        ["run", "start", "--repo", str(repo), "--task", "t", "--key", "gk",
         "--group", "grp1", "--runs-dir", str(runs_dir)],
        env=env,
    )
    assert rc == 0, (out, raw, err)
    run_id = out["run_id"]
    status = json.loads((runs_dir / run_id / "status.json").read_text())
    brief = json.loads((runs_dir / run_id / "brief.json").read_text())
    assert status["group"] == "grp1"
    assert brief["group"] == "grp1"


def test_queue_group_launches_run_with_group(tmp_path, repo):
    """A grouped queue item launched by S1 chaining carries group into the run."""
    from conftest import write_stub

    runs_dir = tmp_path / "runs"
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True)
    (qdir / "001.json").write_text(
        json.dumps(
            {"key": "grp-queued", "repo": str(repo), "task": "t",
             "wall_minutes": 1, "group": "grp-queued-group"}
        ),
        encoding="utf-8",
    )
    _synthetic_grouped_run(runs_dir, repo, "r-done", group=None, state="done")
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, raw, err)
    launched = out["launches"]
    assert launched, out
    new_id = launched[0]
    status = json.loads((runs_dir / new_id / "status.json").read_text())
    assert status["group"] == "grp-queued-group"
