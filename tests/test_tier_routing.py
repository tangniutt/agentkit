# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 1: five-tier routing (Direct/Investigate/Clarify/Plan/Design), record-only
telemetry on task create behind [routing] enabled (default off), and compute-matched benchmark
arms resolved only by the official evaluator."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from agentkit import tiers as TR
from agentkit.cli import build_parser
from agentkit.config import config_problems
from eval import swebench_lite_bench as B

sys.path.insert(0, str(Path(__file__).resolve().parent))
# The record is written at create; no process jail is needed to observe it.
POLICY = '[sandbox]\nmode = "policy"\n'
POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="dispatch mode requires Linux")


# ---------------------------------------------------------------- router rules

@pytest.mark.parametrize("brief,tier,rule", [
    ("", "clarify", "R1"),
    ("make it better", "clarify", "R1"),
    ("maybe add something like caching to the app", "clarify", "R1"),
    ("看看能不能让它快一点，或者换个办法", "clarify", "R1"),
    ("Redesign the plugin architecture so backends are loaded lazily", "design", "R2"),
    ("给任务系统设计一个新的调度方案，支持优先级", "design", "R2"),
    ("Migrate all config loading from json to toml in the project", "plan", "R3"),
    ("Do these:\n1. add flag\n2. wire it\n3. document it", "plan", "R3"),
    ("Touch a/x.py b/y.py c/z.py d/w.py to rename the helper", "plan", "R3"),
    ("Investigate why test_pack fails intermittently on CI", "investigate", "R4"),
    ("排查 worker 偶发卡住的问题，定位根因", "investigate", "R4"),
    ("Fix the off-by-one in agentkit/tiers.py where the count is wrong", "direct", "R5"),
    ("Rename merge_config_value to merge_value everywhere it is used", "direct", "R5"),
    ("The login page shows the wrong error message after a timeout", "investigate", "R6"),
])
def test_rules_table(brief, tier, rule):
    r = TR.route(brief)
    assert (r["tier"], r["rule"]) == (tier, rule), r
    assert r["tier"] in TR.TIERS and r["reason"] and r["rules_version"] == TR.RULES_VERSION


def test_route_is_deterministic_and_vague_anchor_is_not_clarify():
    brief = "Fix the null check in src/app.py, not sure about the edge case"
    assert TR.route(brief) == TR.route(brief)
    assert TR.route(brief)["tier"] == "direct"  # a concrete anchor beats a vagueness marker
    assert TR.route("Fix typo in the docs, e.g. the README wording is off")["signals"]["paths"] == 0


def test_record_is_local_telemetry_without_tokens():
    rec = TR.record("Fix the off-by-one in agentkit/tiers.py")
    assert rec == {"tier": "direct", "rule": "R5", "reason": rec["reason"], "rules_version": 1,
                   "model_call": False}
    assert "tokens" not in rec  # never an estimated 0


def test_routing_flag_default_off_and_validated():
    assert TR.routing_enabled({}) is False
    assert TR.routing_enabled({"routing": {"profiles": {}}}) is False
    assert TR.routing_enabled({"routing": {"enabled": True}}) is True
    assert config_problems({"routing": {"enabled": "yes"}})
    assert not config_problems({"routing": {"enabled": False}})


def test_cli_route_command(tmp_path):
    import subprocess

    args = build_parser().parse_args(["route", "fix", "a.py"])
    assert args.brief == ["fix", "a.py"]
    p = subprocess.run([sys.executable, "-m", "agentkit", "route",
                        "Investigate why the cache misses on every second request"],
                       cwd=str(tmp_path), capture_output=True, text=True, encoding="utf-8", timeout=60,
                       env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)})
    env = json.loads(p.stdout)
    assert env["ok"] and env["data"]["tier"] == "investigate"
    assert env["data"]["recorded_on_create"] is False


# ---------------------------------------------------------------- task create telemetry

@POSIX_ONLY
def test_task_create_records_nothing_when_off(repo, ak, fake):
    from test_m2_tasks import project, tjson

    project(repo, ak, fake, cfg=POLICY)
    r = ak("task", "create", "fix add in calc.py", "--check", "true")
    assert r["ok"], r
    assert "route" not in r["data"]
    assert "route" not in tjson(repo, r["data"]["id"])
    log = repo / ".agentkit" / "logs" / f"events-{r['data']['id']}.jsonl"
    assert '"route"' not in log.read_text(encoding="utf-8")


@POSIX_ONLY
def test_task_create_records_tier_and_event_when_on(repo, ak, fake):
    from test_m2_tasks import project, tjson

    project(repo, ak, fake, cfg=POLICY + "[routing]\nenabled = true\n")
    r = ak("task", "create", "fix add in calc.py", "--check", "true")
    assert r["ok"], r
    tid = r["data"]["id"]
    assert r["data"]["route"] == "direct"
    assert tjson(repo, tid)["route"] == TR.record("fix add in calc.py")
    events = [json.loads(x) for x in
              (repo / ".agentkit" / "logs" / f"events-{tid}.jsonl").read_text().splitlines()]
    route = [e for e in events if e["event"] == "route"]
    assert len(route) == 1 and route[0]["tier"] == "direct" and route[0]["model_call"] is False
    assert route[0]["component"] == "router"


# ---------------------------------------------------------------- status view

def test_compact_status_reports_route_tier_only():
    from agentkit.tasks import compact_status

    root = Path(".")
    t = {"id": "T-1", "status": "done", "tokens": 0,
         "route": {"tier": "direct", "rule": "R5"}}
    assert compact_status(root, t)["route"] == "direct"
    assert "route" not in compact_status(root, {"id": "T-1", "status": "done", "tokens": 0})


# ---------------------------------------------------------------- benchmark arms

def _rows(n=5):
    return [{"instance_id": f"p__r-{i}", "repo": "p/r", "base_commit": "a" * 40,
             "problem_statement": f"Issue {i}"} for i in range(n)]


def _report(name, *, budget=1000, resolved=True, tokens=500, by=B.RESOLVED_BY, trials=1, n=5):
    sel = [{"instance_id": f"p__r-{i}", "repo": "p/r", "base_commit": "a" * 40} for i in range(n)]
    recs = []
    for t in range(1, trials + 1):
        for s in sel:
            rec = {"instance": s["instance_id"], "trial": t, "arm": name,
                   "usage": {"source": "gateway", "prompt_tokens": tokens, "completion_tokens": 0}}
            if by:
                rec.update(resolved=resolved, resolved_by=by)
            recs.append(rec)
    return {"instances_sha256": "x", "selection_seed": 1, "trials": trials, "selected": sel,
            "pilot": True, "records": recs,
            "arm": B.arm_block(name, token_budget=budget, minutes=30, timeout=1800)}


def test_arm_block_requires_compute_budget_and_official_oracle():
    with pytest.raises(B.BenchError):
        B.arm_block("routed", token_budget=None, minutes=30, timeout=1800)
    with pytest.raises(B.BenchError):
        B.arm_block("Bad Name", token_budget=10, minutes=30, timeout=1800)
    arm = B.arm_block("routed", token_budget=10, minutes=30, timeout=1800, arm_config="[routing]\nenabled=true")
    assert arm["oracle"] == "swebench-evaluator" and arm["compute"]["token_budget_per_run"] == 10


def test_compare_refuses_unmatched_compute_or_selection():
    with pytest.raises(B.BenchError, match="compute"):
        B.compare_arms([_report("base", budget=1000), _report("routed", budget=2000)])
    other = _report("routed")
    other["selected"] = other["selected"][:4]
    with pytest.raises(B.BenchError, match="selection"):
        B.compare_arms([_report("base"), other])
    fake_oracle = _report("routed")
    fake_oracle["arm"]["oracle"] = "agentkit-accept"
    with pytest.raises(B.BenchError, match="oracle"):
        B.compare_arms([_report("base"), fake_oracle])


def test_compare_uses_only_official_resolution_and_flags_over_budget():
    out = B.compare_arms([_report("base", resolved=False), _report("routed", resolved=True)])
    assert out["arms"]["base"]["resolved"] == 0 and out["arms"]["routed"]["resolved"] == 5
    assert out["oracle"] == B.RESOLVED_BY and out["arms"]["routed"]["compute"]["matched"]
    # pilot reports are never "comparable" evidence
    assert out["status"] == "incomplete"
    # a self-declared resolution (no official evaluator) is refused outright
    selfacc = _report("routed", by="agentkit-accept")
    with pytest.raises(B.BenchError, match="official"):
        B.compare_arms([_report("base"), selfacc])
    over = B.compare_arms([_report("base"), _report("routed", tokens=5000)])
    assert over["arms"]["routed"]["compute"]["over_budget_runs"]
    assert any("compute" in r for r in over["reasons"])


def test_summary_without_arm_is_unchanged():
    recs = _report("base")["records"]
    assert "compute" not in B.summarize(recs, expected_instances=5, expected_trials=1, pilot=True)


def test_dry_run_arm_tags_report_and_isolates_workdir(tmp_path):
    inst = tmp_path / "i.jsonl"
    inst.write_text("".join(json.dumps(r) + "\n" for r in _rows()), encoding="utf-8")
    out = tmp_path / "a.json"
    assert B.main(["--instances", str(inst), "--out", str(out), "--pilot", "--count", "5",
                   "--trials", "1", "--work-dir", str(tmp_path / "w"),
                   "--arm", "routed", "--arm-token-budget", "1000"]) == 0
    rep = json.loads(out.read_text())
    assert rep["arm"]["name"] == "routed" and rep["summary"]["compute"]["token_budget_per_run"] == 1000
    assert (tmp_path / "w" / "arm-routed").is_dir()
    with pytest.raises(B.BenchError):
        B.main(["--instances", str(inst), "--out", str(out), "--pilot", "--count", "5",
                "--trials", "1", "--arm", "routed"])
    plain = tmp_path / "p.json"
    assert B.main(["--instances", str(inst), "--out", str(plain), "--pilot", "--count", "5",
                   "--trials", "1", "--work-dir", str(tmp_path / "w2")]) == 0
    assert "arm" not in json.loads(plain.read_text())


def test_real_config_appends_arm_config_and_task_gets_token_cap(tmp_path, monkeypatch):
    cfg = B.real_config("builtin", "m", base_url="http://x/v1", model_id="id",
                        arm_config="[routing]\nenabled = true")
    assert "[routing]\nenabled = true" in cfg
    assert "[routing]" not in B.real_config("builtin", "m", base_url="http://x/v1", model_id="id")

    seen = {}
    root = tmp_path / "r"
    (root / ".agentkit").mkdir(parents=True)

    def fake_call(self, *args):
        seen.setdefault("calls", []).append(args)
        return {"ok": False, "error": {"what": "stop here"}}

    monkeypatch.setattr(B, "prepare_repo", lambda *a, **k: root)
    monkeypatch.setattr(B.Host, "__call__", fake_call)
    rec = B.run_real_one(_rows(1)[0], 1, workdir=tmp_path, repos_dir=tmp_path, home=tmp_path / "h",
                         backend="builtin", model="m", base_url="http://x/v1", model_id="id",
                         key_env="", worker_config="", gateway_db="", usage_prefix="sw-routed",
                         budget_minutes=30, timeout=60, sandbox_mode="policy",
                         arm="routed", arm_token_budget=1000, arm_config="[routing]\nenabled = true")
    create = seen["calls"][0]
    assert rec["arm"] == "routed"
    assert create[create.index("--budget-tokens") + 1] == "1000"
    assert "sw-routed-" in create[create.index("--usage-token") + 1]
