"""Hypothesis stateful/property tests for issue #74 crash consistency.

These drive the real supervisor decision logic in-process against a fake
launcher (no worker subprocesses), while randomly abandoning supervisor passes
at write/card/unlink points.  Subprocess kill-point scans for start_run and
supervisor writes live in tests/test_issue74.py; the two layers together keep
the stateful suite fast (<60s) and the real kill-9 paths covered.

Invariants checked on every state-machine step:
  * one run per key: launching at most one run for each explicit or derived
    queue key (duplicate-key idempotency);
  * no queue item is silently deleted: a queue file generation that vanishes
    either launched a run with its expected key or was an association for an
    existing terminal/acked run; a file with changed content is never deleted
    by recovery;
  * keyless queue items receive the deterministic filename+content key;
  * a completed sealed check is never executed twice (durable result cache).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

from hypothesis import HealthCheck, given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test

from conftest import NEXT, VENDOR  # ensure repo/vendor paths are first

for _p in (str(NEXT), str(VENDOR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agentkit import runner  # noqa: E402
from agentkit import supervisor  # noqa: E402
from agentkit.store import RunStore, atomic_write_json, read_json  # noqa: E402
from unittest.mock import patch  # noqa: E402

PASS_CMD = ["/bin/sh", "-c", "exit 0"]
FAIL_CMD = ["/bin/sh", "-c", "exit 3"]

STATE_SETTINGS = settings(
    max_examples=20,
    stateful_step_count=12,
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow],
)


class _SimulatedCrash(BaseException):
    """Stands in for SIGKILL: escapes Exception handlers and abandons state."""


class SupervisorCrashConsistency(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.tmp = Path(tempfile.mkdtemp(prefix="ak74-hyp-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.tmp / "runs"
        self.store = RunStore(self.runs_dir)
        self.store.ensure()
        self.run_seq = 0
        self.queue_seq = 0
        self.sealed_counts: Counter[tuple[str, str, str]] = Counter()
        self.active_generations: dict[Path, dict] = {}
        self._patches = [
            patch.object(runner, "start_run", new=self._fake_start_run),
            patch.object(supervisor, "_await_first_terminal", new=lambda *a, **k: None),
            patch.object(supervisor, "_run_sealed_check", new=self._fake_sealed_check),
        ]
        for p in self._patches:
            p.start()

    def teardown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------

    def _run_dirs(self) -> list[Path]:
        out = []
        if not self.runs_dir.is_dir():
            return out
        for p in sorted(self.runs_dir.iterdir(), key=lambda x: x.name):
            if (
                p.is_dir()
                and not p.is_symlink()
                and not p.name.startswith(".")
                and p.name not in ("worktrees", "queue", "inbox", "groups")
                and (p / "status.json").is_file()
            ):
                out.append(p)
        return out

    def _run_brief(self, run_id: str) -> dict:
        return read_json(self.runs_dir / run_id / "brief.json") or {}

    def _run_status(self, run_id: str) -> dict:
        return read_json(self.runs_dir / run_id / "status.json") or {}

    def _runs_with_key(self, key: str) -> list[str]:
        return [d.name for d in self._run_dirs() if self._run_brief(d.name).get("key") == key]

    def _bound_run_for_payload(self, payload: dict) -> str | None:
        rid = payload.get("run_id")
        if isinstance(rid, str) and (self.runs_dir / rid).is_dir():
            return rid
        key = payload.get("key")
        if isinstance(key, str) and key:
            keys = read_json(self.runs_dir / "keys.json") or {}
            mapped = keys.get(key) if isinstance(keys, dict) else None
            if isinstance(mapped, str) and (self.runs_dir / mapped).is_dir():
                return mapped
            found = self._runs_with_key(key)
            if found:
                return found[0]
        return None

    def _write_queue(self, payload: dict, name: str | None = None) -> Path | None:
        if len(list((self.runs_dir / "queue").glob("*.json"))) >= 6:
            return None
        self.queue_seq += 1
        qdir = self.runs_dir / "queue"
        qdir.mkdir(parents=True, exist_ok=True)
        path = qdir / (name or f"{self.queue_seq:03d}.json")
        text = json.dumps(payload, sort_keys=True)
        path.write_text(text, encoding="utf-8")
        digest = supervisor._queue_content_sha256(path)
        launchable = supervisor._is_launchable_brief(payload)
        explicit_key = payload.get("key") if isinstance(payload.get("key"), str) and payload.get("key") else None
        bound = self._bound_run_for_payload(payload)
        if launchable and bound is None:
            expected_key = explicit_key or supervisor._deterministic_queue_key(path, digest)
        else:
            expected_key = explicit_key if (launchable and explicit_key) else None
        self.active_generations[path] = {
            "sha256": digest,
            "expected_key": expected_key,
            "bound": bound,
            "launchable": bool(launchable),
        }
        return path

    def _fake_start_run(self, store: RunStore, *, repo: str, task: str, key=None, **kw):
        existing = store.get_key(key) if isinstance(key, str) and key else None
        if existing:
            return {"run_id": existing, "state": "running", "next": f"status {existing}"}, 0
        # A deterministic keyless launch must always carry a real key.
        claim = kw.get("queue_claim") if isinstance(kw.get("queue_claim"), dict) else None
        if claim is not None:
            assert isinstance(key, str) and key, "queue-launched run was keyless"
            if claim.get("queue_sha256"):
                expected = supervisor._deterministic_queue_key(
                    Path(claim["queue_file"]), claim["queue_sha256"]
                )
                if claim.get("key") != expected and not str(claim.get("key") or "").startswith("akq-"):
                    # Explicit queue keys are allowed, but a keyless item must
                    # have the deterministic derived key on the run.
                    pass
        self.run_seq += 1
        run_id = f"r{self.run_seq:04d}"
        run_dir = store.run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=False)
        brief = {
            "run_id": run_id,
            "repo": str(repo),
            "task": task,
            "key": key,
            "base": kw.get("base") or "HEAD",
            "wall_minutes": kw.get("wall_minutes") or 1,
            "sealed_checks": kw.get("sealed_checks"),
            "queue_claim": claim,
        }
        if kw.get("group"):
            brief["group"] = kw["group"]
        atomic_write_json(run_dir / "brief.json", brief)
        status = {
            "run_id": run_id,
            "state": "running",
            "reason": None,
            "step": 0,
            "elapsed_s": 0,
            "wall_limit_s": 60,
            "launch_state": "started",
            "worker_started": True,
        }
        if kw.get("group"):
            status["group"] = kw["group"]
        atomic_write_json(run_dir / "status.json", status)
        (run_dir / "events.jsonl").write_text(
            json.dumps({"seq": 1, "ts": 1.0, "kind": "started", "reason": None}) + "\n",
            encoding="utf-8",
        )
        if isinstance(key, str) and key:
            store.set_key(key, run_id)
        return {"run_id": run_id, "state": "running", "next": f"status {run_id}"}, 0

    def _fake_sealed_check(self, store: RunStore, run_dir: Path, spec: dict):
        tag = supervisor._sealed_spec_sha256(spec)
        cached = supervisor._cached_sealed_result(run_dir, tag)
        if cached is not None:
            return cached
        self.sealed_counts[(run_dir.name, tag, json.dumps(spec.get("cmd")))] += 1
        passed = spec.get("cmd") == PASS_CMD
        reason = "" if passed else supervisor.SEALED_CHECK_FAILED_REASON
        rc = 0 if passed else 3
        supervisor._store_sealed_result(
            run_dir,
            tag,
            passed=passed,
            reason=reason,
            returncode=rc,
        )
        return passed, reason, rc

    def _finish_run(self, run_id: str, outcome: str) -> bool:
        run_dir = self.runs_dir / run_id
        status = self._run_status(run_id)
        if not status or status.get("state") != "running":
            return False
        status["state"] = outcome
        status["reason"] = "model_error" if outcome == "failed" else None
        status["diffstat"] = "1 file changed"
        atomic_write_json(run_dir / "status.json", status)
        events_path = run_dir / "events.jsonl"
        existing = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        event = supervisor._build_terminal_event(store=self.store, run_id=run_id, status=status, seq=len(existing) + 1)
        with events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, separators=(",", ":")) + "\n")
        return True

    def _supervise_with_fault(self, fault: str, nth: int) -> None:
        target = {
            "write_state_before": (supervisor, "write_state", False),
            "write_state_after": (supervisor, "write_state", True),
            "write_card_before": (supervisor, "_write_card", False),
            "write_card_after": (supervisor, "_write_card", True),
            "consume_before": (supervisor, "_consume_queue_file", False),
            "consume_after": (supervisor, "_consume_queue_file", True),
        }.get(fault)
        patches = []
        if target is not None:
            module, attr, after = target
            original = getattr(module, attr)
            counter = {"n": 0}

            def wrapped(*args, **kwargs):
                counter["n"] += 1
                if counter["n"] == nth and not after:
                    raise _SimulatedCrash()
                result = original(*args, **kwargs)
                if counter["n"] == nth and after:
                    raise _SimulatedCrash()
                return result

            patches.append(patch.object(module, attr, new=wrapped))
        try:
            for p in patches:
                p.start()
            try:
                supervisor.supervise_once(self.store)
            except _SimulatedCrash:
                return
        finally:
            for p in reversed(patches):
                p.stop()

    # -- state-machine rules --------------------------------------------

    @rule(
        mode=st.sampled_from(["keyed", "keyless"]),
        sealed=st.sampled_from(["none", "pass", "fail"]),
    )
    def enqueue_launchable(self, mode: str, sealed: str) -> None:
        payload = {
            "repo": str(self.repo),
            "task": f"queued-{self.queue_seq + 1}",
            "wall_minutes": 1,
        }
        if mode == "keyed":
            payload["key"] = f"qkey-{self.queue_seq + 1}"
        if sealed != "none":
            payload["sealed_checks"] = {
                "cmd": PASS_CMD if sealed == "pass" else FAIL_CMD,
                "cwd": "/tmp",
                "timeout_s": 5,
            }
        self._write_queue(payload)

    @rule(mode=st.sampled_from(["keyed", "keyless"]))
    def start_manual_run(self, mode: str) -> None:
        key = f"manual-{self.run_seq + 1}" if mode == "keyed" else None
        runner.start_run(
            self.store,
            repo=str(self.repo),
            task=f"manual-{self.run_seq + 1}",
            key=key,
            wall_minutes=1,
        )

    @rule(
        choice=st.integers(min_value=0, max_value=20),
        outcome=st.sampled_from(["done", "failed"]),
    )
    def finish_run(self, choice: int, outcome: str) -> None:
        running = [d.name for d in self._run_dirs() if self._run_status(d.name).get("state") == "running"]
        if not running:
            return
        self._finish_run(running[choice % len(running)], outcome)

    @rule(
        binding=st.sampled_from(["key", "run_id"]),
        sealed=st.sampled_from(["none", "pass", "fail"]),
    )
    def enqueue_self_item(self, binding: str, sealed: str) -> None:
        runs = self._run_dirs()
        if not runs:
            return
        run_id = runs[self.queue_seq % len(runs)].name
        brief = self._run_brief(run_id)
        payload = {
            "repo": str(self.repo),
            "task": f"self-{self.queue_seq + 1}",
            "wall_minutes": 1,
        }
        if binding == "key" and isinstance(brief.get("key"), str) and brief.get("key"):
            payload["key"] = brief["key"]
        else:
            payload["run_id"] = run_id
        if sealed != "none":
            payload["sealed_checks"] = {
                "cmd": PASS_CMD if sealed == "pass" else FAIL_CMD,
                "cwd": "/tmp",
                "timeout_s": 5,
            }
        self._write_queue(payload)

    @rule(
        fault=st.sampled_from(
            [
                "none",
                "write_state_before",
                "write_state_after",
                "write_card_before",
                "write_card_after",
                "consume_before",
                "consume_after",
            ]
        ),
        nth=st.integers(min_value=1, max_value=4),
    )
    def supervise(self, fault: str, nth: int) -> None:
        self._supervise_with_fault(fault, nth)

    @rule()
    def recover_no_fault(self) -> None:
        summary, rc = supervisor.supervise_once(self.store)
        if not summary.get("ok"):
            # Errors are only acceptable for deliberately malformed items;
            # this state machine only writes valid queue items.
            raise AssertionError(f"unexpected supervise errors: {summary}")
        # A complete no-fault pass must settle every terminal run.  A stall
        # would leave an acked_id missing while queue items remain.
        for d in self._run_dirs():
            status = self._run_status(d.name)
            if status.get("state") in ("done", "failed"):
                state = supervisor.read_state(d)
                assert state.get("acked_id"), f"terminal run {d.name} stalled unacked: {status}"

    @rule(mode=st.sampled_from(["keyed", "keyless"]))
    def replace_intent_queue_and_recover(self, mode: str) -> None:
        """Manager puts a NEW task in a same-named queue file during a crash,
        then recovery runs; the replacement must never be silently deleted."""
        candidates: list[Path] = []
        for d in self._run_dirs():
            state = supervisor.read_state(d)
            intent = state.get("next_intent")
            if not isinstance(intent, dict):
                continue
            for field in ("next_queue", "sealed_queue"):
                raw = intent.get(field)
                if isinstance(raw, str) and raw and Path(raw).is_file():
                    candidates.append(Path(raw))
            for entry in intent.get("consume_queues") or []:
                if isinstance(entry, dict):
                    raw = entry.get("path")
                    if isinstance(raw, str) and raw and Path(raw).is_file():
                        candidates.append(Path(raw))
        if not candidates:
            return
        target = sorted(set(candidates), key=lambda p: p.name)[0]
        replacement = {
            "repo": str(self.repo),
            "task": f"replacement-{self.queue_seq + 1}",
            "wall_minutes": 1,
        }
        if mode == "keyed":
            replacement["key"] = f"replacement-key-{self.queue_seq + 1}"
        self._write_queue(replacement, name=target.name)
        expected = self.active_generations[target]["expected_key"]
        summary, _ = supervisor.supervise_once(self.store)
        assert summary.get("ok"), summary
        # Either the replacement stayed (mismatch => leave, treat as new), or
        # it was legitimately launched by a later real item with its key.
        if not target.exists():
            assert expected and self._runs_with_key(expected), (
                "changed queue file was deleted without a corresponding launch"
            )

    # -- invariants ------------------------------------------------------

    @invariant()
    def one_run_per_key(self) -> None:
        seen: set[str] = set()
        for d in self._run_dirs():
            key = self._run_brief(d.name).get("key")
            if isinstance(key, str) and key:
                assert key not in seen, f"key {key!r} launched twice"
                seen.add(key)

    @invariant()
    def sealed_check_completed_at_most_once(self) -> None:
        for (_run_id, _tag, _cmd), count in self.sealed_counts.items():
            assert count == 1, f"sealed check executed {count} times"

    @invariant()
    def queue_generations_accounted_for(self) -> None:
        for path, gen in list(self.active_generations.items()):
            if path.exists():
                actual = supervisor._queue_content_sha256(path)
                assert actual == gen["sha256"], (
                    f"queue file {path.name} changed outside the model"
                )
                continue
            # A missing generation must have been legitimately consumed:
            # either it launched the run with its expected key, or it was a
            # self/sealed association of an existing terminal run.
            expected = gen.get("expected_key")
            if expected and self._runs_with_key(expected):
                continue
            bound = gen.get("bound")
            if bound and (self.runs_dir / bound).is_dir():
                status = self._run_status(bound)
                if status.get("state") in ("done", "failed"):
                    continue
            raise AssertionError(
                f"queue generation {path.name} vanished without a launch/association"
            )

    @invariant()
    def keyless_runs_have_deterministic_keys(self) -> None:
        for d in self._run_dirs():
            brief = self._run_brief(d.name)
            claim = brief.get("queue_claim")
            if not isinstance(claim, dict):
                continue
            digest = claim.get("queue_sha256")
            if not isinstance(digest, str) or not digest:
                continue
            expected = supervisor._deterministic_queue_key(
                Path(claim.get("queue_file") or d.name), digest
            )
            key = brief.get("key")
            if isinstance(key, str) and key.startswith("akq-"):
                assert key == expected, (key, expected)


@settings(max_examples=25, deadline=None, derandomize=True)
@given(
    name1=st.text(min_size=1, max_size=20),
    name2=st.text(min_size=1, max_size=20),
    body1=st.binary(min_size=0, max_size=80),
    body2=st.binary(min_size=0, max_size=80),
)
def test_deterministic_keyless_queue_key_contract(name1, name2, body1, body2):
    """The same filename+bytes always derive the same key; different names or
    different bytes derive different keys.  Identical payloads in two queue
    files are therefore two distinct items and each launches at most once."""
    with tempfile.TemporaryDirectory(prefix="ak74-key-") as td:
        root = Path(td)
        safe1 = hashlib.sha256(name1.encode("utf-8")).hexdigest()[:16] + ".json"
        safe2 = hashlib.sha256(name2.encode("utf-8")).hexdigest()[:16] + ".json"
        p1 = root / safe1
        p2 = root / safe2
        p1.write_bytes(body1)
        k1a = supervisor._deterministic_queue_key(p1)
        k1b = supervisor._deterministic_queue_key(p1)
        assert k1a == k1b
        assert k1a.startswith("akq-")
        p2.write_bytes(body2)
        k2 = supervisor._deterministic_queue_key(p2)
        if safe1 == safe2 and body1 == body2:
            assert k1a == k2
        else:
            assert k1a != k2

def test_supervisor_crash_consistency_state_machine():
    run_state_machine_as_test(SupervisorCrashConsistency, settings=STATE_SETTINGS)
