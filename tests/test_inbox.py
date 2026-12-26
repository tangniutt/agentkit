"""Tests for inbox drain + reconcile (notify/duty slice 2)."""

import json
import time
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


def _synthetic_terminal_run(
    runs_dir: Path,
    repo: Path,
    run_id: str,
    *,
    state: str,
    reason: str | None,
    key: str | None,
    write_events: bool = True,
    events_text: str | None = None,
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
    if events_text is not None:
        (run_dir / "events.jsonl").write_text(events_text, encoding="utf-8")
    elif write_events:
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


def test_reconcile_deleted_events_writes_card_and_inbox_list_shows_it(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    run_dir = _synthetic_terminal_run(
        runs_dir, repo, "r-vanish", state="failed", reason="wall_limit",
        key="k-vanish", write_events=False,
    )
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (out, raw, err)
    assert len(raw.splitlines()) == 1
    assert out["drained"] == 1
    assert "r-vanish" in out["reconciled"]

    # synthesized terminal event from status.json (status is truth)
    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    terminals = [e for e in events if e.get("kind") == "terminal"]
    assert len(terminals) == 1
    ev = terminals[0]
    assert ev["run_id"] == "r-vanish" and ev["state"] == "failed"
    assert ev["reason"] == "wall_limit"
    assert ev["id"] == f"r-vanish:{ev['seq']}" or ev["id"].startswith("r-vanish")
    assert set(ev) == {
        "v", "id", "seq", "ts", "run_id", "kind", "state", "reason", "next",
        "paths", "diffstat",
    }

    card_path = runs_dir / "inbox" / "r-vanish.json"
    assert card_path.is_file()
    assert "WORKER_FREE_TEXT_MUST_NOT_LEAK" not in card_path.read_text()

    rc, listed, raw, _ = run_cli(
        ["inbox", "list", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, raw
    assert len(raw.splitlines()) == 1
    assert listed["count"] == 1
    card = listed["cards"][0]
    assert card["run_id"] == "r-vanish"
    assert card["kind"] == "terminal"
    assert card["reason"] == "wall_limit"
    assert isinstance(card["paths"], dict)
    # Custom runs-dir must be preserved so recommended_next is executable.
    assert card["recommended_next"].startswith("agentkit run result r-vanish")
    assert f"--runs-dir {runs_dir}" in card["recommended_next"]
    assert "WORKER_FREE_TEXT_MUST_NOT_LEAK" not in raw


def test_reconcile_corrupt_and_truncated_events(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_terminal_run(
        runs_dir, repo, "r-corrupt", state="failed", reason="crash",
        key="k-corrupt", events_text="{not json\n",
    )
    _synthetic_terminal_run(
        runs_dir, repo, "r-trunc", state="failed", reason="step_limit",
        key="k-trunc", events_text='{"seq":1,"kind":"star',
    )
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0, (out, raw, err)
    assert out["drained"] == 2, out
    assert sorted(out["reconciled"]) == ["r-corrupt", "r-trunc"]
    cards = sorted(p.name for p in (runs_dir / "inbox").iterdir())
    assert cards == ["r-corrupt.json", "r-trunc.json"]


def test_reconcile_infra_restarts_once_never_double_restart(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    run_dir = _synthetic_terminal_run(
        runs_dir, repo, "r-infra", state="failed", reason="model_error",
        key="job-infra", write_events=False,
    )
    env = base_env({
        "AGENTKIT_MODEL": "", "AGENTKIT_API_BASE": "", "AGENTKIT_MODEL_CLIENT": "minimal",
    })
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, raw, err)
    assert out["drained"] == 1
    assert out["restarts"], out
    assert out["actions"] == ["restart"]
    run_dirs = _run_dirs(runs_dir)
    assert len(run_dirs) == 2, [d.name for d in run_dirs]

    # Wipe the journal again: the already-acked run must not restart or card.
    (run_dir / "events.jsonl").unlink(missing_ok=True)
    rc, out2, raw, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, out2
    assert all(r["run_id"] != "r-infra" for r in out2["results"]), out2
    assert not (runs_dir / "inbox" / "r-infra.json").exists()

    # Wait for the retry run to finish, then the retry must escalate once,
    # never launching a third run.
    retry_id = out["restarts"][0]
    deadline = time.time() + 25
    while time.time() < deadline:
        st = json.loads((runs_dir / retry_id / "status.json").read_text())
        if st.get("state") in ("done", "failed"):
            break
        time.sleep(0.1)
    deadline = time.time() + 15
    card_path = runs_dir / "inbox" / f"{retry_id}.json"
    while time.time() < deadline and not card_path.is_file():
        time.sleep(0.1)
    assert card_path.is_file()
    card = json.loads(card_path.read_text())
    assert card["reason"] == "model_error"
    assert card["retry_count"] == 1
    assert len(_run_dirs(runs_dir)) == 2


def test_reconcile_idempotent_after_drain_and_journal_wipe(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    run_dir = _synthetic_terminal_run(
        runs_dir, repo, "r-once", state="failed", reason="wall_limit", key="k-once"
    )
    rc1, out1, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc1 == 0 and out1["drained"] == 1
    card = runs_dir / "inbox" / "r-once.json"
    before = card.read_text()

    # Delete the journal after the S1 drain; a second pass must not re-card.
    (run_dir / "events.jsonl").unlink()
    rc2, out2, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc2 == 0
    assert out2["drained"] == 0, out2
    assert card.read_text() == before
    assert len(_run_dirs(runs_dir)) == 1


def test_inbox_ack_is_idempotent(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_terminal_run(
        runs_dir, repo, "r-ack", state="failed", reason="empty_submission",
        key="k-ack", write_events=False,
    )
    rc, out, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0 and out["drained"] == 1
    card_path = runs_dir / "inbox" / "r-ack.json"
    assert card_path.is_file()

    rc1, o1, raw1, _ = run_cli(
        ["inbox", "ack", "--runs-dir", str(runs_dir), "r-ack"], env=base_env()
    )
    assert rc1 == 0 and len(raw1.splitlines()) == 1
    assert o1["acked"] is True
    assert not card_path.exists()

    # second ack and ack of a never-existing card are both exit 0
    rc2, o2, _, _ = run_cli(
        ["inbox", "ack", "--runs-dir", str(runs_dir), "r-ack"], env=base_env()
    )
    rc3, o3, _, _ = run_cli(
        ["inbox", "ack", "--runs-dir", str(runs_dir), "r-never"], env=base_env()
    )
    assert rc2 == 0 and o2["acked"] is False
    assert rc3 == 0 and o3["acked"] is False

    rc, listed, _, _ = run_cli(
        ["inbox", "list", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0 and listed["count"] == 0 and listed["cards"] == []


def test_inbox_list_honors_custom_inbox_dir(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    inbox = tmp_path / "custom-inbox"
    inbox.mkdir()
    (inbox / "r-in.json").write_text(
        json.dumps(
            {
                "run_id": "r-in",
                "event_id": "r-in:1",
                "kind": "terminal",
                "reason": "wall_limit",
                "duty_actions": ["escalate"],
                "retry_count": 0,
                "diffstat": "",
                "paths": {"status": "/x/status.json", "patch": "/x/patch.diff"},
                "recommended_next": "agentkit run result r-in",
            }
        ),
        encoding="utf-8",
    )
    rc, listed, raw, _ = run_cli(
        ["inbox", "list", "--runs-dir", str(runs_dir), "--inbox", str(inbox)],
        env=base_env(),
    )
    assert rc == 0, raw
    assert listed["count"] == 1
    assert set(listed["cards"][0]) == {
        "run_id", "kind", "reason", "paths", "recommended_next",
    }
    rc, o, _, _ = run_cli(
        ["inbox", "ack", "--runs-dir", str(runs_dir), "r-in", "--inbox", str(inbox)],
        env=base_env(),
    )
    assert rc == 0 and o["acked"] is True
    assert not (inbox / "r-in.json").exists()


def test_inbox_shadow_flags_planted_missing_run(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_terminal_run(
        runs_dir, repo, "r-good", state="failed", reason="wall_limit",
        key="k-good", write_events=False,
    )
    rc, out, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0 and out["drained"] == 1

    patrol = tmp_path / "patrol.json"
    patrol.write_text(json.dumps(["r-good"]), encoding="utf-8")
    rc, o, raw, _ = run_cli(
        ["inbox", "shadow", "--runs-dir", str(runs_dir), "--patrol-file", str(patrol)],
        env=base_env(),
    )
    assert rc == 0, (o, raw)
    assert o["missing"] == []

    patrol.write_text(json.dumps(["r-good", "r-planted-extra"]), encoding="utf-8")
    rc, o, raw, _ = run_cli(
        ["inbox", "shadow", "--runs-dir", str(runs_dir), "--patrol-file", str(patrol)],
        env=base_env(),
    )
    assert rc == 1, (o, raw)
    assert o["missing"] == ["r-planted-extra"]
    assert "r-planted-extra" in raw


def test_inbox_shadow_accepts_objects_and_text_patrol_files(tmp_path, repo):
    runs_dir = tmp_path / "runs"
    _synthetic_terminal_run(
        runs_dir, repo, "r-a", state="failed", reason="crash", key="k-a",
        write_events=False,
    )
    rc, out, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=base_env()
    )
    assert rc == 0 and out["drained"] == 1

    patrol = tmp_path / "patrol.json"
    patrol.write_text(
        json.dumps({"runs": [{"run_id": "r-a"}, {"run_id": "r-ghost"}]}),
        encoding="utf-8",
    )
    rc, o, _, _ = run_cli(
        ["inbox", "shadow", "--runs-dir", str(runs_dir), "--patrol-file", str(patrol)],
        env=base_env(),
    )
    assert rc == 1 and o["missing"] == ["r-ghost"]

    patrol.write_text("r-a\nr-ghost\n", encoding="utf-8")
    rc, o, _, _ = run_cli(
        ["inbox", "shadow", "--runs-dir", str(runs_dir), "--patrol-file", str(patrol)],
        env=base_env(),
    )
    assert rc == 1 and o["missing"] == ["r-ghost"]


def test_done_run_missing_terminal_event_is_reconciled_and_launches_queue_once(
    tmp_path, repo
):
    runs_dir = tmp_path / "runs"
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True)
    (qdir / "001.json").write_text(
        json.dumps({"key": "q-head", "repo": str(repo), "task": "head", "wall_minutes": 1}),
        encoding="utf-8",
    )
    run_dir = _synthetic_terminal_run(
        runs_dir, repo, "r-done", state="done", reason=None, key="k-done",
        write_events=False, diffstat="1 file changed",
    )
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env({"AGENTKIT_STUB_TRANSCRIPT": str(stub)})
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, raw, err)
    assert out["drained"] == 1 and out["launches"], out
    assert not (qdir / "001.json").exists()
    assert not (runs_dir / "inbox" / "r-done.json").exists()

    # Re-wipe the journal: the acked run must not consume another queue item.
    (run_dir / "events.jsonl").unlink()
    rc, out2, _, _ = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0
    assert all(r["run_id"] != "r-done" for r in out2["results"]), out2
    assert not out2["launches"]
