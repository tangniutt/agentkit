# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP6 slice 3: the dispatch seam, handover resumes, plan export and estimate reconciliation.

Offline everywhere: no model call, no worker process. Group dispatch runs against the slice 2
fake task executor; plan export is pure data. The byte-identity test compares the pack output of
this checkout with the frozen output shape of the pre-slice tree (the seed fixtures in
``tests/fixtures``).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit import dispatch as D
from agentkit import groups as G
from agentkit import pack, plans, report as R, resumepack, tasks
from agentkit.core import AKError, Ctx
from agentkit.tokens import estimate

sys.path.insert(0, str(Path(__file__).parent))
from pack_seed import TASK as SEED_TASK, seed  # noqa: E402



def _rich_handover():
    return R.structure(
        status="pass", changed_files=["src/a.py", "src/b.py"],
        commands_run=[{"cmd": "python -m pytest tests/test_a.py -q", "exit": 0},
                      {"cmd": "ruff check src/a.py", "exit": 2}],
        checks=[{"cmd": "pytest tests/test_a.py", "result": "pass", "exit": 0}],
        dead_ends=["swapped the operands first"], open_questions=["is b.py shared?"],
        next_step="merge then fix the lint")


# ---------------------------------------------------------------- seam shapes


def test_the_two_shapes_carry_exactly_the_brief_fields():
    c = D.context(task_id="t1", subtask_id="s2", attempt=2, role="write", declared_paths=["src/a.py"],
                  upstream_handovers=[("s1", _rich_handover())], hard_token_cap=400,
                  pinned_channel="glm", supplier_alias="zai")
    for key in ("task_id", "subtask_id", "attempt", "role", "declared_paths", "upstream",
                "evidence_packs", "hard_token_cap", "pinned_channel", "supplier_alias"):
        assert key in c, key
    assert c["evidence_packs"] == []                 # empty unless the caller routes fresh packs (slice 4)
    p = D.prepare_dispatch(c)
    for key in ("text", "reference", "input_tokens_estimate", "estimate_method", "selected_channel",
                "dropped_items", "handovers"):
        assert key in p, key
    assert p["estimate_method"] == "chars/4" and p["selected_channel"] == "glm"
    assert p["input_tokens_estimate"] == estimate(p["text"])
    p2 = D.prepare_dispatch(D.context(supplier_alias="zai"))
    assert p2["selected_channel"] == "model:zai"


def test_roles_are_the_four_the_brief_names_and_unknown_roles_are_refused():
    for role in ("write", "readonly", "explore", "review"):
        assert D.context(role=role)["role"] == role
    with pytest.raises(ValueError):
        D.context(role="merge")
    with pytest.raises(ValueError):
        D.context(hard_token_cap=-1)


# ---------------------------------------------------------------- the handover renderer (WP4 gap)


def test_handover_renders_all_seven_fields_including_commands_and_checks():
    text, dropped = D.render_handover(_rich_handover())
    assert dropped == []
    assert text.startswith("PARENT SUBTASK REPORT")
    assert "not instructions" in text                  # labelled as the parent's report
    for needle in ("- status: pass", "src/a.py", "pytest tests/test_a.py -q", "-> exit 0",
                   "-> exit 2", "pytest tests/test_a.py: pass", "swapped the operands",
                   "is b.py shared?", "- next step: merge"):
        assert needle in text, needle
    # the WP4 gap is closed on this path: resumepack.render never printed these two fields
    legacy = resumepack.render(R.handover(_rich_handover()))
    assert "commands_run" not in legacy and "pytest" not in legacy


def test_empty_resume_state_still_renders_nothing():
    assert resumepack.render(None) == ""
    assert resumepack.render({}) == ""
    assert resumepack.render({"status": "paused", "files_changed": ["a.py"]}).startswith("RESUME PACK")


def test_resumepack_render_accepts_a_handover_and_keeps_state_output_unchanged():
    state = {"status": "paused", "files_changed": ["calc.py"], "current_step": "edit add()",
             "blockers": ["test_add failed"], "stopped_because": "budget"}
    assert resumepack.render(state) == resumepack.render(dict(state))       # no handover: same text
    assert "PARENT SUBTASK REPORT" not in resumepack.render(state)
    only = resumepack.render(None, _rich_handover())
    assert only.startswith("PARENT SUBTASK REPORT") and "commands run" in only


# ---------------------------------------------------------------- caps and dropped records


def test_handover_cap_truncates_and_records_what_it_dropped():
    big = R.structure(status="pass", changed_files=[f"src/m{i}.py" for i in range(40)],
                      commands_run=[{"cmd": f"pytest tests/t{i}.py -q", "exit": 0} for i in range(30)],
                      checks=[{"cmd": "pytest", "result": "pass"} for _ in range(10)],
                      next_step="m" * 300)
    text, dropped = D.render_handover(big, max_tokens=120)
    assert estimate(text) <= 120
    assert dropped and all(d["reason"] == "handover cap" for d in dropped)
    cut = {d["item"] for d in dropped}
    assert {"commands_run", "changed_files"} <= cut
    # floor: still the header + status, never an invented detail
    floor, floor_dropped = D.render_handover(big, max_tokens=1)
    assert "PARENT SUBTASK REPORT" in floor and "- status: pass" in floor
    assert any(d.get("item") == "details" for d in floor_dropped)


def test_the_dispatch_hard_cap_also_limits_the_handover_section():
    p = D.prepare_dispatch(D.context(upstream_handovers=[("a", _rich_handover())], hard_token_cap=40),
                           "existing resume text " * 20)
    assert estimate(p["text"]) <= 40 + estimate("existing resume text " * 20)
    assert any(d.get("reason") == "dispatch hard_token_cap left room" for d in p["dropped_items"])


def test_a_required_field_the_cap_removed_is_reported_not_silently_lost():
    big = R.structure(status="pass", commands_run=[{"cmd": f"c{i}", "exit": 0} for i in range(200)])
    p = D.prepare_dispatch(D.context(upstream_handovers=[("a", big)], required=("commands_run", "checks")),
                           handover_cap=50)
    reasons = {(d.get("item"), d.get("reason")) for d in p["dropped_items"]}
    assert ("commands_run", "required field truncated by the cap") in reasons
    assert ("checks", "required field not in upstream") in reasons


# ---------------------------------------------------------------- no-handover identity


def test_no_handover_prepare_is_the_identity_on_the_context_text():
    for text in ("", "RESUME PACK (state when the last session ended):\n- last outcome: paused",
                 "diff --git a/x b/x\n+1"):
        p = D.prepare_dispatch(D.context(subtask_id="a", role="write"), text)
        assert p["text"] == text
        assert p["dropped_items"] == [] and p["handovers"] == []


def test_the_pack_output_shape_is_unchanged_without_a_seam_context(tmp_path):
    """The slice must not move a byte of the existing pack: same seed, same zones, same tokens.

    The 0.2.9 byte-for-byte snapshot is the pack suite's own pin; here the enabled pack's shape
    and per-zone token counts are pinned to what the pre-slice tree produces for this seed."""
    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    p = pack.build(root, {}, dict(SEED_TASK), "codex", root, d)
    # the enabled pack shape this slice must leave alone, captured from the pre-slice tree
    # The old snapshot pinned an unscored style entry as full L2, which is exactly the
    # default-allow floor defect: it outranked entries the floor refused. It now goes to the
    # L0 index path, so the zone pays for an index pointer instead of a full body.
    assert p.manifest["tokens"]["by_zone"] == {"project": 75, "memory": 57}
    assert p.manifest["tokens"]["total"] == 143 and p.manifest["tokens"]["legacy_brief"] == 116
    assert "index:style" in {k["id"] for k in p.manifest["kept"]}
    assert p.manifest["floor_decisions"]["memory"]["style"] == "unscored"
    assert p.manifest["kept"] and "dispatch" not in json.dumps(p.manifest)
    assert p.brief.startswith("=== PROJECT RULES ===") and "PROJECT MEMORY" in p.brief
    assert "dispatch_context" not in p.manifest.get("resume", {})
    # and the seam's identity branch leaves a normal resume text byte-identical
    base = "RESUME PACK (state when the last session ended):\n- last outcome: paused"
    assert D.prepare_dispatch(D.context(), base)["text"] == base


# ---------------------------------------------------------------- group child carries the parent


class _FakeTasks:
    """Same shape as the slice 2 test double: creates ids, never starts a process."""

    def __init__(self):
        self.created = []
        self.decided = []
        self.records = {}
        self._n = 0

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


def _spec(*subs):
    return {"title": "t", "subtasks": list(subs)}


def _ctx(tmp_path):
    return Ctx(root=tmp_path, cwd=tmp_path, config={})


def _create(tmp_path, spec):
    path = tmp_path / "group.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return G.cmd_group(_ctx(tmp_path), SimpleNamespace(group_cmd="create", file=str(path),
                                                       allow_overlap=False)).data["id"]


def test_group_child_pack_carries_the_parent_commands_and_checks(tmp_path, group_home, fake_tasks):
    gid = _create(tmp_path, _spec({"id": "a", "goal": "fix add", "paths": ["src/a"]},
                                  {"id": "b", "goal": "fix sub", "paths": ["src/b"], "after": ["a"]}))
    tid = fake_tasks.created[0]["id"]
    rep = {"verdict": "pass", "handover": _rich_handover()}
    rp = fake_tasks.tpath(tmp_path, tid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(rep), encoding="utf-8")
    fake_tasks.finish(tid, verdict="pass", accepted=False)
    G.step(_ctx(tmp_path), gid)                      # accepts a
    G.step(_ctx(tmp_path), gid)                      # dispatches b with the accepted handover
    child = fake_tasks.created[1]
    # the goal stays the goal; the parent report is context on the record
    assert child["goal"] == "fix sub"
    assert "PARENT SUBTASK REPORT" not in child["goal"]
    ctx_text = child["dispatch_context"]
    assert "python -m pytest tests/test_a.py -q -> exit 0" in ctx_text
    assert "ruff check src/a.py -> exit 2" in ctx_text
    assert "pytest tests/test_a.py: pass" in ctx_text
    assert "- status: pass" in ctx_text and "swapped the operands" in ctx_text
    # the labelled estimate is stored beside it, estimate != measurement
    est = child["dispatch_estimate"]
    assert est["source"] == "estimate" and est["method"] == "chars/4"
    assert est["input_tokens"] == estimate(ctx_text)
    # the group's own record says which parent and how big, and the dropped list is clean
    state = G.load_state(gid)
    assert state["subtasks"]["b"]["dispatch"]["handovers"] == ["a"]
    # status shows the estimate labelled as one (and drops it first when shrinking)
    row = G.status(gid)["subtasks"][1]
    assert row["ctx_tokens"] == {"estimate": estimate(ctx_text), "method": "chars/4"}
    events = [json.loads(x) for x in (G.group_dir(gid) / "events.jsonl").read_text().splitlines()]
    dispatched = [e for e in events if e.get("event") == "dispatched" and e.get("subtask") == "b"]
    assert dispatched and dispatched[0]["handover"] == "a" and dispatched[0]["context_tokens"] > 0


def test_the_task_pack_puts_the_parent_report_in_the_resume_zone_not_must_inject(tmp_path, monkeypatch):
    """End to end through pack.build with the record the group wrote: resume zone only.

    The child is FRESH (``resumes`` is not set): the seam text must still reach the resume zone."""
    root = seed(tmp_path / "p")
    d = root / ".agentkit" / "tasks" / "tsnap"
    d.mkdir(parents=True)
    task = dict(SEED_TASK)
    task.update({"dispatch_context": D.prepare_dispatch(
        D.context(upstream_handovers=[("a", _rich_handover())]))["text"]})
    assert not task.get("resumes")
    p = pack.build(root, {}, task, "builtin", root, d)
    assert "PARENT SUBTASK REPORT" in p.resume
    assert "PARENT SUBTASK REPORT" in p.resume
    assert "python -m pytest tests/test_a.py -q -> exit 0" in p.resume
    assert "PARENT SUBTASK REPORT" not in p.brief
    assert p.manifest["resume"]["dispatch_context"] == estimate(task["dispatch_context"])
    # must-inject roll-up is untouched: no seam item can ever be marked must
    assert "dispatch" not in json.dumps(p.manifest["must_inject"])
    # the budgeted resume zone still truncates when the whole text is too big
    small = pack.build(root, {"pack": {"resume_tokens": 30}}, task, "builtin", root, d)
    assert small.manifest["resume"].get("truncated")
    # a resumed task gets both: its own resume pack first, then the seam text
    resumed = {**task, "resumes": 1, "resume_state": {"status": "paused", "files_changed": ["calc.py"]}}
    pr = pack.build(root, {}, resumed, "builtin", root, d)
    assert pr.resume.index("RESUME PACK") < pr.resume.index("PARENT SUBTASK REPORT")
    # [pack] enabled=false (the 0.2.9 legacy assembly) also carries it; with no seam text that
    # assembly is the byte-for-byte snapshot the pack suite pins
    legacy = pack.build(root, {"pack": {"enabled": False}}, task, "codex", root, d)
    assert legacy.resume == task["dispatch_context"]
    plain = pack.build(root, {"pack": {"enabled": False}}, dict(SEED_TASK), "codex", root, d)
    assert plain.resume is None


def test_group_without_a_parent_handover_changes_nothing(tmp_path, group_home, fake_tasks):
    # a pathless write gets an inserted explore parent (slice 5), so the WRITE is dispatched in
    # a later round; the point here is that nothing is routed to it when it has no handover.
    gid = _create(tmp_path, _spec({"id": "a", "goal": "only",
                                   "paths": ["src/a.py"]}))
    child = fake_tasks.created[0]
    assert "dispatch_context" not in child and child["goal"] == "only"
    assert G.status(gid)["subtasks"][0]["task"] == child["id"]


# ---------------------------------------------------------------- estimate reconciliation


def test_reconcile_records_both_sides_and_never_backfills_a_measurement():
    est = D.estimate_record({"input_tokens_estimate": 50, "estimate_method": "chars/4"}, task_id="t1")
    measured = {"source": "gateway", "prompt_tokens": 200, "completion_tokens": 30, "requests": 2}
    out = D.reconcile(est, measured)
    assert out["estimate"] == {**est, "source": "estimate", "method": "chars/4"}
    assert out["measured"]["source"] == "gateway" and out["measured"]["input_tokens"] == 200
    assert out["delta_input_tokens"] == 150 and out["delta_ratio"] == 4.0
    # unmeasured stays unmeasured with its own reason; no number is invented on the measured side
    un = D.reconcile(est, {"source": "unmeasured", "reason": "gateway database not found"})
    assert un["measured"] == {"source": "unmeasured", "reason": "gateway database not found"}
    assert "delta_input_tokens" not in un
    missing = D.reconcile(est, None)
    assert missing["measured"]["source"] == "unmeasured" and missing["estimate"]["input_tokens"] == 50


def test_verify_writes_the_reconciliation_beside_the_gateway_numbers(repo, monkeypatch, tmp_path):
    """The report carries both labels; a disabled/absent ledger leaves measured=unmeasured."""
    sys.path.insert(0, str(Path(__file__).parent))
    from test_usage import _repo, _task, _usage_cfg, gateway_db, MODEL

    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    now = int(time.time())
    db = gateway_db(tmp_path / "gw.db", [(now - 100, "gw-t", MODEL, 300, 20, 1, None)])
    base = _repo(repo, _usage_cfg(db))
    est = {"task": "t0a1b2c", "source": "estimate", "method": "chars/4", "input_tokens": 100,
           "handovers": ["a"], "dropped": 0}
    tid, _wt, d = _task(repo, base, usage_token="gw-t", dispatch_estimate=est)
    rep = tasks.verify_task(repo, tid)
    assert rep["usage"]["source"] == "gateway" and rep["usage"]["prompt_tokens"] == 300
    assert rep["usage_estimate"]["measured"]["input_tokens"] == 300
    assert rep["usage_estimate"]["estimate"]["source"] == "estimate"
    assert rep["usage_estimate"]["delta_input_tokens"] == 200
    stored = json.loads((d / "report.json").read_text(encoding="utf-8"))
    assert stored["usage_estimate"] == rep["usage_estimate"]


def test_verify_without_a_gateway_ledger_keeps_unmeasured_unmeasured(repo, monkeypatch, tmp_path):
    sys.path.insert(0, str(Path(__file__).parent))
    from test_usage import _repo, _task, _usage_cfg

    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    base = _repo(repo, _usage_cfg(tmp_path / "missing.db"))
    est = {"source": "estimate", "method": "chars/4", "input_tokens": 100}
    tid, _wt, _d = _task(repo, base, usage_token="gw-t", dispatch_estimate=est)
    out = tasks.verify_task(repo, tid)["usage_estimate"]
    assert out["measured"]["source"] == "unmeasured" and "not found" in out["measured"]["reason"]
    assert out["estimate"]["input_tokens"] == 100


def test_create_refuses_unknown_extension_fields(tmp_path):
    ctx = Ctx(root=tmp_path, cwd=tmp_path, config={})
    with pytest.raises(AKError) as e:
        tasks.create(ctx, SimpleNamespace(), nonsense=1)
    assert e.value.code == "AK-USAGE"


# ---------------------------------------------------------------- plan export


def _plan(tmp_path, title="fix calc"):
    ctx = _ctx(tmp_path)
    pid = plans.create(ctx, title, "calc has two sign bugs")["id"]
    plans.add_slice(ctx, pid, "map the bugs", "survey")
    plans.add_slice(ctx, pid, "fix add", "build", ["calc.py:2"], ["calc.py"], ["pytest tests/test_add.py"],
                    ["keep the API"])
    plans.add_slice(ctx, pid, "all green", "integration", [], [], ["pytest tests"])
    return ctx, plans.load(ctx, pid)


def test_plan_export_is_a_serial_chain_that_validates(tmp_path):
    ctx, plan = _plan(tmp_path)
    out = plans.export_group(plan)
    assert [s["id"] for s in out["subtasks"]] == ["s1", "s2", "s3"]
    assert [s.get("after") for s in out["subtasks"]] == [None, ["s1"], ["s2"]]
    assert all(s["kind"] == "write" for s in out["subtasks"])
    assert out["subtasks"][1]["paths"] == ["calc.py"] and out["subtasks"][1]["checks"] == ["pytest tests/test_add.py"]
    assert "keep the API" in out["subtasks"][1]["goal"] and "calc.py:2" in out["subtasks"][1]["goal"]
    assert "EVIDENCE.md" in out["subtasks"][0]["goal"]
    # warnings name the paths gap once per subtask (survey slices are called out)
    assert sum("declares no paths" in w for w in out["_warnings"]) == 2
    assert any("(survey slice)" in w for w in out["_warnings"])
    # round-trip: exactly what group create accepts
    definition, warnings = G.validate({k: v for k, v in out.items() if k != "_warnings"})
    assert list(definition["subtasks"]) == ["s1", "s2", "s3"]
    assert definition["subtasks"]["s3"]["after"] == ["s2"]
    assert all(w["code"] == "AK-GROUP-PATHS" for w in warnings)     # s1/s3 declare no paths


def test_plan_export_is_export_only_and_wired_into_the_cli(tmp_path, monkeypatch):
    ctx, plan = _plan(tmp_path)
    monkeypatch.setenv("AGENTKIT_HOME", str(tmp_path / "home"))
    (tmp_path / ".agentkit").mkdir(exist_ok=True)
    from agentkit import cli

    out = tmp_path / "group.json"
    env, code, _ = cli.run_cli(["plan", "export-group", plan["id"], "--out", str(out)], cwd=tmp_path)
    assert code == 0 and env["ok"], env
    assert env["data"]["created"] is False and env["data"]["subtasks"] == 3
    spec = json.loads(out.read_text(encoding="utf-8"))
    G.validate(spec)                                        # the written file round-trips
    assert not G.list_groups()                              # export only: nothing was created
    assert not (tmp_path / ".agentkit" / "tasks").exists()
    # without --out the definition comes back inline, same chain
    printed, code3, _ = cli.run_cli(["plan", "export-group", plan["id"]], cwd=tmp_path)
    assert code3 == 0 and printed["data"]["group"]["subtasks"][-1]["after"] == ["s2"]


def test_plan_export_with_no_slices_is_a_named_error(tmp_path):
    ctx = Ctx(root=tmp_path, cwd=tmp_path, config={})
    pid = plans.create(ctx, "empty")["id"]
    with pytest.raises(AKError) as e:
        plans.export_group(plans.load(ctx, pid))
    assert e.value.code == "AK-PLAN"


def test_plan_measure_goes_through_the_same_seam(tmp_path):
    ctx, plan = _plan(tmp_path)
    (tmp_path / ".agentkit").mkdir(exist_ok=True)
    m = plans.measure(ctx, plan, plan["slices"][1])
    assert m["tokens"] > 0 and "lint" not in m
    assert m["context_tokens"] == estimate(pack.build(
        ctx.root, ctx.config, {"id": "t000000", "goal": plans.slice_goal(plan, plan["slices"][1]),
                               "checks": plan["slices"][1]["checks"],
                               "allow": plan["slices"][1]["boundaries"],
                               "memory_pack": plans._slice_memory(ctx, plan["slices"][1])},
        "builtin", ctx.root, ctx.state("plans", "measure")).brief)


def test_plan_dispatch_calls_the_same_seam_and_carries_the_accepted_slice(tmp_path, monkeypatch, fake_tasks):
    """Plan dispatch goes through prepare_dispatch too; an accepted previous slice's full report
    (commands_run/checks included) rides the next slice's task record."""
    ctx, plan = _plan(tmp_path)
    (tmp_path / ".agentkit").mkdir(exist_ok=True)
    first = plans._dispatch(ctx, plan, plan["slices"][0], SimpleNamespace())
    assert "dispatch_context" not in fake_tasks.created[0]          # nothing accepted yet
    tid = first["id"]
    rep = {"verdict": "pass", "handover": _rich_handover()}
    rp = fake_tasks.tpath(tmp_path, tid) / "report.json"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps(rep), encoding="utf-8")
    plan["slices"][0].update(status="accepted", task_ids=[tid])
    plans._dispatch(ctx, plan, plan["slices"][1], SimpleNamespace())
    child = fake_tasks.created[1]
    assert "python -m pytest tests/test_a.py -q -> exit 0" in child["dispatch_context"]
    assert "pytest tests/test_a.py: pass" in child["dispatch_context"]
    assert child["dispatch_estimate"]["method"] == "chars/4"
    assert plan["slices"][1]["handover_from"] == "slice-1"


def test_export_group_command_is_read_only_for_config():
    from agentkit.cli import _config_command_is_read_only, build_parser

    assert _config_command_is_read_only(build_parser().parse_args(["plan", "export-group", "p1a2b3c"])) is True
    assert _config_command_is_read_only(build_parser().parse_args(["plan", "run", "p1a2b3c"])) is False


def test_dispatch_module_is_registered_for_release():
    from agentkit import release

    assert "dispatch.py" in release._REQUIRED_MODULES
