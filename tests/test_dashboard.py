"""Dashboard: one read-only state collector for static HTML and live server."""

import json
import subprocess
import sys
import urllib.request
from pathlib import Path

from conftest import base_env, run_cli

from agentkit.dashboard import collect_state


def _write_run(runs_dir: Path, run_id: str, status: dict, *, brief: dict | None = None) -> None:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    payload = {"run_id": run_id, **status}
    (run_dir / "status.json").write_text(json.dumps(payload), encoding="utf-8")
    if brief is not None:
        (run_dir / "brief.json").write_text(json.dumps(brief), encoding="utf-8")


def _fake_runs_dir(tmp_path: Path) -> Path:
    runs_dir = tmp_path / "runs"
    _write_run(
        runs_dir,
        "r-done",
        {
            "state": "done",
            "reason": None,
            "step": 4,
            "elapsed_s": 12,
            "group": "grp",
        },
    )
    _write_run(
        runs_dir,
        "r-running",
        {"state": "running", "reason": None, "step": 2, "elapsed_s": 3},
    )
    inbox = runs_dir / "inbox"
    inbox.mkdir()
    (inbox / "r-done.json").write_text(
        json.dumps(
            {
                "run_id": "r-done",
                "kind": "group_winner",
                "reason": None,
                "paths": {},
                "recommended_next": "agentkit run result r-done",
            }
        ),
        encoding="utf-8",
    )
    groups = runs_dir / "groups"
    groups.mkdir()
    (groups / "grp.json").write_text(
        json.dumps({"group": "grp", "winner_run_id": "r-done"}),
        encoding="utf-8",
    )
    queue = runs_dir / "queue"
    queue.mkdir()
    (queue / "001.json").write_text("{}", encoding="utf-8")
    (queue / "002.json").write_text("{}", encoding="utf-8")
    return runs_dir


def test_collect_state_shape_and_read_only(tmp_path):
    runs_dir = _fake_runs_dir(tmp_path)
    before = sorted(
        (str(p.relative_to(runs_dir)), p.read_bytes())
        for p in runs_dir.rglob("*")
        if p.is_file()
    )

    state = collect_state(runs_dir)

    after = sorted(
        (str(p.relative_to(runs_dir)), p.read_bytes())
        for p in runs_dir.rglob("*")
        if p.is_file()
    )
    assert before == after
    by_id = {run["run_id"]: run for run in state["runs"]}
    assert set(by_id) == {"r-done", "r-running"}
    assert by_id["r-done"]["state"] == "done"
    assert by_id["r-done"]["group"] == "grp"
    assert by_id["r-done"]["winner"] == "r-done"
    assert by_id["r-running"]["state"] == "running"
    assert state["cards"][0]["kind"] == "group_winner"
    assert state["cards"][0]["run_id"] == "r-done"
    assert state["queue_length"] == 2


def test_static_dashboard_embeds_state_and_prints_summary(tmp_path):
    runs_dir = _fake_runs_dir(tmp_path)
    out = tmp_path / "snapshot.html"

    rc, summary, raw, err = run_cli(
        ["dashboard", "--runs-dir", str(runs_dir), "--out", str(out)],
        env=base_env(),
    )

    assert rc == 0, (summary, raw, err)
    assert set(summary) == {"out", "runs", "cards"}
    assert summary["runs"] == 2 and summary["cards"] == 1
    assert Path(summary["out"]) == out
    html = out.read_text(encoding="utf-8")
    for expected in ("r-done", "r-running", "done", "running", "group_winner"):
        assert expected in html
    assert "<link" not in html and "src=\"http" not in html
    assert collect_state(runs_dir)["cards"][0]["kind"] == "group_winner"


def test_empty_or_missing_runs_dir_is_valid(tmp_path):
    out = tmp_path / "empty.html"
    missing = tmp_path / "does-not-exist"
    rc, summary, raw, err = run_cli(
        ["dashboard", "--runs-dir", str(missing), "--out", str(out)],
        env=base_env(),
    )
    assert rc == 0, (summary, raw, err)
    assert summary["runs"] == 0 and summary["cards"] == 0
    assert out.is_file()
    assert not missing.exists()
    assert collect_state(missing) == {"runs": [], "cards": [], "queue_length": 0}


def test_serve_api_state_matches_collect_state(tmp_path):
    runs_dir = _fake_runs_dir(tmp_path)
    expected = collect_state(runs_dir)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agentkit",
            "dashboard",
            "--runs-dir",
            str(runs_dir),
            "--serve",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=base_env(),
    )
    try:
        line = proc.stderr.readline().strip()
        info = json.loads(line)
        port = int(info["port"])
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/state", timeout=5
        ) as response:
            api_state = json.loads(response.read().decode("utf-8"))
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
            page = response.read().decode("utf-8")
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    assert api_state == expected
    assert "r-done" in page and "r-running" in page
    assert "group_winner" in page
    assert "setInterval(poll, 2000)" in page
