# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP6 slice 4: readonly presets, `group check`, evidence routing and the explore trigger.

Offline everywhere: no model call, no worker process. Group dispatch runs against the slice 2/3
fake task executor (``tasks.create`` / ``tasks.load`` / ``tasks.decide`` swapped), so the
scheduler card is exercised for real while nothing is started. Every pure function (staleness,
the trigger, the schedule parity) is driven directly.

Acceptance is a sabotage control: run this file on the slice-3 tree and it must FAIL there.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit import dispatch as D
from agentkit import evidence as E
from agentkit import groups as G
from agentkit import isolation
from agentkit import pack
from agentkit import tasks
from agentkit.core import AKError, Ctx, dumps
from agentkit.tokens import estimate

ENV = {"available_mib": 6121, "host_cpus": 4.0, "limits": {"max_parallel": 2}}

SLICE4_CODES = ("AK-GROUP-PRESET", "AK-GROUP-REVIEW")


# ---------------------------------------------------------------- fixtures (mirror slice 2/3)


class _FakeTasks:
    """Stand-in for agentkit.tasks: creates ids, never starts a process, never calls a model."""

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

    def running(self, tid):
        self.records[tid].update(status="running")


@pytest.fixture
def fake_tasks(monkeypatch):
    fake = _FakeTasks()
    monkeypatch.setattr(tasks, "create", fake.create)
    monkeypatch.setattr(tasks, "load", fake.load)
    monkeypatch.setattr(tasks, "decide", fake.decide)
    monkeypatch.setattr(tasks, "tpath", fake.tpath)
    monkeypatch.setattr(tasks, "supervise_one", fake.supervise_one)
    return fake


@pytest.fixture
def group_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    (tmp_path / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    return tmp_path / "home"


def _ctx(tmp_path):
    return Ctx(root=tmp_path, cwd=tmp_path, config={})


def _spec(*subs, budget=None):
    out = {"title": "t", "subtasks": list(subs)}
    if budget is not None:
        out["budget"] = budget
    return out


def _sub(sid, *, goal=None, kind="write", paths=None, after=(), **extra):
    d = {"id": sid, "goal": goal or f"do {sid}", "kind": kind}
    if paths is None:
        paths = [f"src/{sid}"]
    if paths:
        d["paths"] = list(paths)
    if after:
        d["after"] = list(after)
    d.update(extra)
    return d


def _state(*subs, budget=None):
    definition, warnings = G.validate(_spec(*subs, budget=budget))
    subs_map, auto = G.auto_serialize(definition["subtasks"])
    return G.new_state("gabc123", definition, subs_map, auto, warnings)


def _rec(sid, **fields):
    base = {"id": sid, "status": "done", "verdict": "pass", "accepted": True, "tokens": 10}
    base.update(fields)
    return base


def _create(tmp_path, spec):
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return G.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="create", file=str(path),
                                                       allow_overlap=False)).data["id"]


def _clean_worktrees(fake, root, monkeypatch):
    """Give every fake task a worktree/base and report no diff, so a readonly accept is clean."""
    from agentkit import verify as V

    for tid, rec in fake.records.items():
        rec.setdefault("base", "HEAD")
    monkeypatch.setattr(V, "_git_changes", lambda *a, **k: {})


def _real_worktree(root: Path, tid: str) -> Path:
    """A genuine git worktree whose tracked file is modified (so a diff really exists)."""
    import subprocess

    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x", "PATH": "/usr/bin:/bin"}
    root.mkdir(parents=True, exist_ok=True)
    (root / "calc.py").write_text("x = 0\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True, env=env)
    wt = root / ".agentkit" / "worktrees" / tid
    subprocess.run(["git", "-C", str(root), "worktree", "add", "-q", "-b", f"agentkit/{tid}",
                    str(wt), "HEAD"], check=True)
    (wt / "calc.py").write_text("x = 1\n", encoding="utf-8")
    return wt


def _run_check(tmp_path, spec, **kw):
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return G.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="check", file=str(path),
                                                       allow_overlap=kw.get("allow_overlap", False))).data


# ================================================================ presets: schema + allocation


def test_explore_and_review_validate_as_presets_and_allocate_as_readonly():
    spec = _spec(_sub("w", paths=["calc.py"]),
                 _sub("ex", kind="explore", paths=[]),
                 {"id": "rv", "kind": "review", "after": ["w"], "paths": []})
    definition, warnings = G.validate(spec, G.group_settings({}))
    ex, rv, w = definition["subtasks"]["ex"], definition["subtasks"]["rv"], definition["subtasks"]["w"]
    assert ex["kind"] == "explore" and ex["family"] == "readonly" and ex["role"] == "explore"
    assert rv["kind"] == "review" and rv["family"] == "readonly" and rv["role"] == "review"
    assert w["family"] == "write"
    # a readonly preset needs no paths: no AK-GROUP-PATHS warning for either helper
    assert not [x for x in warnings if x["code"] == "AK-GROUP-PATHS" and x["subtask"] in ("ex", "rv")]
    # the readonly family is what the joint allocator sees: a review never takes a write slot
    assert G.readonly_flag(ex) and G.readonly_flag(rv) and not G.readonly_flag(w)


def test_readonly_family_numbers_are_the_readonly_envelope_not_the_write_one():
    """explore/review draw the readonly memory/CPU; a group of two helpers fits where one write does not."""
    state = _state(_sub("ex", kind="explore", paths=[]), _sub("res", kind="readonly", paths=[]))
    env = {"available_mib": 2500, "host_cpus": 8, "limits": {"max_parallel": 8}}
    d = G.next_actions(state, {}, env, G.group_settings({}))
    dispatched = [a["subtask"] for a in d["actions"] if a["action"] == "dispatch"]
    assert dispatched == ["ex", "res"]                      # two 768 MiB helpers fit 2500 MiB
    # the same budget cannot fit one write worker beside them: their slots consumed the pool
    assert d["slots"]["free_write"] * 2048 + d["slots"]["free_readonly"] * 768 <= 2500


def test_review_parent_must_be_a_write_subtask_named_error():
    with pytest.raises(AKError) as e:
        G.validate(_spec(_sub("ex", kind="explore", paths=[]),
                         _sub("rv", kind="review", after=["ex"], paths=[])))
    assert e.value.code == "AK-GROUP-REVIEW"
    assert "must be a write subtask" in e.value.what


def test_review_without_a_parent_is_a_named_error():
    with pytest.raises(AKError) as e:
        G.validate(_spec(_sub("rv", kind="review", paths=[])))
    assert e.value.code == "AK-GROUP-REVIEW" and "no parent" in e.value.what


def test_at_most_one_review_per_branch_by_same_parent_chain():
    ok, _ = G.validate(_spec(_sub("w", paths=["a"]), _sub("w2", paths=["b"]),
                             _sub("r1", kind="review", after=["w"], paths=[]),
                             _sub("r2", kind="review", after=["w2"], paths=[])))
    assert ok["subtasks"]["r1"]["after"] == ["w"] and ok["subtasks"]["r2"]["after"] == ["w2"]
    with pytest.raises(AKError) as e:
        G.validate(_spec(_sub("w", paths=["a"]),
                         _sub("r1", kind="review", after=["w"], paths=[]),
                         _sub("r2", kind="review", after=["w"], paths=[])))
    assert e.value.code == "AK-GROUP-REVIEW" and "second review" in e.value.what


def test_review_preset_goal_template_and_advisory_output_shape():
    definition, _ = G.validate(_spec(_sub("w", paths=["a"]),
                                     {"id": "rv", "kind": "review", "after": ["w"]}))
    sub = definition["subtasks"]["rv"]
    assert sub["output"].startswith("pre-screen verdict") and "never acceptance" in sub["output"]
    goal = G._goal_for(sub, Path("."))
    assert "advisory" in goal and "never accepts" in goal
    # a declared goal is never rewritten by the preset
    definition2, _ = G.validate(_spec(_sub("w", paths=["a"]),
                                      {"id": "rv", "kind": "review", "after": ["w"], "goal": "check the API"}))
    assert G._goal_for(definition2["subtasks"]["rv"], Path(".")) == "check the API"


def test_readonly_presets_get_no_allow_list_and_carry_an_honest_enforcement_record(
        tmp_path, group_home, fake_tasks):
    spec = _spec(_sub("w", paths=["calc.py"]),
                 _sub("ex", kind="explore", paths=[]),
                 {"id": "rv", "kind": "review", "after": ["w"], "paths": []})
    gid = _create(tmp_path, spec)
    write_rec = [rec for rec in fake_tasks.created if rec["goal"].startswith("do w")][0]
    assert write_rec["allow"] == ["calc.py"]
    assert all(rec["allow"] == [] for rec in fake_tasks.created if rec is not write_rec)
    state = G.load_state(gid)
    assert state["subtasks"]["ex"]["status"] == "running"
    assert state["subtasks"]["rv"]["status"] == "pending"        # waits for the accepted write parent
    for sid in ("ex",):
        rec = state["subtasks"][sid]["readonly"]
        assert rec["enforced"] is False                 # 0.3.0 has no process pin: never claim one
        assert rec["backstop"].startswith("a diff is refused at accept")
        assert rec["sandbox_mode"] in ("auto", "required", "policy", "off")
        assert rec["posture"] and rec["posture"][0] in ("read", "search")
    assert "readonly" not in state["subtasks"]["w"]


def test_readonly_diff_is_still_refused_for_explore_and_review(tmp_path, group_home, fake_tasks, monkeypatch):
    from agentkit import verify as V

    spec = _spec(_sub("w", paths=["calc.py"]), _sub("ex", kind="explore", paths=[]),
                 _sub("rv", kind="review", after=["w"], paths=[]), budget={"max_parallel": 3})
    gid = _create(tmp_path, spec)
    tids = [rec["id"] for rec in fake_tasks.created]
    for tid in tids:
        wt = tmp_path / ".agentkit" / "worktrees" / tid
        wt.mkdir(parents=True)
        fake_tasks.records[tid].update(worktree=str(wt.relative_to(tmp_path)), base="HEAD")
        fake_tasks.finish(tid, verdict="pass", accepted=False)
    monkeypatch.setattr(V, "_git_changes", lambda *a, **k: {"src/x.py": "M"})
    out = G.step(_ctx(tmp_path), gid)
    assert {"action": "readonly_violation", "subtask": "ex"} in out["actions"]
    assert not [d for d in fake_tasks.decided if d[0] in tids[1:]]   # no helper was accepted
    rows = {r["id"]: r for r in G.status(gid)["subtasks"]}
    assert rows["ex"]["status"] == "failed" and rows["ex"]["rule"] == "readonly_violation"
    # the review waits for its write parent and is not accepted yet
    assert rows["rv"]["status"] in ("pending", "blocked")
    # once its write parent is accepted it too is refused for changing files
    wid = fake_tasks.created[0]["id"]
    fake_tasks.records[wid].update(worktree="", base="HEAD")
    fake_tasks.finish(wid, verdict="pass", accepted=False)
    applied = []
    for _ in range(4):
        for tid in [r["task"] for r in G.status(gid)["subtasks"] if r["id"] == "rv" and r.get("task")]:
            wt = tmp_path / ".agentkit" / "worktrees" / tid
            wt.mkdir(parents=True, exist_ok=True)
            fake_tasks.records[tid].update(worktree=str(wt.relative_to(tmp_path)), base="HEAD")
            fake_tasks.finish(tid, verdict="pass", accepted=False)
        applied += G.step(_ctx(tmp_path), gid)["actions"]
    assert {"action": "readonly_violation", "subtask": "rv"} in applied


def test_readonly_flag_covers_the_whole_family_and_enforce_readonly_is_the_backstop():
    assert G.readonly_flag({"kind": "readonly"})
    assert G.readonly_flag({"kind": "explore"})
    assert G.readonly_flag({"kind": "review"})
    assert not G.readonly_flag({"kind": "write"})
    assert "post-hoc" in G.enforce_readonly.__doc__ or "post-hoc" in G.enforce_readonly.__doc__.lower()


# ================================================================ group check: dry run + parity


def _invalid_corpus():
    """Every named validator error the slice-2/4 schema can raise, one small definition each."""
    return {
        "not-object": "nope",
        "no-title": {"subtasks": [{"id": "a", "goal": "g"}]},
        "bad-kind": _spec({"id": "a", "goal": "g", "kind": "merge"}),
        "duplicate": _spec(_sub("a"), _sub("a")),
        "unknown-parent": _spec(_sub("a", after=["ghost"])),
        "cycle": _spec(_sub("a", after=["b"]), _sub("b", after=["a"])),
        "fanin": _spec(_sub("a"), _sub("b"), _sub("c", after=["a", "b"])),
        "size": _spec(*[_sub(f"s{i}") for i in range(9)]),
        "budget": _spec(_sub("a"), budget={"max_parallel": 0}),
        "too-few": _spec(),
        "review-no-parent": _spec(_sub("rv", kind="review")),
        "review-wrong-parent": _spec(_sub("ex", kind="explore", paths=[]),
                                     _sub("rv", kind="review", after=["ex"])),
        "review-twice": _spec(_sub("w", paths=["a"]),
                              _sub("r1", kind="review", after=["w"]),
                              _sub("r2", kind="review", after=["w"])),
    }


def test_group_check_reports_without_creating_state_or_dispatching(tmp_path, group_home, fake_tasks):
    spec = _spec(_sub("ex", kind="explore", paths=[]),
                 _sub("w", paths=["calc.py"], after=["ex"]),
                 _sub("rv", kind="review", after=["w"]))
    out = _run_check(tmp_path, spec)
    assert out["valid"] is True and out["title"] == "t"
    assert [s["id"] for s in out["subtasks"]] == ["ex", "w", "rv"]
    assert out["fit"]["now"] and isinstance(out["fit"]["queued"], list)
    # nothing on disk: no groups dir, no task dir, no event, and the executor never ran
    assert not G.groups_dir().exists()
    assert not (tmp_path / ".agentkit" / "tasks").exists()
    assert fake_tasks.created == [] and fake_tasks.decided == []


def test_group_check_and_create_raise_the_same_named_errors_on_the_invalid_corpus(tmp_path, group_home):
    for name, spec in _invalid_corpus().items():
        path = tmp_path / "group.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        check_code = create_code = None
        try:
            G.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="check", file=str(path),
                                                        allow_overlap=False))
        except AKError as e:
            check_code = e.code
        try:
            G.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="create", file=str(path),
                                                        allow_overlap=False))
        except AKError as e:
            create_code = e.code
        assert check_code is not None, f"{name}: check accepted an invalid definition"
        assert check_code == create_code, f"{name}: check={check_code} create={create_code}"
    # and no state leaked from the invalid corpus either
    assert not G.groups_dir().exists()


def test_group_check_reports_serialisation_explore_trigger_and_budget_shape(tmp_path, group_home):
    spec = _spec(_sub("a", paths=["src"]), _sub("b", paths=["src/x.py"]),
                 _sub("w3", paths=["a", "b", "c", "d"]))
    out = _run_check(tmp_path, spec)
    assert [e["reason"] for e in out["serialized"]] == ["paths-overlap"]
    assert out["serialized"][0]["before"] == "b" and out["serialized"][0]["after"] == "a"
    # the trigger inserts w3's explore parent (4 paths > limit 3); the two pinned writes do not.
    # Slice 5 performs the insertion, so `check` reports it as performed (`explore_inserted`).
    cands = {c["subtask"] for c in out["explore_inserted"]}
    assert "w3" in cands and "a" not in cands and "b" not in cands
    assert any(r["id"] == "explore-w3" and r.get("inserted") == "explore-trigger"
               for r in out["subtasks"])
    # a stale pack re-opens the trigger; a fresh one leaves it closed
    root = _git_repo(tmp_path / "g")
    fresh = E.make_pack(root, "ex", [{"file": "a.py", "line": 1, "claim": "c"}])
    assert G._check_explores(G.validate(_spec(_sub("x", paths=["a.py"])))[0]["subtasks"],
                             G.group_settings({}), {"x": fresh}) == []
    assert G._check_explores(G.validate(_spec(_sub("x", paths=["a.py"])))[0]["subtasks"],
                             G.group_settings({}), {"x": {**fresh, "stale": True}})[0]["why"] == \
        "the evidence pack is stale"
    assert out["budget"]["weights"]["write_worker_mib"] == 2048
    assert out["budget"]["envelope"]["max_parallel"] >= 1


def test_group_check_output_stays_under_1500_tokens(tmp_path, group_home):
    subs = [_sub(f"s{i}", paths=[f"p{i}"], checks=[f"pytest -q tests/test_{i}.py" * 3]) for i in range(7)]
    subs += [{"id": "rx", "kind": "review", "after": ["s0"], "goal": "screen the s0 branch"}]
    out = _run_check(tmp_path, _spec(*subs, budget={"max_parallel": 3}))
    size = len(dumps(out)) // 4
    assert size <= 1500, size


def test_group_check_via_the_real_cli_creates_nothing_and_fails_nonzero_on_invalid(tmp_path, group_home,
                                                                                   fake_tasks):
    from agentkit import cli

    spec = _spec(_sub("ex", kind="explore", paths=[]),
                 _sub("w", paths=["calc.py"], after=["ex"]))
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    env, code, _ = cli.run_cli(["group", "check", "--file", str(path)], cwd=tmp_path)
    assert code == 0 and env["ok"] and env["data"]["valid"] is True
    assert len(json.dumps(env["data"], ensure_ascii=False, separators=(",", ":"))) // 4 <= 1500
    assert not G.groups_dir().exists() and not (tmp_path / ".agentkit" / "tasks").exists()
    assert fake_tasks.created == []
    # an invalid definition exits non-zero with the SAME named code create raises
    path.write_text(json.dumps(_spec(_sub("w", paths=["a"]),
                                     _sub("r1", kind="review", after=["w"]),
                                     _sub("r2", kind="review", after=["w"]))), encoding="utf-8")
    bad, code2, _ = cli.run_cli(["group", "check", "--file", str(path)], cwd=tmp_path)
    assert code2 != 0 and not bad["ok"] and bad["error"]["code"] == "AK-GROUP-REVIEW"
    assert not G.groups_dir().exists()


def test_group_check_is_read_only_for_config_and_documented():
    from agentkit.cli import _config_command_is_read_only, build_parser
    from agentkit.events import ERRORS

    assert _config_command_is_read_only(build_parser().parse_args(["group", "check", "--file", "g.json"])) is True
    root = Path(__file__).resolve().parent.parent
    doc = (root / "docs" / "errors.md").read_text(encoding="utf-8")
    for code in SLICE4_CODES:
        assert code in ERRORS and f"`{code}`" in doc, code


# ================================================================ evidence pack: shape + staleness


def _git_repo(root: Path) -> Path:
    import subprocess

    root.mkdir(parents=True, exist_ok=True)
    (root / "a.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
           "PATH": "/usr/bin:/bin"}
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True, env=env)
    return root


def test_pack_shape_is_source_findings_stamp_and_labelled_estimate(tmp_path):
    root = _git_repo(tmp_path / "r")
    p = E.make_pack(root, "ex", [{"file": "a.py", "line": 2, "claim": "returns a - b"}])
    assert set(p) >= {"source", "findings", "stamp", "tokens"}
    assert p["source"] == "ex" and p["findings"] == [{"file": "a.py", "line": 2, "claim": "returns a - b"}]
    assert p["stamp"]["git_head_sha"] and p["stamp"]["paths_mtime_hash"]
    assert p["tokens"]["method"] == "chars/4" and p["tokens"]["estimate"] > 0
    assert not E.is_stale(p, root)[0]


def test_staleness_flips_when_a_cited_file_changes_and_is_stable_otherwise(tmp_path):
    root = _git_repo(tmp_path / "r")
    p = E.make_pack(root, "ex", [{"file": "a.py", "line": 2, "claim": "returns a - b"}])
    assert E.is_stale(p, root) == (False, "")
    # an unrelated file changing does NOT expire the pack
    (root / "other.py").write_text("x = 1\n")
    assert E.is_stale(p, root)[0] is False
    # a cited file changing does
    time.sleep(0.002)
    (root / "a.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    stale, why = E.is_stale(p, root)
    assert stale is True and why == "cited file changed"
    # a pack with no stamp cannot be verified: refused, not silently fresh
    nostamp = {**p}
    nostamp.pop("stamp")
    assert E.is_stale(nostamp, root) == (True, "no stamp")


def test_findings_are_normalised_and_invalid_rows_dropped_not_invented():
    rows = [{"file": "a.py", "line": 2, "claim": "sign bug"},
            {"path": "b.py", "start": "9", "why": "dead code"},
            "c.py:12 -- missing guard",
            {"file": "d.py", "claim": "no line"},
            {"file": "e.py", "line": 0, "claim": "bad line"},
            "garbage"]
    found, dropped = E.normalize_findings(rows)
    assert [f["file"] for f in found] == ["a.py", "b.py", "c.py"]
    assert dropped == 3
    assert E.normalize({"findings": []}) is None


# ================================================================ explore trigger truth table


def test_needs_explore_truth_table_all_four_branches():
    limit = 3
    # 1) no evidence + paths empty -> explore first
    assert E.needs_explore({"paths": []}, None, path_limit=limit) is True
    assert E.needs_explore({}, None, path_limit=limit) is True
    # 2) no evidence + more than the limit -> explore first; 1..limit pinned -> skip
    assert E.needs_explore({"paths": ["a", "b", "c", "d"]}, None, path_limit=limit) is True
    for n in (1, 2, 3):
        assert E.needs_explore({"paths": [f"p{i}" for i in range(n)]}, None, path_limit=limit) is False
    # 3) evidence present and fresh -> skip
    assert E.needs_explore({"paths": []}, {"findings": [{"file": "a.py", "line": 1, "claim": "x"}]},
                           stale=False, path_limit=limit) is False
    # 4) evidence present but stale -> explore again
    assert E.needs_explore({"paths": ["a"]}, {"findings": [{"file": "a.py", "line": 1, "claim": "x"}]},
                           stale=True, path_limit=limit) is True
    # the dict's own stale flag is honoured when the caller passes nothing
    assert E.needs_explore({}, {"findings": [1], "stale": True}, path_limit=limit) is True


def test_needs_explore_reads_the_configured_limit_not_a_hard_coded_one(monkeypatch):
    import agentkit.config as C

    assert E.needs_explore({"paths": ["a", "b", "c", "d"]}) is True
    monkeypatch.setattr(C, "group_settings", lambda cfg: {**C.GROUP_DEFAULTS, "explore_path_limit": 5})
    assert E.needs_explore({"paths": ["a", "b", "c", "d"]}) is False
    assert E.needs_explore({"paths": [f"p{i}" for i in range(6)]}) is True


# ================================================================ routing: fresh reaches, stale does not


def _seed_task(root: Path) -> Path:
    """The pack fixture's minimal repo, so pack.build can be driven for the child."""
    import sys

    sys.path.insert(0, str(Path(__file__).parent))
    from pack_seed import seed

    return seed(root)


def test_fresh_evidence_reaches_the_child_contextpack_and_stale_evidence_does_not(
        tmp_path, group_home, fake_tasks, monkeypatch):
    root = _seed_task(tmp_path / "p")
    (root / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    spec = _spec({"id": "ex", "kind": "explore", "goal": "map calc"},
                 {"id": "w", "goal": "fix add", "paths": ["calc.py"], "after": ["ex"]})
    path = root / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = Ctx(root=root, cwd=root, config={})
    gid = G.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    ex_tid = fake_tasks.created[0]["id"]
    pack_data = E.make_pack(root, "ex", [{"file": "calc.py", "line": 2, "claim": "add() returns a - b"}])
    rep = {"verdict": "pass", "handover": {"status": "pass", "changed_files": [], "commands_run": [],
                                           "checks": [], "dead_ends": [], "open_questions": [],
                                           "next_step": "", "evidence_pack": pack_data}}
    rp = fake_tasks.tpath(root, ex_tid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(rep), encoding="utf-8")
    fake_tasks.finish(ex_tid, verdict="pass", accepted=False)
    _clean_worktrees(fake_tasks, root, monkeypatch)

    # FRESH: the child's record carries the evidence section in its dispatch context
    G.step(ctx, gid)                       # accepts ex
    G.step(ctx, gid)                       # dispatches w with the routed pack
    child = fake_tasks.created[1]
    assert "EVIDENCE PACK" in child["dispatch_context"]
    assert "calc.py:2 -- add() returns a - b" in child["dispatch_context"]
    assert child["dispatch_estimate"]["evidence"] == ["ex"]
    state = G.load_state(gid)
    assert state["subtasks"]["w"]["evidence"]["routed"] == ["ex"]
    # and through the real pack builder it lands in the resume zone, never the brief
    task = {"id": "tchild", "goal": "fix add", "checks": [], "allow": ["calc.py"],
            "base": "HEAD", "dispatch_context": child["dispatch_context"]}
    p = pack.build(root, {}, dict(task), "codex", root, root / ".agentkit" / "tasks" / "tchild")
    assert "EVIDENCE PACK" in p.resume and "EVIDENCE PACK" not in p.brief
    assert "EVIDENCE PACK" not in json.dumps(p.manifest.get("must_inject") or {})

    # STALE: change the cited file, reroute a new group -> the pack is refused and recorded
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    spec2 = _spec({"id": "ex", "kind": "explore", "goal": "map calc"},
                  {"id": "w", "goal": "fix add", "paths": ["calc.py"], "after": ["ex"]})
    path.write_text(json.dumps(spec2), encoding="utf-8")
    gid2 = G.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    ex2 = fake_tasks.created[2]["id"]
    rp2 = fake_tasks.tpath(root, ex2) / "report.json"
    rp2.parent.mkdir(parents=True, exist_ok=True)
    rp2.write_text(json.dumps(rep), encoding="utf-8")
    fake_tasks.finish(ex2, verdict="pass", accepted=False)
    _clean_worktrees(fake_tasks, root, monkeypatch)
    G.step(ctx, gid2)
    G.step(ctx, gid2)
    child2 = fake_tasks.created[3]
    assert "EVIDENCE PACK" not in child2.get("dispatch_context", "")
    state2 = G.load_state(gid2)
    assert state2["subtasks"]["w"]["evidence"]["routed"] == []
    assert state2["subtasks"]["w"]["evidence"]["stale"] == ["ex"]


def test_must_inject_is_untouched_by_routed_evidence(tmp_path, group_home, fake_tasks, monkeypatch):
    root = _seed_task(tmp_path / "p")
    (root / ".agentkit" / "state").mkdir(parents=True, exist_ok=True)
    pack_data = E.make_pack(root, "ex", [{"file": "AGENTS.md", "line": 1, "claim": "rules live here"}])
    spec = _spec({"id": "ex", "kind": "explore", "goal": "map"},
                 {"id": "w", "goal": "fix add", "paths": ["calc.py"], "after": ["ex"]})
    path = root / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    ctx = Ctx(root=root, cwd=root, config={})
    gid = G.cmd_group(ctx, SimpleNamespace(group_cmd="create", file=str(path), allow_overlap=False)).data["id"]
    ex_tid = fake_tasks.created[0]["id"]
    rp = fake_tasks.tpath(root, ex_tid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps({"verdict": "pass", "handover": {
        "status": "pass", "changed_files": [], "commands_run": [], "checks": [], "dead_ends": [],
        "open_questions": [], "next_step": "", "evidence_pack": pack_data}}), encoding="utf-8")
    fake_tasks.finish(ex_tid, verdict="pass", accepted=False)
    _clean_worktrees(fake_tasks, root, monkeypatch)
    G.step(ctx, gid)
    G.step(ctx, gid)
    child = fake_tasks.created[1]
    task = {"id": "tchild", "goal": "fix add", "checks": [], "allow": ["calc.py"], "base": "HEAD",
            "dispatch_context": child["dispatch_context"]}
    base = pack.build(root, {}, dict(task), "codex", root, root / ".agentkit" / "tasks" / "tchild")
    plain = pack.build(root, {}, {k: v for k, v in task.items() if k != "dispatch_context"},
                       "codex", root, root / ".agentkit" / "tasks" / "tplain")
    assert base.manifest["must_inject"] == plain.manifest["must_inject"]


# ================================================================ the seam's evidence cap


def test_evidence_cap_truncates_and_records_dropped_items_and_the_hard_cap_still_wins(tmp_path):
    root = _git_repo(tmp_path / "r")
    findings = [{"file": "a.py", "line": 1, "claim": f"claim number {i} " + "x" * 40} for i in range(40)]
    p = E.make_pack(root, "ex", findings)
    pack_out = D.prepare_dispatch(D.context(evidence_packs=[p]), evidence_cap=80)
    assert estimate(pack_out["text"]) <= 80 + 5
    assert any(d.get("reason") == "evidence cap" for d in pack_out["dropped_items"])
    assert pack_out["evidence"] and pack_out["evidence"][0]["source"] == "ex"
    # a hard cap leaves room shared by handover and evidence; the remainder is named
    tight = D.prepare_dispatch(D.context(evidence_packs=[p], hard_token_cap=30), evidence_cap=600)
    assert any(d.get("reason") == "dispatch hard_token_cap left room" for d in tight["dropped_items"])
    # a zero evidence cap routes nothing and says so, without inventing a section
    zero = D.prepare_dispatch(D.context(evidence_packs=[p]), evidence_cap=0)
    assert zero["text"] == "" and zero["evidence"] == []


def test_no_evidence_keeps_the_seam_identity(tmp_path):
    root = _git_repo(tmp_path / "r")
    for text in ("", "RESUME PACK (state when the last session ended):\n- last outcome: paused"):
        p = D.prepare_dispatch(D.context(subtask_id="a", role="write"), text)
        assert p["text"] == text and p["evidence"] == []
    empty = E.make_pack(root, "ex", [])
    assert empty is None


def test_a_verified_explore_report_carries_its_pack_through_parse_transport():
    """The worker's fenced JSON is the only producer path; R.parse_transport reads just the two
    transport keys and nothing is inferred from prose."""
    from agentkit import report as R

    pack = {"source": "ex", "findings": [{"file": "a.py", "line": 1, "claim": "x"}],
            "stamp": {"git_head_sha": "abc", "paths_mtime_hash": "def"}}
    text = "Map done.\n```json\n" + json.dumps({"status": "pass", "evidence_pack": pack,
                                                 "findings": ["a.py:1 -- x"]}) + "\n```\n"
    got = R.parse_transport(text)
    assert got["evidence_pack"] == pack and got["findings"] == ["a.py:1 -- x"]
    assert R.parse_transport("no json here") == {}
    assert R.parse_transport("```json\n" + json.dumps({"other": 1}) + "\n```") == {}


# ================================================================ review pre-screen plumbing


def test_review_dispatches_with_the_parent_diff_and_records_an_advisory_verdict(
        tmp_path, group_home, fake_tasks):
    gid = _create(tmp_path, _spec({"id": "w", "goal": "fix add", "paths": ["calc.py"]},
                                  {"id": "rv", "kind": "review", "after": ["w"], "goal": "screen"}))
    tid = fake_tasks.created[0]["id"]
    wt = _real_worktree(tmp_path, tid)
    fake_tasks.records[tid].update(worktree=str(wt.relative_to(tmp_path)), base="HEAD")
    rep = {"verdict": "pass", "handover": {"status": "pass", "changed_files": ["calc.py"],
                                           "commands_run": [], "checks": [], "dead_ends": [],
                                           "open_questions": [], "next_step": "review the diff"}}
    rp = fake_tasks.tpath(tmp_path, tid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(rep), encoding="utf-8")
    (tmp_path / "diff").mkdir(exist_ok=True)
    fake_tasks.finish(tid, verdict="pass", accepted=False)
    G.step(_ctx(tmp_path), gid)              # accept w
    G.step(_ctx(tmp_path), gid)              # dispatch rv with the parent's handover
    review = fake_tasks.created[1]
    assert review["allow"] == []
    assert "PARENT SUBTASK REPORT" in review["dispatch_context"]
    assert "parent diff (pre-screen input)" in review["dispatch_context"]
    assert "x = 1" in review["dispatch_context"]         # the parent branch's change, verbatim
    stored = (G.group_dir(gid) / "diff" / "w.diff").read_text(encoding="utf-8")
    assert "diff --git" in stored and "+x = 1" in stored
    # the review's own outcome is advisory only: it is accepted through the ordinary gate, and
    # the recorded pre-screen never sets a verdict on the parent
    state = G.load_state(gid)
    assert state["subtasks"]["rv"]["role"] == "review"
    assert "prescreen" not in state["subtasks"]["w"]


def test_review_findings_are_recorded_as_advisory_never_acceptance(tmp_path, group_home, fake_tasks):
    gid = _create(tmp_path, _spec({"id": "w", "goal": "fix add", "paths": ["calc.py"]},
                                  {"id": "rv", "kind": "review", "after": ["w"], "goal": "screen"}))
    wtid = fake_tasks.created[0]["id"]
    fake_tasks.finish(wtid, verdict="pass", accepted=False)
    G.step(_ctx(tmp_path), gid)
    G.step(_ctx(tmp_path), gid)
    rvid = fake_tasks.created[1]["id"]
    rp = fake_tasks.tpath(tmp_path, rvid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps({"verdict": "needs_review", "handover": {
        "status": "needs_review", "changed_files": [], "commands_run": [], "checks": [],
        "dead_ends": [], "open_questions": [], "next_step": "",
        "findings": ["calc.py:2 -- add() still wrong"]}}), encoding="utf-8")
    fake_tasks.finish(rvid, verdict="needs_review", accepted=False)
    G.step(_ctx(tmp_path), gid)              # the review passes -> accept it at the gate
    G.step(_ctx(tmp_path), gid)
    state = G.load_state(gid)
    pre = state["subtasks"]["rv"].get("prescreen")
    assert pre and pre["advisory"] is True and pre["findings"] == ["calc.py:2 -- add() still wrong"]
    # the parent's own status is not changed by the advisory findings
    assert state["subtasks"]["w"]["status"] == "accepted"
    row = [r for r in G.status(gid)["subtasks"] if r["id"] == "rv"][0]
    assert row["prescreen"]["advisory"] if isinstance(row["prescreen"], dict) and "advisory" in row["prescreen"] \
        else row["prescreen"]["findings"] == 1
