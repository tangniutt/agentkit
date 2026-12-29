"""Issue #85: keyless queue resubmission and refused key-handoff continuations.

Tests are written red-on-baseline for the audit findings and include explicit
honest controls that must stay green (opt-in continuation, sealed checks, and
crash-retry idempotency).  Default-config tests remove the conftest test-only
``AGENTKIT_ALLOW_UNISOLATED_KEY`` override and exercise the shipped refusal.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import base_env, run_cli, write_stub

from agentkit import runner, supervisor
from agentkit import store as st
from agentkit.store import RunStore

FAKE_KEY = "fake-issue85-credential-not-real"
UNISOLATED_ENV = "AGENTKIT_ALLOW_UNISOLATED_KEY"


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")


def _terminal_event(run_id: str, state: str, reason: str | None, seq: int = 1) -> dict:
    return {
        "v": 1,
        "id": f"{run_id}:{seq}",
        "seq": seq,
        "ts": 1.0,
        "run_id": run_id,
        "kind": "terminal",
        "state": state,
        "reason": reason,
        "next": f"agentkit run result {run_id}",
        "paths": {"status": "", "patch": ""},
        "diffstat": "",
    }


def _make_terminal_run(
    runs_dir: Path,
    repo: Path,
    run_id: str,
    *,
    state: str = "failed",
    reason: str | None = "env_error",
    key: str | None = "run-key",
    brief_extra: dict | None = None,
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    brief = {
        "run_id": run_id,
        "repo": str(repo),
        "task": f"task-{run_id}",
        "key": key,
        "base": "HEAD",
        "wall_minutes": 1,
    }
    if brief_extra:
        brief.update(brief_extra)
    _write_json(run_dir / "brief.json", brief)
    _write_json(
        run_dir / "status.json",
        {
            "run_id": run_id,
            "state": state,
            "reason": reason,
            "detail": "",
            "diffstat": "",
            "elapsed_s": 1,
            "wall_limit_s": 60,
        },
    )
    event = _terminal_event(run_id, state, reason)
    (run_dir / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    return run_dir


def _finish_fake_run(store: RunStore, run_id: str, state: str) -> None:
    run_dir = store.run_dir(run_id)
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    status["state"] = state
    status["reason"] = "model_error" if state == "failed" else None
    _write_json(run_dir / "status.json", status)
    events_path = run_dir / "events.jsonl"
    seq = 1 + len([ln for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()])
    event = _terminal_event(run_id, state, status["reason"], seq=seq)
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event) + "\n")


class _FakeLauncher:
    """In-process stand-in for runner.start_run with real key idempotency."""

    def __init__(self, store: RunStore) -> None:
        self.store = store
        self.launches: list[str] = []
        self.keys: list[str | None] = []
        self._seq = 0

    def __call__(self, store: RunStore, *, repo: str, task: str, key=None, **kw):
        if isinstance(key, str) and key:
            existing = store.get_key(key)
            if existing:
                return {"run_id": existing, "state": "running", "next": ""}, 0
        self._seq += 1
        run_id = f"fake{self._seq:03d}"
        run_dir = store.run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=False)
        brief = {
            "run_id": run_id,
            "repo": repo,
            "task": task,
            "key": key,
            "base": kw.get("base") or "HEAD",
            "wall_minutes": kw.get("wall_minutes") or 1,
            "queue_claim": kw.get("queue_claim"),
            "sealed_checks": kw.get("sealed_checks"),
        }
        _write_json(run_dir / "brief.json", brief)
        _write_json(
            run_dir / "status.json",
            {
                "run_id": run_id,
                "state": "running",
                "reason": None,
                "step": 0,
                "elapsed_s": 0,
                "wall_limit_s": 60,
                "launch_state": "started",
                "worker_started": True,
            },
        )
        (run_dir / "events.jsonl").write_text(
            json.dumps({"seq": 1, "ts": 1.0, "kind": "started", "reason": None}) + "\n",
            encoding="utf-8",
        )
        if isinstance(key, str) and key:
            store.set_key(key, run_id)
        self.launches.append(run_id)
        self.keys.append(key)
        return {"run_id": run_id, "state": "running", "next": ""}, 0


def _run_dirs(runs_dir: Path) -> list[Path]:
    if not runs_dir.is_dir():
        return []
    return sorted(
        p
        for p in runs_dir.iterdir()
        if p.is_dir()
        and not p.name.startswith(".")
        and p.name not in ("queue", "inbox", "worktrees", "groups")
        and (p / "status.json").is_file()
    )


def _queue_bytes(repo: Path, task: str = "identical keyless task") -> bytes:
    return json.dumps(
        {"repo": str(repo), "task": task, "wall_minutes": 2}, sort_keys=True
    ).encode("utf-8")


class _Crash(BaseException):
    """Abandon a supervisor pass at a chosen durable write point."""


# ---------------------------------------------------------------------------
# 1. Identical keyless queue resubmission must not be silently swallowed
# ---------------------------------------------------------------------------


def test_keyless_queue_identical_resubmission_launches_second_run(
    tmp_path, repo, monkeypatch
):
    """After the first keyless queue item was launched and consumed, submitting
    the exact same filename+bytes again is a NEW submission and must launch."""

    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True, exist_ok=True)
    qfile = qdir / "001.json"
    original = _queue_bytes(repo)
    qfile.write_bytes(original)
    _make_terminal_run(runs_dir, repo, "parent0", state="done", reason=None, key="parent-key")

    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    monkeypatch.setattr(runner, "_ensure_worker_started", lambda *a, **k: None)

    summary1, rc1 = supervisor.supervise_once(store)
    assert rc1 == 0 and summary1["ok"], summary1
    assert len(fake.launches) == 1, summary1
    first_launch = fake.launches[0]
    assert not qfile.exists(), "first queue item should have been consumed"

    # Finish the launched run so it drains and can chain the next item.
    _finish_fake_run(store, first_launch, "done")

    # Exact same filename and exact same bytes: genuinely new submission.
    qfile.write_bytes(original)
    summary2, rc2 = supervisor.supervise_once(store)
    assert rc2 == 0 and summary2["ok"], summary2
    assert len(fake.launches) == 2, (
        "identical keyless resubmission was silently deduped; "
        f"launches={fake.launches} summary={summary2}"
    )
    assert fake.launches[1] != first_launch
    assert len(fake.keys) == 2 and fake.keys[0] != fake.keys[1], fake.keys
    assert not qfile.exists(), "new submission should be consumed once launched"


def test_keyless_queue_crash_before_consume_reinvoke_launches_once(
    tmp_path, repo, monkeypatch
):
    """Honest control: crash after launch but before consumption and intent
    write must resume the SAME run, never launch a duplicate."""
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True, exist_ok=True)
    qfile = qdir / "001.json"
    qfile.write_bytes(_queue_bytes(repo))
    _make_terminal_run(runs_dir, repo, "parent0", state="done", reason=None, key="parent-key")

    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    monkeypatch.setattr(runner, "_ensure_worker_started", lambda *a, **k: None)

    real_write_state = supervisor.write_state
    crashed = {"done": False}

    def crash_before_intent(run_dir, state):
        intent = state.get("next_intent")
        if (
            not crashed["done"]
            and isinstance(intent, dict)
            and intent.get("next_run_id")
        ):
            crashed["done"] = True
            raise _Crash()
        return real_write_state(run_dir, state)

    monkeypatch.setattr(supervisor, "write_state", crash_before_intent)
    with pytest.raises(_Crash):
        supervisor.supervise_once(store)
    assert fake.launches, "first pass should have launched before crashing"
    assert qfile.exists(), "queue item must still be present after the crash"

    monkeypatch.setattr(supervisor, "write_state", real_write_state)
    summary, rc = supervisor.supervise_once(store)
    assert rc == 0 and summary["ok"], summary
    assert len(fake.launches) == 1, f"duplicate launch after crash: {fake.launches}"
    assert not qfile.exists(), "recovered pass should consume the one item"


# ---------------------------------------------------------------------------
# 2/3. True default config: refused handoff blocks doomed retries, names flag
# ---------------------------------------------------------------------------


def _default_env(extra: dict | None = None) -> dict:
    env = base_env(extra)
    env.pop(UNISOLATED_ENV, None)
    return env


def test_default_config_refused_handoff_card_and_summary_reason(tmp_path, repo):
    """DEFAULT-CONFIG test: with the opt-in removed, a failed run must not be
    restarted keyless.  The card and summary must name refused handoff and the
    opt-in flag, and the retry budget must stay untouched."""
    runs_dir = tmp_path / "runs"
    run_dir = _make_terminal_run(
        runs_dir, repo, "failed-default", state="failed", reason="env_error", key="failed-key"
    )
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = _default_env(
        {"AGENTKIT_API_KEY": FAKE_KEY, "AGENTKIT_STUB_TRANSCRIPT": str(stub)}
    )
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, raw, err)
    assert out["key_handoff"] == "refused_no_isolation", out
    assert out["restarts"] == [], out
    assert len(_run_dirs(runs_dir)) == 1, _run_dirs(runs_dir)
    assert out["cards"], out
    card = json.loads(Path(out["cards"][0]).read_text(encoding="utf-8"))
    reason = str(card.get("reason") or "")
    assert "refused" in reason.lower() and UNISOLATED_ENV in reason, card
    summary_reason = str(
        out.get("key_handoff_reason") or out.get("reason") or ""
    )
    assert "refused" in summary_reason.lower() and UNISOLATED_ENV in summary_reason, out
    state = json.loads((run_dir / "supervisor-state.json").read_text(encoding="utf-8"))
    assert state.get("retry_count") == 0, state
    assert state.get("restart_used") is False, state


def test_default_config_refusal_summary_names_flag_without_activity(tmp_path):
    """DEFAULT-CONFIG test: even an idle supervise call reports why the
    credential was refused and which explicit opt-in is required."""
    runs_dir = tmp_path / "runs"
    env = _default_env({"AGENTKIT_API_KEY": FAKE_KEY})
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, raw, err)
    assert out["key_handoff"] == "refused_no_isolation", out
    reason = str(out.get("key_handoff_reason") or out.get("reason") or "")
    assert "refused" in reason.lower() and UNISOLATED_ENV in reason, out


def test_opt_in_control_continuation_still_launches(tmp_path, repo):
    """HONEST CONTROL: with AGENTKIT_ALLOW_UNISOLATED_KEY=1 the same failed
    run still gets its one retry."""
    runs_dir = tmp_path / "runs"
    _make_terminal_run(
        runs_dir, repo, "failed-optin", state="failed", reason="env_error", key="optin-key"
    )
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    env = base_env(
        {
            "AGENTKIT_API_KEY": FAKE_KEY,
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            UNISOLATED_ENV: "1",
        }
    )
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=env
    )
    assert rc == 0, (out, raw, err)
    assert len(out["restarts"]) == 1, out
    retry_id = out["restarts"][0]
    retry_brief = json.loads(
        (runs_dir / retry_id / "brief.json").read_text(encoding="utf-8")
    )
    assert retry_brief.get("key") == "optin-key-retry1", retry_brief


def test_refused_handoff_still_runs_keyless_sealed_check(tmp_path, repo, monkeypatch):
    """HONEST CONTROL: sealed checks need no credential; refusal must not block
    them, and the sealed verdict card must still be written."""
    monkeypatch.setattr(st, "key_handoff_isolation_available", lambda: False)
    monkeypatch.setenv("AGENTKIT_API_KEY", FAKE_KEY)
    monkeypatch.delenv(UNISOLATED_ENV, raising=False)
    st.clear_process_api_key()

    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    _make_terminal_run(
        runs_dir,
        repo,
        "sealed-default",
        state="done",
        reason=None,
        key="sealed-key",
        brief_extra={
            "sealed_checks": {
                "cmd": ["/bin/sh", "-c", "exit 0"],
                "cwd": "/tmp",
                "timeout_s": 5,
            }
        },
    )
    out, rc = supervisor.supervise_once(store)
    assert rc == 0 and out["ok"], out
    assert out.get("key_handoff") == "refused_no_isolation", out
    assert not out.get("launches"), out
    assert out.get("cards"), out
    card = json.loads(Path(out["cards"][0]).read_text(encoding="utf-8"))
    assert card.get("kind") == "sealed_pass", card
    st.clear_process_api_key()


def test_default_config_refused_handoff_blocks_queue_continuation_then_opt_in_allows(
    tmp_path, repo
):
    """DEFAULT-CONFIG + honest control: a done run's queued continuation is
    blocked while the opt-in is absent (queue preserved, card names flag), and
    the same runs dir continues once the operator opts in."""
    runs_dir = tmp_path / "runs"
    _make_terminal_run(
        runs_dir, repo, "done-default", state="done", reason=None, key="done-key"
    )
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True, exist_ok=True)
    qfile = qdir / "001.json"
    qfile.write_text(
        json.dumps(
            {"repo": str(repo), "task": "queued continuation", "wall_minutes": 1},
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    stub = write_stub(tmp_path, ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"])
    default_env = _default_env(
        {"AGENTKIT_API_KEY": FAKE_KEY, "AGENTKIT_STUB_TRANSCRIPT": str(stub)}
    )
    rc, out, raw, err = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=default_env
    )
    assert rc == 0, (out, raw, err)
    assert out["key_handoff"] == "refused_no_isolation", out
    assert out["launches"] == [], out
    assert qfile.exists(), "refused continuation must leave the queue item intact"
    assert len(_run_dirs(runs_dir)) == 1, _run_dirs(runs_dir)
    assert out["cards"], out
    card = json.loads(Path(out["cards"][0]).read_text(encoding="utf-8"))
    reason = str(card.get("reason") or "")
    assert "refused" in reason.lower() and UNISOLATED_ENV in reason, card

    # Honest control: the same unacked run proceeds once opt-in is explicit.
    optin_env = base_env(
        {
            "AGENTKIT_API_KEY": FAKE_KEY,
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
            UNISOLATED_ENV: "1",
        }
    )
    rc2, out2, raw2, err2 = run_cli(
        ["supervise", "--once", "--runs-dir", str(runs_dir)], env=optin_env
    )
    assert rc2 == 0, (out2, raw2, err2)
    assert out2["key_handoff"] == "accepted", out2
    assert len(out2["launches"]) == 1, out2
    assert not qfile.exists(), "opted-in continuation should consume the queue item"


def test_worker_hook_propagates_refused_handoff_to_supervisor(tmp_path, monkeypatch):
    """A worker that held a credential must tell its detached supervisor that
    the handoff was refused, not merely hand it no key.  This is what prevents
    the real terminal-hook path from launching a doomed keyless retry."""
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    calls: list[dict] = []
    monkeypatch.setattr(
        runner.duty,
        "invoke_supervisor",
        lambda store_arg, **kwargs: calls.append(kwargs),
    )
    monkeypatch.setattr(runner.st, "key_handoff_allowed", lambda: False)
    monkeypatch.setattr(
        runner.st, "process_api_key_bytes", lambda: bytearray(b"fake-worker-key")
    )
    monkeypatch.setattr(runner.st, "clear_process_api_key", lambda: None)
    monkeypatch.setattr(runner, "_PENDING_HOOK_KEY_FD", None)
    monkeypatch.setattr(runner, "_PENDING_HOOK_KEY_REFUSED", False, raising=False)
    monkeypatch.setattr(runner, "_WORKER_KEY_STATE", None, raising=False)

    runner._release_worker_key_for_terminal()
    runner._invoke_supervisor(store)

    assert calls, "worker hook did not invoke the supervisor"
    assert calls[0].get("key_handoff_refused") is True, calls
