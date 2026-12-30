"""GitHub issue #98 regression tests (supervisor).

Auditor findings covered:
1. Global durable queue claims across multiple draining parents (plus keyed control).
2. Persisted refused-key-handoff state across later keyless passes, card
   idempotence, stale-card cleanup, and never-had-key control.
3. Mutation-sensitive tests for M7 (sealed-result cache), N3 (claim content
   hash), and N7 (real worker hook -> subprocess supervisor refusal).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

from conftest import base_env, run_cli

from agentkit import runner, supervisor
from agentkit import store as st
from agentkit.store import RunStore

FAKE_KEY = "fake-issue98-credential-not-real"
UNISOLATED_ENV = "AGENTKIT_ALLOW_UNISOLATED_KEY"


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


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


def _make_run(
    runs_dir: Path,
    repo: Path,
    run_id: str,
    *,
    state: str = "running",
    reason: str | None = None,
    key: str | None = None,
    task: str = "task",
    brief_extra: dict | None = None,
    acked_id: str | None = None,
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    brief = {
        "run_id": run_id,
        "repo": str(repo),
        "task": task,
        "key": key,
        "base": "HEAD",
        "wall_minutes": 1,
    }
    if brief_extra:
        brief.update(brief_extra)
    _write_json(run_dir / "brief.json", brief)
    status = {
        "run_id": run_id,
        "state": state,
        "reason": reason,
        "detail": "",
        "diffstat": "",
        "elapsed_s": 1,
        "wall_limit_s": 60,
        "launch_state": "started" if state == "running" else "done",
        "worker_started": state == "running",
    }
    _write_json(run_dir / "status.json", status)
    if state in ("done", "failed"):
        (run_dir / "events.jsonl").write_text(
            json.dumps(_terminal_event(run_id, state, reason)) + "\n",
            encoding="utf-8",
        )
    else:
        (run_dir / "events.jsonl").write_text(
            json.dumps({"seq": 1, "ts": 1.0, "kind": "started", "reason": None}) + "\n",
            encoding="utf-8",
        )
    if acked_id is not None:
        _write_json(
            run_dir / "supervisor-state.json",
            {
                "acked_id": acked_id,
                "actions": [],
                "retry_count": 0,
                "restart_used": False,
                "next_started": False,
            },
        )
    return run_dir


def _queue_bytes(repo: Path, task: str = "queued continuation") -> bytes:
    return json.dumps(
        {"repo": str(repo), "task": task, "wall_minutes": 2}, sort_keys=True
    ).encode("utf-8")


def _write_queue(runs_dir: Path, data: bytes, name: str = "001.json") -> Path:
    qdir = runs_dir / "queue"
    qdir.mkdir(parents=True, exist_ok=True)
    qfile = qdir / name
    qfile.write_bytes(data)
    return qfile


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run_dirs(runs_dir: Path) -> list[Path]:
    if not runs_dir.is_dir():
        return []
    ignored = {"queue", "inbox", "worktrees", "groups"}
    return sorted(
        p
        for p in runs_dir.iterdir()
        if p.is_dir()
        and not p.name.startswith(".")
        and p.name not in ignored
        and (p / "status.json").is_file()
    )


def _claims_for(runs_dir: Path, qname: str, digest: str) -> list[str]:
    out = []
    for d in _run_dirs(runs_dir):
        brief = _read_json(d / "brief.json")
        claim = brief.get("queue_claim")
        if (
            isinstance(claim, dict)
            and claim.get("queue_file") == qname
            and claim.get("queue_sha256") == digest
        ):
            out.append(d.name)
    return out


class _FakeLauncher:
    """In-process stand-in for runner.start_run with real key idempotency."""

    def __init__(
        self, store: RunStore, *, fail_after_commit: bool = False, fail_after_commit_rc: bool = False
    ) -> None:
        self.store = store
        self.fail_after_commit = fail_after_commit
        self.fail_after_commit_rc = fail_after_commit_rc
        self.launches: list[dict] = []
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
        claim = kw.get("queue_claim")
        brief = {
            "run_id": run_id,
            "repo": str(repo),
            "task": task,
            "key": key,
            "base": kw.get("base") or "HEAD",
            "wall_minutes": kw.get("wall_minutes") or 1,
            "queue_claim": claim,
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
        self.launches.append(
            {"run_id": run_id, "key": key, "claim": claim, "task": task}
        )
        if self.fail_after_commit:
            self.fail_after_commit = False
            raise OSError("No space left on device (simulated)")
        if self.fail_after_commit_rc:
            self.fail_after_commit_rc = False
            return {"run_id": run_id, "state": "running", "next": ""}, 1
        return {"run_id": run_id, "state": "running", "next": ""}, 0


class _Crash(BaseException):
    """Abandon the supervisor at a chosen durable write point."""


def _delete_keys(monkeypatch) -> None:
    monkeypatch.delenv("AGENTKIT_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv(UNISOLATED_ENV, raising=False)
    st.clear_process_api_key()


# ---------------------------------------------------------------------------
# 1. Global durable queue claims
# ---------------------------------------------------------------------------


def test_claim_global_blocks_earlier_parent_after_kill_window(tmp_path, repo, monkeypatch):
    """r-a claims a keyless item, supervisor dies before intent/consume, then
    earlier-sorting r-0 drains first: r-0 must see r-a's unacked claim and not
    launch akq-...-2."""
    _delete_keys(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    qbytes = _queue_bytes(repo, "kill-window item")
    qfile = _write_queue(runs_dir, qbytes)
    digest = _digest(qbytes)
    _make_run(runs_dir, repo, "r-a", state="done", reason=None, key="parent-a")

    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    monkeypatch.setattr(runner, "_ensure_worker_started", lambda *a, **k: None)

    real_write_state = supervisor.write_state

    def crash_before_intent(run_dir, state):
        intent = state.get("next_intent")
        if isinstance(intent, dict) and intent.get("next_run_id"):
            raise _Crash()
        return real_write_state(run_dir, state)

    monkeypatch.setattr(supervisor, "write_state", crash_before_intent)
    with pytest.raises(_Crash):
        supervisor.supervise_once(store)
    assert len(fake.launches) == 1, fake.launches
    assert qfile.exists(), "crash left the queue item for recovery"
    assert _claims_for(runs_dir, qfile.name, digest) == [fake.launches[0]["run_id"]]

    # A different terminal run that sorts before r-a now drains first.
    _make_run(runs_dir, repo, "r-0", state="done", reason=None, key="parent-0")
    monkeypatch.setattr(supervisor, "write_state", real_write_state)
    summary, rc = supervisor.supervise_once(store)
    assert rc == 0 and summary["ok"], summary
    assert len(fake.launches) == 1, (
        "earlier-sorting parent launched a duplicate copy: "
        f"{fake.launches} summary={summary}"
    )
    assert _claims_for(runs_dir, qfile.name, digest) == [fake.launches[0]["run_id"]]
    assert not qfile.exists(), "recovery must consume the claimed item once"


@pytest.mark.parametrize("failure_mode", ["raise", "nonzero_rc"])
def test_claim_global_blocks_earlier_parent_after_transient_start_failure(
    tmp_path, repo, monkeypatch, failure_mode
):
    """A transient ENOSPC after start_run persisted its claim must not lead a
    later different parent to launch akq-...-2 for the same item."""
    _delete_keys(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    qbytes = _queue_bytes(repo, "transient enospc item")
    qfile = _write_queue(runs_dir, qbytes)
    digest = _digest(qbytes)
    _make_run(runs_dir, repo, "r-a", state="done", reason=None, key="parent-a")

    fake = _FakeLauncher(
        store,
        fail_after_commit=(failure_mode == "raise"),
        fail_after_commit_rc=(failure_mode == "nonzero_rc"),
    )
    monkeypatch.setattr(runner, "start_run", fake)
    monkeypatch.setattr(runner, "_ensure_worker_started", lambda *a, **k: None)

    # First pass: r-a's start_run commits the claimed run and then fails.
    summary1, rc1 = supervisor.supervise_once(store)
    assert rc1 == 0, summary1
    claims_after_failure = _claims_for(runs_dir, qfile.name, digest)
    assert len(claims_after_failure) == 1, claims_after_failure

    # Another terminal parent that sorts first now drains.
    _make_run(runs_dir, repo, "r-0", state="done", reason=None, key="parent-0")
    summary2, rc2 = supervisor.supervise_once(store)
    assert rc2 == 0 and summary2["ok"], summary2
    assert _claims_for(runs_dir, qfile.name, digest) == claims_after_failure, (
        "transient start_run failure left two claimed copies: "
        f"summary={summary2}"
    )
    assert len(fake.launches) == 1, fake.launches


def test_claim_obsolete_only_after_parent_acked_allows_fresh_key(
    tmp_path, repo, monkeypatch
):
    """The exact same queue name+bytes is a new submission with a fresh key
    once the claiming parent duty is acked."""
    _delete_keys(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    qbytes = _queue_bytes(repo, "new submission after ack")
    qfile = _write_queue(runs_dir, qbytes)
    digest = _digest(qbytes)
    derived = supervisor._deterministic_queue_key(qfile, digest)

    _make_run(runs_dir, repo, "r-a", state="done", reason=None, key="parent-a", acked_id="r-a:1")
    old_claim = {
        "parent_run_id": "r-a",
        "queue_file": qfile.name,
        "queue_sha256": digest,
        "key": derived,
    }
    _make_run(
        runs_dir,
        repo,
        "claim-old",
        state="running",
        key=derived,
        brief_extra={"queue_claim": old_claim},
    )
    store.set_key(derived, "claim-old")
    _make_run(runs_dir, repo, "r-0", state="done", reason=None, key="parent-0")

    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    monkeypatch.setattr(runner, "_ensure_worker_started", lambda *a, **k: None)
    summary, rc = supervisor.supervise_once(store)
    assert rc == 0 and summary["ok"], summary
    assert len(fake.launches) == 1, fake.launches
    assert fake.launches[0]["key"] == derived + "-2", fake.launches
    assert not qfile.exists()


def test_keyed_control_stays_single_across_earlier_parent(tmp_path, repo, monkeypatch):
    """Control: a keyed queue item remains single even when a different
    earlier-sorting terminal parent drains first."""
    _delete_keys(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    qbytes = json.dumps(
        {"repo": str(repo), "task": "keyed control", "key": "fixed-key-98", "wall_minutes": 2},
        sort_keys=True,
    ).encode("utf-8")
    qfile = _write_queue(runs_dir, qbytes)
    _make_run(runs_dir, repo, "r-a", state="done", reason=None, key="parent-a")

    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    monkeypatch.setattr(runner, "_ensure_worker_started", lambda *a, **k: None)
    real_write_state = supervisor.write_state

    def crash_before_intent(run_dir, state):
        intent = state.get("next_intent")
        if isinstance(intent, dict) and intent.get("next_run_id"):
            raise _Crash()
        return real_write_state(run_dir, state)

    monkeypatch.setattr(supervisor, "write_state", crash_before_intent)
    with pytest.raises(_Crash):
        supervisor.supervise_once(store)
    assert len(fake.launches) == 1, fake.launches
    assert qfile.exists()

    _make_run(runs_dir, repo, "r-0", state="done", reason=None, key="parent-0")
    monkeypatch.setattr(supervisor, "write_state", real_write_state)
    summary, rc = supervisor.supervise_once(store)
    assert rc == 0 and summary["ok"], summary
    assert len(fake.launches) == 1, (
        f"keyed control launched a duplicate: {fake.launches} summary={summary}"
    )
    assert not qfile.exists()


# ---------------------------------------------------------------------------
# 2. Persisted refused key-handoff state
# ---------------------------------------------------------------------------


def _force_default_refusal(monkeypatch) -> None:
    monkeypatch.setattr(st, "key_handoff_isolation_available", lambda: False)
    monkeypatch.delenv(UNISOLATED_ENV, raising=False)


def _suppress_worker_spawn(monkeypatch) -> None:
    monkeypatch.setattr(runner, "_ensure_worker_started", lambda *a, **k: None)


def test_refused_queue_continuation_persists_card_and_clears_on_optin(
    tmp_path, repo, monkeypatch
):
    _delete_keys(monkeypatch)
    _force_default_refusal(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    _make_run(runs_dir, repo, "done-refused", state="done", reason=None, key="done-key")
    qfile = _write_queue(runs_dir, _queue_bytes(repo, "queued after refusal"))
    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    _suppress_worker_spawn(monkeypatch)

    # 1) Refusal pass with a credential present, no opt-in.
    monkeypatch.setenv("AGENTKIT_API_KEY", FAKE_KEY)
    summary1, rc1 = supervisor.supervise_once(store)
    assert rc1 == 0, summary1
    assert summary1.get("key_handoff") == "refused_no_isolation", summary1
    assert fake.launches == [], summary1
    assert qfile.exists(), "refused queue item must remain"
    state_path = runs_dir / "done-refused" / "supervisor-state.json"
    state1 = _read_json(state_path)
    assert state1.get("key_handoff_refused") is True, state1
    card_path = runs_dir / "inbox" / "done-refused.json"
    assert card_path.is_file()
    before_stat = card_path.stat()

    # 2) A later keyless pass must keep escalating without launching and must
    # not rewrite the refused card every pass.
    monkeypatch.delenv("AGENTKIT_API_KEY", raising=False)
    st.clear_process_api_key()
    summary2, rc2 = supervisor.supervise_once(store)
    assert rc2 == 0, summary2
    assert fake.launches == [], summary2
    assert qfile.exists()
    state2 = _read_json(state_path)
    assert state2.get("key_handoff_refused") is True, state2
    after_stat = card_path.stat()
    assert after_stat.st_ino == before_stat.st_ino, "refused card was rewritten"
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns

    # 3) An accepted opt-in handoff clears the marker, continues exactly once,
    # and removes the stale refused card.
    monkeypatch.setenv("AGENTKIT_API_KEY", FAKE_KEY)
    monkeypatch.setenv(UNISOLATED_ENV, "1")
    summary3, rc3 = supervisor.supervise_once(store)
    assert rc3 == 0 and summary3["ok"], summary3
    assert summary3.get("key_handoff") == "accepted", summary3
    assert len(fake.launches) == 1, summary3
    assert fake.launches[0]["claim"]["queue_file"] == qfile.name
    assert not qfile.exists()
    state3 = _read_json(state_path)
    assert not state3.get("key_handoff_refused"), state3
    if card_path.exists():
        assert _read_json(card_path).get("reason") != supervisor.KEY_HANDOFF_REFUSED_REASON
    summary4, rc4 = supervisor.supervise_once(store)
    assert rc4 == 0, summary4
    assert len(fake.launches) == 1, "accepted continuation ran more than once"
    st.clear_process_api_key()


def test_refused_restart_persists_without_burning_retry_then_optin_once(
    tmp_path, repo, monkeypatch
):
    _delete_keys(monkeypatch)
    _force_default_refusal(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    _make_run(
        runs_dir,
        repo,
        "failed-refused",
        state="failed",
        reason="env_error",
        key="failed-key",
    )
    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    _suppress_worker_spawn(monkeypatch)

    monkeypatch.setenv("AGENTKIT_API_KEY", FAKE_KEY)
    summary1, rc1 = supervisor.supervise_once(store)
    assert rc1 == 0, summary1
    assert summary1.get("key_handoff") == "refused_no_isolation", summary1
    assert fake.launches == [], summary1
    state_path = runs_dir / "failed-refused" / "supervisor-state.json"
    state1 = _read_json(state_path)
    assert state1.get("restart_used") is False and state1.get("retry_count") == 0, state1
    assert state1.get("key_handoff_refused") is True, state1
    card_path = runs_dir / "inbox" / "failed-refused.json"
    assert card_path.is_file()
    ino_before = card_path.stat().st_ino
    mtime_before = card_path.stat().st_mtime_ns

    # Later keyless pass sees the durable refusal and must not launch the
    # doomed keyless retry or burn the single retry.
    monkeypatch.delenv("AGENTKIT_API_KEY", raising=False)
    st.clear_process_api_key()
    summary2, rc2 = supervisor.supervise_once(store)
    assert rc2 == 0, summary2
    assert fake.launches == [], summary2
    state2 = _read_json(state_path)
    assert state2.get("restart_used") is False and state2.get("retry_count") == 0, state2
    assert state2.get("key_handoff_refused") is True, state2
    assert card_path.stat().st_ino == ino_before, "refused card was rewritten"
    assert card_path.stat().st_mtime_ns == mtime_before

    # Accepted handoff continues the single retry exactly once and removes the
    # stale refusal card.
    monkeypatch.setenv("AGENTKIT_API_KEY", FAKE_KEY)
    monkeypatch.setenv(UNISOLATED_ENV, "1")
    summary3, rc3 = supervisor.supervise_once(store)
    assert rc3 == 0 and summary3["ok"], summary3
    assert summary3.get("key_handoff") == "accepted", summary3
    assert len(fake.launches) == 1, summary3
    assert fake.launches[0]["key"] == "failed-key-retry1"
    state3 = _read_json(state_path)
    assert state3.get("restart_used") is True and state3.get("retry_count") == 1, state3
    assert not state3.get("key_handoff_refused"), state3
    assert not card_path.exists(), "stale refused card remained after opt-in continuation"
    summary4, rc4 = supervisor.supervise_once(store)
    assert rc4 == 0, summary4
    assert len(fake.launches) == 1, "accepted retry ran more than once"
    st.clear_process_api_key()


def test_refusal_marker_survives_interrupted_card_write(tmp_path, repo, monkeypatch):
    """Alternate durability attack: a kill between the refusal state write and
    the card write must not let a later keyless pass launch."""
    _delete_keys(monkeypatch)
    _force_default_refusal(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    _make_run(runs_dir, repo, "marker-first", state="done", reason=None, key="mf-key")
    qfile = _write_queue(runs_dir, _queue_bytes(repo, "marker durability"))
    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    _suppress_worker_spawn(monkeypatch)

    monkeypatch.setenv("AGENTKIT_API_KEY", FAKE_KEY)
    real_card = supervisor._write_refusal_card

    def crash_card(*args, **kwargs):
        raise _Crash()

    monkeypatch.setattr(supervisor, "_write_refusal_card", crash_card)
    with pytest.raises(_Crash):
        supervisor.supervise_once(store)
    state = _read_json(runs_dir / "marker-first" / "supervisor-state.json")
    assert state.get("key_handoff_refused") is True, state
    assert not (runs_dir / "inbox" / "marker-first.json").exists()
    assert qfile.exists()

    monkeypatch.setattr(supervisor, "_write_refusal_card", real_card)
    monkeypatch.delenv("AGENTKIT_API_KEY", raising=False)
    st.clear_process_api_key()
    summary, rc = supervisor.supervise_once(store)
    assert rc == 0, summary
    assert fake.launches == [], summary
    assert qfile.exists()
    assert (runs_dir / "inbox" / "marker-first.json").is_file()


def test_never_had_key_open_endpoint_chain_still_continues(tmp_path, repo, monkeypatch):
    """Control: a run that never held a credential has no refusal marker and
    still gets its open-endpoint retry without any opt-in."""
    _delete_keys(monkeypatch)
    _force_default_refusal(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    _make_run(
        runs_dir,
        repo,
        "open-failed",
        state="failed",
        reason="env_error",
        key="open-key",
    )
    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    _suppress_worker_spawn(monkeypatch)

    summary, rc = supervisor.supervise_once(store)
    assert rc == 0 and summary["ok"], summary
    assert len(fake.launches) == 1, summary
    assert fake.launches[0]["key"] == "open-key-retry1"
    state = _read_json(runs_dir / "open-failed" / "supervisor-state.json")
    assert state.get("restart_used") is True and state.get("retry_count") == 1, state
    assert not state.get("key_handoff_refused"), state


# ---------------------------------------------------------------------------
# 3. Mutation-sensitive tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("check_rc", [0, 3], ids=["sealed_pass", "sealed_fail"])
def test_m7_sealed_result_cache_prevents_rerun_after_kill_before_intent(
    tmp_path, repo, monkeypatch, check_rc
):
    """M7: a supervisor kill after the sealed check completed but before the
    intent write must not rerun the check on recovery."""
    _delete_keys(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    # The sandboxed check sees repo read-only; place the counter in the
    # sandbox-writable runs directory instead.
    counter = runs_dir / "sealed-count.txt"
    script = (
        "from pathlib import Path; "
        f"p = Path({str(counter)!r}); "
        "n = int(p.read_text()) if p.exists() else 0; "
        "p.write_text(str(n + 1)); "
        f"raise SystemExit({check_rc})"
    )
    # Canonical manager-sealed spec: argv list, absolute cwd, numeric timeout.
    cmd = [sys.executable, "-c", script]
    spec = {"cmd": cmd, "cwd": str(repo), "timeout_s": 20}
    _make_run(
        runs_dir,
        repo,
        "sealed-run",
        state="done",
        reason=None,
        key="sealed-key",
        brief_extra={"sealed_checks": spec},
    )
    run_dir = store.run_dir("sealed-run")
    cache_path = supervisor._sealed_result_path(run_dir)
    assert not counter.exists()

    real_write_state = supervisor.write_state
    intent_writes: list[dict] = []

    def kill_before_intent(run_dir, state):
        intent = state.get("next_intent")
        if isinstance(intent, dict):
            # The check must have completed and durably cached its verdict
            # before the supervisor reaches the intent write.
            intent_writes.append(intent)
            assert counter.read_text(encoding="utf-8").strip() == "1"
            assert cache_path.is_file(), "sealed check result was not cached"
            raise _Crash()
        return real_write_state(run_dir, state)

    monkeypatch.setattr(supervisor, "write_state", kill_before_intent)
    with pytest.raises(_Crash):
        supervisor.supervise_once(store)
    assert len(intent_writes) == 1
    assert counter.read_text(encoding="utf-8").strip() == "1"
    cached = _read_json(cache_path)
    assert cached["spec_sha256"] == supervisor._sealed_spec_sha256(spec)
    assert cached["passed"] is (check_rc == 0)
    assert cached["returncode"] == check_rc

    monkeypatch.setattr(supervisor, "write_state", real_write_state)
    summary, rc = supervisor.supervise_once(store)
    assert rc == 0 and summary["ok"], summary
    assert counter.read_text(encoding="utf-8").strip() == "1", (
        "M7: sealed check reran after completion; result cache was not used"
    )
    cached_after = _read_json(cache_path)
    assert cached_after["spec_sha256"] == supervisor._sealed_spec_sha256(spec)
    assert cached_after["passed"] is (check_rc == 0)
    assert cached_after["returncode"] == check_rc
    card = _read_json(runs_dir / "inbox" / "sealed-run.json")
    assert card["kind"] == ("sealed_pass" if check_rc == 0 else "sealed_fail"), card


def _seed_crash_window_claim(
    runs_dir: Path,
    repo: Path,
    *,
    qname: str,
    old_digest: str,
    claim_parent: str,
) -> None:
    derived = supervisor._deterministic_queue_key(Path(qname), old_digest)
    claim = {
        "parent_run_id": claim_parent,
        "queue_file": qname,
        "queue_sha256": old_digest,
        "key": derived,
    }
    _make_run(
        runs_dir,
        repo,
        "claim-old",
        state="running",
        key=derived,
        task="old content",
        brief_extra={"queue_claim": claim},
    )
    # Simulate the key index written by the crashed launch (store is created
    # in the test, so write the mapping directly on the same layout).
    keys_file = runs_dir / "keys.json"
    keys = _read_json(keys_file) if keys_file.is_file() else {}
    keys[derived] = "claim-old"
    _write_json(keys_file, keys)


@pytest.mark.parametrize(
    "draining_parent", ["same_parent", "earlier_parent"], ids=["same_parent", "earlier_parent"]
)
def test_n3_rewritten_content_not_swallowed_as_crash_retry(
    tmp_path, repo, monkeypatch, draining_parent
):
    """N3: a same-named queue file rewritten to new bytes during the crash
    window is a new submission, not a crash-retry match for the old claim."""
    _delete_keys(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    qname = "001.json"
    old_bytes = _queue_bytes(repo, "old content")
    new_bytes = _queue_bytes(repo, "rewritten content")
    old_digest = _digest(old_bytes)
    new_digest = _digest(new_bytes)
    qfile = _write_queue(runs_dir, new_bytes, name=qname)
    derived_new = supervisor._deterministic_queue_key(qfile, new_digest)

    if draining_parent == "same_parent":
        _make_run(runs_dir, repo, "r-a", state="done", reason=None, key="parent-a")
        _seed_crash_window_claim(
            runs_dir, repo, qname=qname, old_digest=old_digest, claim_parent="r-a"
        )
    else:
        _make_run(runs_dir, repo, "r-a", state="done", reason=None, key="parent-a")
        _seed_crash_window_claim(
            runs_dir, repo, qname=qname, old_digest=old_digest, claim_parent="r-a"
        )
        _make_run(runs_dir, repo, "r-0", state="done", reason=None, key="parent-0")

    fake = _FakeLauncher(store)
    monkeypatch.setattr(runner, "start_run", fake)
    _suppress_worker_spawn(monkeypatch)
    summary, rc = supervisor.supervise_once(store)
    assert rc == 0 and summary["ok"], summary
    assert len(fake.launches) == 1, (
        "N3: rewritten content was swallowed as the old claim's crash retry: "
        f"{fake.launches} summary={summary}"
    )
    launched = fake.launches[0]
    assert launched["key"] == derived_new, launched
    assert launched["claim"]["queue_sha256"] == new_digest, launched


@pytest.mark.parametrize("kind", ["restart", "queue"], ids=["restart", "queue"])
def test_n7_worker_hook_real_supervisor_default_refusal(tmp_path, repo, monkeypatch, kind):
    """N7: real worker key release + hook + real supervisor subprocess must
    carry --key-handoff-refused and must not launch a doomed continuation."""
    _delete_keys(monkeypatch)
    _force_default_refusal(monkeypatch)
    runs_dir = tmp_path / "runs"
    store = RunStore(runs_dir)
    store.ensure()
    # Refusal must happen before any launch, so the repository need not exist.
    # If the hook mutation drops --key-handoff-refused, the child fails fast
    # instead of spawning a real worker during mutation testing.
    no_repo = tmp_path / "nonexistent-repo"
    if kind == "restart":
        run_id = "hook-restart"
        _make_run(
            runs_dir,
            no_repo,
            run_id,
            state="failed",
            reason="env_error",
            key="hook-key",
        )
    else:
        run_id = "hook-queue"
        _make_run(runs_dir, no_repo, run_id, state="done", reason=None, key="hook-key")
        _write_queue(runs_dir, _queue_bytes(no_repo, "doomed hook continuation"))

    seen_cmds: list[list[str]] = []
    procs = []
    real_popen = supervisor.subprocess.Popen

    def spy_popen(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)):
            seen_cmds.append([str(x) for x in cmd])
        proc = real_popen(cmd, *args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(supervisor.subprocess, "Popen", spy_popen)
    monkeypatch.setattr(runner, "_PENDING_HOOK_KEY_FD", None)
    monkeypatch.setattr(runner, "_PENDING_HOOK_KEY_REFUSED", False, raising=False)
    monkeypatch.setattr(runner, "_WORKER_KEY_STATE", None, raising=False)
    st.set_process_api_key(FAKE_KEY)
    runner._release_worker_key_for_terminal()
    assert runner._PENDING_HOOK_KEY_REFUSED is True
    runner._invoke_supervisor(store)
    for proc in procs:
        try:
            proc.wait(timeout=10)
        except Exception:
            pass

    supervise_cmds = [c for c in seen_cmds if "supervise" in c]
    assert supervise_cmds, seen_cmds
    assert "--key-handoff-refused" in supervise_cmds[0], supervise_cmds[0]

    run_dirs_before = {p.name for p in _run_dirs(runs_dir)}
    deadline = time.monotonic() + 8
    state: dict = {}
    card_path = runs_dir / "inbox" / f"{run_id}.json"
    while time.monotonic() < deadline:
        state_p = runs_dir / run_id / "supervisor-state.json"
        if state_p.is_file() and card_path.is_file():
            state = _read_json(state_p)
            if state.get("key_handoff_refused"):
                break
        time.sleep(0.05)
    assert state.get("key_handoff_refused") is True, state
    card = _read_json(card_path)
    assert card.get("reason") == supervisor.KEY_HANDOFF_REFUSED_REASON, card
    assert {p.name for p in _run_dirs(runs_dir)} == run_dirs_before, (
        "N7: refused worker hook launched a doomed continuation"
    )
    if kind == "queue":
        assert (runs_dir / "queue" / "001.json").exists()
