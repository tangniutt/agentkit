# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Post-0.3.0 batch 1, feature A: the compact retry snapshot.

Offline everywhere: no model call, no worker process. The builder is fed plain artefacts (a task
record, a seven-field report, a pack manifest) plus a real git worktree for the changed-file
probe. Acceptance is a sabotage control: on the pristine 0.3.0 tree (no ``agentkit.snapshot``,
no ``[tasks] snapshot_tokens``, no snapshot in the resume zone) every test here fails or errors.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agentkit import dispatch as D
from agentkit import resumepack, snapshot as S
from agentkit.config import config_problems, task_settings
from agentkit.tokens import estimate

from pack_seed import seed


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x", "PATH": "/usr/bin:/bin"}
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True, env=env)
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")  # an edit
    return root


def _report(**kw):
    from agentkit import report as R

    base = dict(status="fail", changed_files=["calc.py"],
                commands_run=[{"cmd": "pytest -q", "exit": 1}],
                checks=[{"cmd": "pytest -q", "result": "fail"}, {"cmd": "ruff check", "result": "pass"}],
                dead_ends=["swapped the operands first"], next_step="fix the sign in add()")
    base.update(kw)
    rep = R.structure(**base)
    rep["verdict"] = "fail"
    return rep


TASK = {"id": "t1a2b3c", "base": "HEAD", "status": "paused", "reason": "paused: 429", "attempts": 2}


# ---------------------------------------------------------------- the builder


def test_retry_snapshot_has_the_facts_and_is_labelled_context_not_instructions(tmp_path):
    root = _repo(tmp_path)
    snap = S.build(TASK, worktree=root, report={"verdict": "fail", "checks": _report()["checks"],
                                                "handover": _report()}, max_tokens=600)
    text = snap["text"]
    assert text.startswith("RETRY SNAPSHOT (context only")
    assert "not instructions" in text
    for needle in ("paused", "attempt 2", "429", "verdict: fail", "pytest -q -> fail",
                   "calc.py", "fix the sign", "swapped the operands"):
        assert needle in text, needle
    assert snap["tokens"] == estimate(text) and snap["tokens"] <= 600
    assert snap["dropped"] == []


def test_manifest_is_reduced_to_counts_never_kept_text(tmp_path):
    root = _repo(tmp_path)
    manifest = {"kept": [{"id": "SECRET-KEPT-TEXT"}, {"id": "x"}], "dropped": [{"reason": "budget"}],
                "tokens": {"total": 321}}
    snap = S.build(TASK, worktree=root, report=None, manifest=manifest)
    assert "2 kept" in snap["text"] and "1 dropped" in snap["text"] and "321 tokens" in snap["text"]
    assert "SECRET-KEPT-TEXT" not in snap["text"]


def test_cap_truncation_is_recorded_never_silent(tmp_path):
    root = _repo(tmp_path)
    big = TASK | {"reason": "x" * 400}
    rep = _report(changed_files=[f"src/m{i}.py" for i in range(20)],
                  dead_ends=[f"dead end {i}" for i in range(8)])
    snap = S.build(big, worktree=root, report={"verdict": "fail", "handover": rep}, max_tokens=60)
    assert estimate(snap["text"]) <= 60
    # the header survives so the reader knows a snapshot existed; the truncation is recorded
    assert snap["text"].startswith("RETRY SNAPSHOT")
    assert snap["dropped"] and snap["dropped"][0]["item"] == "snapshot_sections"
    assert snap["dropped"][0]["dropped"] > 0 and snap["dropped"][0]["reason"] == "snapshot cap"


def test_cap_zero_disables_the_feature_entirely(tmp_path):
    root = _repo(tmp_path)
    snap = S.build(TASK, worktree=root, report={"verdict": "fail", "handover": _report()}, max_tokens=0)
    assert snap["text"] == "" and snap["tokens"] == 0 and snap["facts"] == {"disabled": True}
    assert resumepack.retry_snapshot(TASK, root, tmp_path / "d", 0) is None


def test_nothing_factual_yields_no_snapshot(tmp_path):
    root = _repo(tmp_path)
    # a swept-clean tree and a bare task record: no facts -> no file, no context
    clean = tmp_path / "clean"
    clean.mkdir()
    snap = S.build({"id": "t1a2b3c", "base": "HEAD"}, worktree=clean, report=None, manifest=None)
    assert snap["text"] == "" and snap["dropped"] == []


def test_write_and_purge_keep_the_file_honest(tmp_path):
    root = _repo(tmp_path)
    d = tmp_path / "taskdir"
    d.mkdir()
    snap = S.build(TASK, worktree=root, report={"handover": _report()}, max_tokens=600)
    p = S.write(d, snap)
    assert p == d / "snapshot.json" and S.read(d)["tokens"] == snap["tokens"]
    S.purge(d)
    assert S.read(d) is None
    assert S.write(d, {"text": ""}) is None            # an empty snapshot is never written


# ---------------------------------------------------------------- the config switch


def test_task_settings_default_and_validation():
    assert task_settings({})["snapshot_tokens"] == 600
    assert task_settings({"tasks": {"snapshot_tokens": 0}})["snapshot_tokens"] == 0
    assert task_settings({"tasks": {"snapshot_tokens": 120}})["snapshot_tokens"] == 120
    assert task_settings({"tasks": {"snapshot_tokens": -1}})["snapshot_tokens"] == 600   # invalid keeps default
    assert config_problems({"tasks": {"snapshot_tokens": 0}}) == []
    assert config_problems({"tasks": {"snapshot_tokens": -5}})               # rejected, not silently ignored
    assert config_problems({"tasks": {"snapshot_tokens": True}})


# ---------------------------------------------------------------- the wiring (pack resume zone)


def test_a_fresh_task_gets_no_snapshot_and_byte_identical_pack(tmp_path):
    """No snapshot file, no resumes, no seam text -> the resume zone is exactly what it was."""
    from agentkit import pack

    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    task = {"id": "tsnap", "goal": "fix add() in calc.py", "checks": ["python -m pytest -q"], "allow": ["calc.py"],
            "memory_pack": ["calc-notes", "test-command"], "base": "HEAD", "backend": "builtin"}
    p = pack.build(root, {}, dict(task), "builtin", root, d)
    assert p.resume is None                              # nothing fed, exactly as before
    assert "resume" not in p.manifest["tokens"]["by_zone"]


def test_a_retry_gets_the_stored_snapshot_in_the_resume_zone(tmp_path):
    from agentkit import pack

    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    snap = S.build(TASK, worktree=root, report=_report(), max_tokens=600)
    S.write(d, snap)
    task = {"id": "tsnap", "goal": "fix add() in calc.py", "checks": ["python -m pytest -q"], "allow": ["calc.py"],
            "memory_pack": ["calc-notes", "test-command"], "base": "HEAD", "backend": "builtin",
            "resumes": 1, "resume_state": {"status": "paused", "files_changed": ["calc.py"]}}
    p = pack.build(root, {}, task, "builtin", root, d)
    assert "RETRY SNAPSHOT" in p.resume
    assert "verifier verdict: fail" in p.resume and "pytest -q -> fail" in p.resume
    # the legacy resume pack comes first; the snapshot is context after it
    if "RESUME PACK" in p.resume:
        assert p.resume.index("RESUME PACK") < p.resume.index("RETRY SNAPSHOT")
    assert "RETRY SNAPSHOT" not in p.brief


def test_the_legacy_pack_off_assembly_also_carries_it(tmp_path):
    from agentkit import pack

    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    snap = S.build(TASK, worktree=root, report={"handover": _report()}, max_tokens=600)
    S.write(d, snap)
    task = {"id": "tsnap", "goal": "fix add()", "checks": ["python -m pytest -q"], "base": "HEAD",
            "backend": "codex", "resumes": 1}
    p = pack.build(root, {"pack": {"enabled": False}}, task, "codex", root, d)
    assert "RETRY SNAPSHOT" in p.resume


def test_retry_snapshot_is_persisted_next_to_report_json(tmp_path):
    root = _repo(tmp_path)
    d = tmp_path / "taskdir"
    d.mkdir()
    snap = resumepack.retry_snapshot(TASK, root, d, 600)
    assert snap and (d / "snapshot.json").exists()
    stored = json.loads((d / "snapshot.json").read_text(encoding="utf-8"))
    assert stored["text"] == snap["text"] and stored["cap"] == 600
    assert "calc.py" in stored["text"]


def test_pack_manifest_shows_what_a_retry_was_fed(tmp_path):
    from types import SimpleNamespace

    from agentkit import pack
    from agentkit.core import Ctx

    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "t1a2b3c"
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps({
        "id": "t1a2b3c", "goal": "fix add()", "checks": [], "base": "HEAD", "backend": "builtin",
        "status": "paused", "worktree": "."}), encoding="utf-8")
    S.write(d, S.build({"id": "t1a2b3c", "base": "HEAD", "status": "paused"},
                       worktree=root, report={"handover": _report()}, max_tokens=600))
    view = SimpleNamespace(task="t1a2b3c", query=None, out=None, raw=False, manifest=True, tokens=0)
    res = pack.cmd_pack(Ctx(root=root, cwd=root, config={}), view)
    assert res.data["retry_snapshot"]["tokens"] > 0 and res.data["retry_snapshot"]["cap"] == 600


def test_snapshot_render_never_exceeds_a_realistic_cap():
    facts = {"status": "paused", "stopped_because": "budget", "attempt": 3,
             "last_verdict": "fail", "failing_checks": [f"check{i} -> fail" for i in range(8)],
             "files_changed": [f"src/f{i}.py" for i in range(20)], "files_changed_total": 20,
             "dead_ends": ["a", "b", "c", "d"], "pack": {"kept": 9, "dropped": 3, "tokens": 500}}
    full = "\n".join([S.HEADER] + S._sections(facts))
    for cap in (40, 60, 80, 120, 200, 600):
        text, dropped = S.render(facts, max_tokens=cap)
        assert estimate(text) <= cap, (cap, estimate(text))
        if estimate(full) > cap:
            assert dropped, f"cap {cap} truncated without a record"
            assert dropped[0]["reason"] == "snapshot cap"
    # a cap below the header floor keeps the header plus an honest count, never a silent nothing
    text, dropped = S.render(facts, max_tokens=1)
    assert "RETRY SNAPSHOT" in text and "omitted by the snapshot cap" in text and dropped


def test_no_predicted_cost_or_model_call_in_the_snapshot():
    import inspect

    src = inspect.getsource(S)
    assert "usd" not in src and "predicted" not in src.lower()
    # the module names no model client
    assert "models" not in src and "urllib" not in src


def test_restart_through_the_seam_carries_the_dead_attempt_snapshot(tmp_path):
    """A group restart re-dispatches a FRESH task, so the snapshot must ride the seam, not the
    new task's own dir."""
    from types import SimpleNamespace

    from agentkit import dispatch as D
    from agentkit import groups as G

    gdir = tmp_path / "gdir"
    world = {"available_mib": 6121, "host_cpus": 4.0, "limits": {"max_parallel": 2}}
    state = {"id": "gabc123", "subtasks": {"w": {"after": [], "kind": "write", "paths": ["calc.py"],
                                                 "status": "running", "task_id": "t1a2b3c"}},
             "budget": {"token_budget": 0, "max_parallel": 2}}
    G.request_restart(state, "w", reason="box died")
    # the dead attempt's task dir holds a snapshot built from its record (no report yet)
    root = _repo(tmp_path)
    tdir = root / ".agentkit" / "tasks" / "t1a2b3c"
    tdir.mkdir(parents=True)
    (tdir / "task.json").write_text(json.dumps({"id": "t1a2b3c", "status": "interrupted", "base": "HEAD",
                                                "worktree": ".", "reason": "killed", "attempts": 1}), encoding="utf-8")
    res = G.consume_restart(state, "w", root=root)
    assert res["applied"]
    snap = state["subtasks"]["w"].get("restart_snapshot")
    assert snap and "RETRY SNAPSHOT" in snap["text"] and "calc.py" in snap["text"]
    # the seam renders it into the resume zone, labelled, and records its size
    pack = D.prepare_dispatch(D.context(subtask_id="w", retry_snapshot=snap), "existing context")
    assert "RETRY SNAPSHOT" in pack["text"] and "existing context" in pack["text"]
    assert pack["retry_snapshot"]["tokens"] > 0 and pack["dropped_items"] == []


def test_restart_without_a_task_dir_writes_nothing(tmp_path):
    from agentkit import groups as G

    state = {"id": "gabc123", "subtasks": {"w": {"after": [], "kind": "write", "paths": ["calc.py"],
                                                 "status": "running", "task_id": "t1a2b3c"}},
             "budget": {"token_budget": 0, "max_parallel": 2}}
    G.request_restart(state, "w", reason="box died")
    res = G.consume_restart(state, "w", root=tmp_path)   # no task dir on disk
    assert res["applied"] and "restart_snapshot" not in state["subtasks"]["w"]
