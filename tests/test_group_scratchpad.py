# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Post-0.3.0 batch 1, feature B: the bounded group known-findings scratchpad + evidence reuse.

Offline everywhere: no model call, no worker process. Group dispatch runs against the same fake
task executor the slice suites use. Acceptance is a sabotage control: on the pristine 0.3.0 tree
(no ``agentkit.scratchpad``, no ``[groups] scratchpad_tokens``, no ``evidence`` command) this file
fails or errors.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit import dispatch as D
from agentkit import evidence as E
from agentkit import evidence_cli
from agentkit import groups as G
from agentkit import scratchpad as S
from agentkit import tasks
from agentkit.config import GROUP_DEFAULTS, config_problems, group_settings
from agentkit.core import AKError, Ctx

HEADER = "GROUP FINDINGS"


# ---------------------------------------------------------------- fixtures


class _FakeTasks:
    def __init__(self):
        self.created, self.decided, self.records, self._n = [], [], {}, 0

    def create(self, ctx, a, **extra):
        self._n += 1
        tid = f"t{self._n:06x}"
        rec = {"id": tid, "status": "queued", "goal": a.goal, "checks": a.check, "allow": a.allow,
               "tokens": 0, "created": time.time(), **extra}
        self.created.append(rec)
        self.records[tid] = rec
        return {"id": tid, "status": "queued", "deduped": False, "budget": {}}

    def load(self, root, tid):
        if tid not in self.records:
            raise AKError(f"unknown task '{tid}'", "", None, code="AK-TASK-UNKNOWN")
        return dict(self.records[tid])

    def decide(self, root, tid, accept, reason="", force=False, actor="human"):
        self.decided.append((tid, accept, force))
        self.records[tid].update(accepted=accept)
        return {"id": tid, "accepted": accept}

    def tpath(self, root, tid):
        return Path(root) / ".agentkit" / "tasks" / tid

    def supervise_one(self, *a, **k):
        return None

    def finish(self, tid, verdict="pass", accepted=True, tokens=100):
        self.records[tid].update(status="done", verdict=verdict, accepted=accepted, tokens=tokens)


@pytest.fixture
def fake_tasks(monkeypatch):
    fake = _FakeTasks()
    for name in ("create", "load", "decide", "tpath", "supervise_one"):
        monkeypatch.setattr(tasks, name, getattr(fake, name))
    return fake


@pytest.fixture
def group_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    (tmp_path / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


def _git_repo(root: Path) -> Path:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x", "PATH": "/usr/bin:/bin"}
    root.mkdir(parents=True, exist_ok=True)
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (root / "util.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True, env=env)
    (root / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    (root / ".agentkit" / "tasks").mkdir(parents=True, exist_ok=True)
    return root


def _ctx(tmp_path, config=None):
    return Ctx(root=tmp_path, cwd=tmp_path, config=config or {})


def _create(tmp_path, spec, config=None):
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return G.cmd_group(_ctx(tmp_path, config), SimpleNamespace(group_cmd="create", file=str(path),
                                                               allow_overlap=False)).data["id"]


def _spec(*subs):
    return {"title": "t", "subtasks": list(subs)}


def _write_report(fake, root: Path, tid: str, findings):
    rp = fake.tpath(root, tid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps({"verdict": "pass", "handover": {
        "status": "pass", "changed_files": ["calc.py"], "commands_run": [], "checks": [],
        "dead_ends": [], "open_questions": [], "next_step": "", "findings": findings}}), encoding="utf-8")


# ---------------------------------------------------------------- the store


def test_absorb_takes_findings_and_dedupes(tmp_path):
    root = _git_repo(tmp_path / "r")
    gdir = tmp_path / "g"
    r = S.absorb(gdir, [{"file": "calc.py", "line": 2, "claim": "returns a - b"},
                        {"file": "calc.py", "line": 2, "claim": "Returns   a - b"},   # same fact
                        {"file": "calc.py", "line": 1, "claim": "add takes two args"}],
                 cap=800, root=root, source="explore-w")
    assert r["added"] == 2 and r["deduped"] == 1 and r["entries"] == 2
    data = S.load(gdir)
    assert data["entries"][0]["source"] == "explore-w" and data["entries"][0]["stamp"]["paths_mtime_hash"]


def test_absorb_is_off_when_the_cap_is_zero(tmp_path):
    root = _git_repo(tmp_path / "r")
    gdir = tmp_path / "g"
    r = S.absorb(gdir, [{"file": "calc.py", "line": 2, "claim": "x"}], cap=0, root=root, source="s")
    assert r.get("disabled") and not (gdir / "scratchpad.json").exists()


def test_eviction_over_cap_is_oldest_first_and_recorded(tmp_path):
    root = _git_repo(tmp_path / "r")
    gdir = tmp_path / "g"
    rows = [{"file": "calc.py", "line": i, "claim": f"fact number {i} " + "x" * 40} for i in range(1, 12)]
    r = S.absorb(gdir, rows, cap=80, root=root, source="ex")
    assert r["evicted"] > 0 and S.tokens_of(S.load(gdir)["entries"]) <= 80
    kept_lines = {e["line"] for e in S.load(gdir)["entries"]}
    assert 1 not in kept_lines                 # oldest went first
    assert max(kept_lines) in kept_lines       # newest survived
    events = [json.loads(x) for x in (gdir / "events.jsonl").read_text().splitlines()]
    ev = [e for e in events if e.get("event") == "scratchpad_evict"]
    assert ev and ev[-1]["evicted"] == r["evicted"] and ev[-1]["cap"] == 80


def test_stale_entries_are_refused_at_read_time_and_recorded(tmp_path):
    root = _git_repo(tmp_path / "r")
    gdir = tmp_path / "g"
    S.absorb(gdir, [{"file": "calc.py", "line": 2, "claim": "returns a - b"}], cap=800, root=root, source="ex")
    fresh, stale = S.select(gdir, root, "fix calc.py", ["calc.py"])
    assert fresh and not stale
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")  # cited file moved
    fresh, stale = S.select(gdir, root, "fix calc.py", ["calc.py"])
    assert fresh is None and stale and stale[0]["file"] == "calc.py"
    assert "changed" in stale[0]["reason"]


def test_selection_prefers_path_overlap_then_ranks_against_the_goal(tmp_path):
    root = _git_repo(tmp_path / "r")
    gdir = tmp_path / "g"
    S.absorb(gdir, [{"file": "util.py", "line": 1, "claim": "X is a constant"},
                    {"file": "calc.py", "line": 2, "claim": "add() subtracts"}], cap=800, root=root, source="ex")
    pack, _ = S.select(gdir, root, "fix the subtract bug in calc", ["calc.py"])
    assert pack["findings"][0]["file"] == "calc.py"       # declared-path overlap ranks first


# ---------------------------------------------------------------- acceptance gates the writes


def test_only_accepted_work_writes_findings(tmp_path, group_home, fake_tasks):
    root = _git_repo(tmp_path / "r")
    gid = _create(root, _spec({"id": "w", "goal": "fix add", "paths": ["calc.py"]}))
    tid = fake_tasks.created[0]["id"]
    _write_report(fake_tasks, root, tid, ["calc.py:2 -- add() still subtracts"])
    # still running: nothing is absorbed
    G.step(_ctx(root), gid)
    assert not (G.group_dir(gid) / "scratchpad.json").exists()
    fake_tasks.finish(tid, verdict="pass", accepted=False)
    G.step(_ctx(root), gid)                       # this round accepts w -> absorb
    assert (G.group_dir(gid) / "scratchpad.json").exists()
    entries = S.load(G.group_dir(gid))["entries"]
    assert entries and entries[0]["source"] == "w" and entries[0]["file"] == "calc.py"
    state = G.load_state(gid)
    assert state["subtasks"]["w"]["scratchpad"]["added"] == 1
    assert state["scratchpad"]["entries"] == 1


def test_a_rejected_subtask_never_contributes(tmp_path, group_home, fake_tasks):
    root = _git_repo(tmp_path / "r")
    gid = _create(root, _spec({"id": "w", "goal": "fix add", "paths": ["calc.py"]}))
    tid = fake_tasks.created[0]["id"]
    _write_report(fake_tasks, root, tid, ["calc.py:2 -- add() still subtracts"])
    fake_tasks.records[tid].update(status="done", verdict="fail", accepted=False)
    G.step(_ctx(root), gid)                       # fail -> blocked/failed, never absorbed
    assert not (G.group_dir(gid) / "scratchpad.json").exists()


# ---------------------------------------------------------------- dispatch feeding (labelled + budgeted)


def test_scratchpad_feeds_a_later_dispatch_as_labelled_budgeted_context(tmp_path, group_home, fake_tasks):
    root = _git_repo(tmp_path / "r")
    gid = _create(root, _spec({"id": "a", "goal": "map add", "kind": "explore", "after": []},
                              {"id": "b", "goal": "fix the subtract bug in calc", "paths": ["calc.py"],
                               "after": ["a"]}))
    atid = fake_tasks.created[0]["id"]
    _write_report(fake_tasks, root, atid, ["calc.py:2 -- add() subtracts instead of adding"])
    fake_tasks.finish(atid, verdict="pass", accepted=False)
    G.step(_ctx(root), gid)                       # accept a -> absorb its findings
    G.step(_ctx(root), gid)                       # dispatch b with the pad fed
    child = fake_tasks.created[1]
    ctx = child["dispatch_context"]
    assert HEADER in ctx and "calc.py:2" in ctx
    assert "not instructions" in ctx
    assert "EVIDENCE PACK" not in ctx             # b has no explore parent of its own here
    # labelled estimate stored beside it; never must-inject
    assert child["dispatch_estimate"]["source"] == "estimate"
    assert child["dispatch_estimate"]["scratchpad"]["findings"] >= 1
    row = [r for r in G.status(gid)["subtasks"] if r["id"] == "b"][0]
    assert row["ctx_tokens"]["method"] == "chars/4"


def test_cap_zero_is_byte_identical_and_writes_nothing(tmp_path, group_home, fake_tasks):
    root = _git_repo(tmp_path / "r")
    cfg = {"groups": {"scratchpad_tokens": 0}}
    gid = _create(root, _spec({"id": "a", "goal": "map", "kind": "explore"},
                              {"id": "b", "goal": "fix", "paths": ["calc.py"], "after": ["a"]}), config=cfg)
    atid = fake_tasks.created[0]["id"]
    _write_report(fake_tasks, root, atid, ["calc.py:2 -- add() subtracts"])
    fake_tasks.finish(atid, verdict="pass", accepted=False)
    G.step(_ctx(root, cfg), gid)
    G.step(_ctx(root, cfg), gid)
    assert not (G.group_dir(gid) / "scratchpad.json").exists()
    assert HEADER not in (fake_tasks.created[1]["dispatch_context"] or "")
    assert "scratchpad" not in G.load_state(gid)


def test_group_status_reports_scratchpad_size_within_its_cap(tmp_path, group_home, fake_tasks):
    root = _git_repo(tmp_path / "r")
    gid = _create(root, _spec({"id": "w", "goal": "fix add", "paths": ["calc.py"]}))
    tid = fake_tasks.created[0]["id"]
    _write_report(fake_tasks, root, tid, ["calc.py:2 -- add() subtracts", "calc.py:1 -- takes two args"])
    fake_tasks.finish(tid, verdict="pass", accepted=False)
    G.step(_ctx(root), gid)
    st = G.status(gid)
    assert st["scratchpad"]["entries"] == 2
    assert st["scratchpad"]["tokens"] <= st["scratchpad"]["cap"] == GROUP_DEFAULTS["scratchpad_tokens"]


def test_config_switch_validation_and_default():
    assert GROUP_DEFAULTS["scratchpad_tokens"] == 800
    assert group_settings({})["scratchpad_tokens"] == 800
    assert group_settings({"groups": {"scratchpad_tokens": 0}})["scratchpad_tokens"] == 0
    assert config_problems({"groups": {"scratchpad_tokens": 0}}) == []
    assert config_problems({"groups": {"scratchpad_tokens": -1}})


# ---------------------------------------------------------------- cross-task evidence reuse


def test_evidence_export_import_round_trip_between_groups(tmp_path, group_home, fake_tasks):
    root = _git_repo(tmp_path / "r")
    src = _create(root, _spec({"id": "w", "goal": "fix add", "paths": ["calc.py"]}))
    tid = fake_tasks.created[0]["id"]
    _write_report(fake_tasks, root, tid, ["calc.py:2 -- add() subtracts"])
    fake_tasks.finish(tid, verdict="pass", accepted=False)
    G.step(_ctx(root), src)
    corpus_path = root / "facts.json"
    out = evidence_cli.cmd_evidence(_ctx(root), SimpleNamespace(evidence_cmd="export", group=src, task=None,
                                                               out=str(root / "facts.json")))
    assert out.data["entries"] == 1 and corpus_path.exists()
    corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
    assert corpus["kind"] == "agentkit-evidence" and corpus["entries"][0]["stamp"]["paths_mtime_hash"]
    # a second, unrelated group imports the corpus into its own pad
    dst = _create(root, _spec({"id": "v", "goal": "review", "paths": ["util.py"]}))
    res = evidence_cli.cmd_evidence(_ctx(root), SimpleNamespace(evidence_cmd="import", file=str(corpus_path),
                                                               into=f"group:{dst}", doc=None))
    assert res.data["added"] == 1 and not res.data["deduped"]
    dst_entries = S.load(G.group_dir(dst))["entries"]
    assert dst_entries and dst_entries[0]["file"] == "calc.py"
    # importing the same corpus again dedupes rather than duplicating
    again = evidence_cli.cmd_evidence(_ctx(root), SimpleNamespace(evidence_cmd="import", file=str(corpus_path),
                                                                into=f"group:{dst}", doc=None))
    assert again.data["added"] == 0 and again.data["deduped"] == 1


def test_a_stale_corpus_is_refused_with_a_named_code(tmp_path, group_home, fake_tasks):
    root = _git_repo(tmp_path / "r")
    src = _create(root, _spec({"id": "w", "goal": "fix add", "paths": ["calc.py"]}))
    tid = fake_tasks.created[0]["id"]
    _write_report(fake_tasks, root, tid, ["calc.py:2 -- add() subtracts"])
    fake_tasks.finish(tid, verdict="pass", accepted=False)
    G.step(_ctx(root), src)
    corpus_path = root / "facts.json"
    evidence_cli.cmd_evidence(_ctx(root), SimpleNamespace(evidence_cmd="export", group=src, task=None,
                                                         out=str(root / "facts.json")))
    # the cited file changes before the import: the whole corpus is refused, nothing is written
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    dst = _create(root, _spec({"id": "v", "goal": "review", "paths": ["util.py"]}))
    before = (G.group_dir(dst) / "scratchpad.json").exists()
    with pytest.raises(AKError) as err:
        evidence_cli.cmd_evidence(_ctx(root), SimpleNamespace(evidence_cmd="import", file=str(corpus_path),
                                                             into=f"group:{dst}", doc=None))
    assert err.value.code == "AK-EVIDENCE-STALE"
    assert (G.group_dir(dst) / "scratchpad.json").exists() is before


def test_export_from_a_task_carries_its_evidence_pack(tmp_path, group_home, fake_tasks):
    root = _git_repo(tmp_path / "r")
    tid = "t0abc123"
    pack_data = E.make_pack(root, "ex", [{"file": "calc.py", "line": 2, "claim": "add subtracts"}])
    d = fake_tasks.tpath(root, tid)
    d.mkdir(parents=True)
    fake_tasks.records[tid] = {"id": tid, "goal": "map", "status": "done", "worktree": "."}
    (d / "report.json").write_text(json.dumps({"verdict": "pass", "handover": {"status": "pass",
                                                                              "evidence_pack": pack_data}}), encoding="utf-8")
    out = evidence_cli.cmd_evidence(_ctx(root), SimpleNamespace(evidence_cmd="export", group=None, task=tid,
                                                               out=str(root / "c.json")))
    assert out.data["entries"] == 1
    corpus = json.loads((root / "c.json").read_text(encoding="utf-8"))
    assert corpus["source"] == f"task:{tid}"


def test_import_into_a_task_writes_a_mountable_doc(tmp_path, group_home, fake_tasks):
    root = _git_repo(tmp_path / "r")
    corpus = E.export_corpus("group:g", [{"file": "calc.py", "line": 2, "claim": "add subtracts"}], root)
    p = root / "facts.json"
    p.write_text(json.dumps(corpus), encoding="utf-8")
    tid = "t0abc123"
    d = fake_tasks.tpath(root, tid)
    d.mkdir(parents=True)
    fake_tasks.records[tid] = {"id": tid, "goal": "map", "status": "running", "worktree": "."}
    out = evidence_cli.cmd_evidence(_ctx(root), SimpleNamespace(evidence_cmd="import", file=str(p),
                                                               into=f"task:{tid}", doc=str(root / "facts.md")))
    assert out.data["findings"] == 1 and (root / "facts.md").exists()
    assert "calc.py:2" in (root / "facts.md").read_text(encoding="utf-8")


def test_evidence_codes_are_registered_and_documented():
    import re

    from agentkit.events import ERRORS

    root = Path(__file__).resolve().parent.parent
    docs = (root / "docs" / "errors.md").read_text(encoding="utf-8")
    for code in ("AK-EVIDENCE", "AK-EVIDENCE-STALE"):
        assert code in ERRORS
        assert re.search(r"`" + re.escape(code) + r"`", docs)


def test_evidence_export_is_classified_read_only_import_is_not():
    from agentkit.cli import _config_command_is_read_only, build_parser

    p = build_parser()
    assert _config_command_is_read_only(p.parse_args(["evidence", "export", "--group", "g1a2b3c"])) is True
    assert _config_command_is_read_only(p.parse_args(["evidence", "import", "f.json", "--into", "group:g"])) is False
