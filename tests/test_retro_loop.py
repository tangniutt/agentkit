# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 6 (复盘闭环), all default off:

(a) correct mechanised: an error class seen on 2+ distinct tasks drafts ONE structural-guard
    task brief (guard first, fix second, docs last), never dispatched, never proposed twice;
(b) retro produces falsifiable hypotheses, never memory/provenance/scratchpad writes;
(c) a no-prose benchmark arm with blinded arm labels revealed only by compare."""
from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path

import pytest

from agentkit import pack, retro, tasks
from agentkit.config import config_problems
from eval import swebench_lite_bench as B

ON = "[retro]\ncorrect = true\nhypotheses = true\n"


def _task(root: Path, tid: str, *, codes=(), task_code=None, component=None, stopped=None,
          flags=(), pack_kept=None, verdict="fail"):
    d = root / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True, exist_ok=True)
    t = {"id": tid, "status": "failed", "verdict": verdict}
    if task_code:
        t.update(error_code=task_code, component=component)
    if stopped:
        t["stopped"] = stopped
    (d / "task.json").write_text(json.dumps(t), encoding="utf-8")
    rep = {"verdict": verdict, "suspicious": [{"flag": f, "paths": []} for f in flags],
           "receipt": {"id": f"er_{tid}"}}
    (d / "report.json").write_text(json.dumps(rep), encoding="utf-8")
    if pack_kept is not None:
        (d / "pack.json").write_text(json.dumps({"enabled": True, "kept": pack_kept}), encoding="utf-8")
    logs = root / ".agentkit" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with open(logs / f"events-{tid}.jsonl", "a", encoding="utf-8") as f:
        for i, (code, comp) in enumerate(codes, 1):
            f.write(json.dumps({"ts": 1, "run_id": tid, "step": i, "component": comp,
                                "event": "tool_error", "error_code": code}) + "\n")


def _cfg(root: Path, text: str = ON):
    (root / ".agentkit").mkdir(parents=True, exist_ok=True)
    (root / ".agentkit" / "config.toml").write_text(text, encoding="utf-8")


def _tree(*dirs) -> dict:
    out = {}
    for base in dirs:
        base = Path(base)
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file():
                st = p.stat()
                out[str(p)] = (hashlib.sha256(p.read_bytes()).hexdigest(), st.st_mtime_ns)
    return out


# ---------------------------------------------------------------- (a) correct


def test_retro_config_is_validated_and_off_by_default(tmp_path):
    assert retro.settings({}) == {"correct": False, "hypotheses": False}
    assert not config_problems({"retro": {"correct": True, "hypotheses": False}})
    assert config_problems({"retro": {"correct": "yes"}})


def test_correct_off_writes_nothing(tmp_path):
    for tid in ("t0a0001", "t0a0002"):
        _task(tmp_path, tid, codes=[("AK-TOOL-EDIT-NOMATCH", "tool:edit")])
    before = _tree(tmp_path)
    assert retro.correct_scan(tmp_path, {})["enabled"] is False
    retro.after_task(tmp_path, {})
    assert _tree(tmp_path) == before
    assert not retro.corrections_dir(tmp_path).exists()


def test_repeat_class_on_two_tasks_drafts_one_ordered_guard_brief(tmp_path):
    cfg = {"retro": {"correct": True}}
    _task(tmp_path, "t0a0001", codes=[("AK-TOOL-EDIT-NOMATCH", "tool:edit#3"), ("AK-MODEL-429", "worker")],
          flags=["tests_deleted"])
    _task(tmp_path, "t0a0002", codes=[("AK-TOOL-EDIT-NOMATCH", "tool:edit#9"), ("AK-MODEL-429", "worker")],
          flags=["tests_deleted"], stopped="stuck")
    _task(tmp_path, "t0a0003", task_code="AK-VERIFY-FAIL", component="verifier")  # one task only
    classes = retro.error_classes(tmp_path)
    assert classes["code:AK-TOOL-EDIT-NOMATCH@tool:edit"] == ["t0a0001", "t0a0002"]
    assert not any("AK-MODEL-429" in k for k in classes), "transient infra codes are not structural"
    out = retro.correct_scan(tmp_path, cfg)
    files = sorted(retro.corrections_dir(tmp_path).glob("cp_*.json"))
    assert len(out["proposed"]) == len(files) == 2  # the edit class and the anti-cheat flag class
    recs = {json.loads(p.read_text())["class"]: json.loads(p.read_text()) for p in files}
    assert set(recs) == {"code:AK-TOOL-EDIT-NOMATCH@tool:edit", "flag:tests_deleted"}
    rec = recs["code:AK-TOOL-EDIT-NOMATCH@tool:edit"]
    assert rec["evidence"]["tasks"] == ["t0a0001", "t0a0002"]
    assert rec["status"] == "draft" and rec["dispatched"] is False and rec["accepted"] is False
    assert rec["brief"]["order"] == ["guard", "fix", "docs"]
    assert [s["kind"] for s in sorted(rec["brief"]["steps"], key=lambda s: s["order"])] == ["guard", "fix", "docs"]
    g = rec["brief"]["goal"]
    assert g.index("guard") < g.index("fix") < g.index("docs last")
    # dedupe: a rerun and a third occurrence never propose the same class again
    snap = _tree(retro.corrections_dir(tmp_path))
    _task(tmp_path, "t0a0004", codes=[("AK-TOOL-EDIT-NOMATCH", "tool:edit")])
    again = retro.correct_scan(tmp_path, cfg)
    assert again["proposed"] == [] and len(again["existing"]) == 2
    assert _tree(retro.corrections_dir(tmp_path)) == snap
    # never dispatched: no task record was created by the scan
    assert retro.task_ids(tmp_path) == ["t0a0001", "t0a0002", "t0a0003", "t0a0004"]


def test_verify_task_runs_the_tracker_hook():
    assert "retro.after_task(root, cfg)" in inspect.getsource(tasks.verify_task)


def test_feedback_correct_cli_off_then_on(ak, repo):
    for tid in ("t0a0001", "t0a0002"):
        _task(repo, tid, codes=[("AK-TOOL-EDIT-SYNTAX", "tool:edit")])
    r = ak("feedback", "--correct")
    assert not r["ok"] and r["error"]["code"] == "AK-RETRO"
    assert not (repo / ".agentkit" / "corrections").exists()
    _cfg(repo)
    r = ak("feedback", "--correct")
    assert r["ok"] and len(r["data"]["proposed"]) == 1 and r["data"]["dispatched"] is False
    r2 = ak("feedback", "--correct")
    assert r2["ok"] and r2["data"]["proposed"] == [] and r2["data"]["existing"] == r["data"]["proposed"]


# ---------------------------------------------------------------- (b) hypotheses, never memory


def test_retro_hypotheses_are_falsifiable_and_untested(tmp_path):
    _task(tmp_path, "t0b0001", codes=[("AK-TOOL-EDIT-NOMATCH", "tool:edit")] * 2, stopped="stuck",
          flags=["tests_deleted"],
          pack_kept=[{"zone": "docs", "id": "d#1", "tokens": 120, "must": False},
                     {"zone": "decisions", "id": "x", "tokens": 40, "must": True},
                     {"zone": "code", "id": "c", "tokens": 300, "must": False}])
    out = retro.hypotheses(tmp_path, "t0b0001")
    hs = out["hypotheses"]
    assert out["kind"] == "task" and len(hs) == 4
    for h in hs:
        assert set(h) == {"id", "claim", "evidence", "how_to_test", "status"}
        assert h["status"] == "untested" and h["claim"] and h["evidence"]
        assert "task:t0b0001" in h["evidence"] and "receipt:er_t0b0001" in h["evidence"]
        assert h["how_to_test"]["kind"] in ("benchmark_arm", "ablation") and h["how_to_test"]["metric"]
    prose = [h for h in hs if "prose" in h["claim"]]
    assert prose and "120 tok" in prose[0]["claim"]  # must items do not count as prose
    assert prose[0]["how_to_test"]["arm_preset"] == "no-prose" and prose[0]["how_to_test"]["blind"]
    with pytest.raises(Exception):
        retro.hypotheses(tmp_path, "t0dead00")


def test_retro_cli_is_off_by_default_and_never_writes_memory(ak, repo):
    assert ak("memory", "add", "Calc tests", "run pytest -q before commit", "--id", "run-tests")["ok"]
    _task(repo, "t0b0002", codes=[("AK-TOOL-EDIT-MULTI", "tool:edit")], stopped="stuck")
    r = ak("feedback", "--retro", "t0b0002")
    assert not r["ok"] and r["error"]["code"] == "AK-RETRO"
    _cfg(repo)
    home = Path(ak.env.get("AGENTKIT_HOME") or os.path.expanduser("~/.agentkit"))
    mem_before = ak("memory", "list")["data"]
    before = _tree(repo, home)
    r = ak("feedback", "--retro", "t0b0002")
    assert r["ok"] and r["data"]["hypotheses"] and all(h["status"] == "untested" for h in r["data"]["hypotheses"])
    # memory / provenance / scratchpad (and everything else on disk) untouched
    assert _tree(repo, home) == before
    assert ak("memory", "list")["data"] == mem_before


# ---------------------------------------------------------------- (c) no-prose blind ablation


def _toml(text: str) -> dict:
    try:
        import tomllib
    except ModuleNotFoundError:  # py3.10
        import tomli as tomllib
    return tomllib.loads(text)


def test_no_prose_preset_strips_only_prose_zones():
    cfg = _toml(B.preset_config("no-prose"))
    assert not config_problems(cfg)
    base, arm = pack.settings({})["budget"], pack.settings(cfg)["budget"]
    for z in ("docs", "decisions", "procedures"):
        assert base[z] > 0 and arm[z] == 0, z
    for z in ("code", "memory", "resume", "project", "skills", "tools"):
        assert arm[z] == base[z], z
    # must items survive a zero zone budget; prose filler does not
    must = pack.Item("decisions", "m", "MUST keep this", 1.0, True, "L2", "m")
    prose = pack.Item("decisions", "p", "free text " * 20, 0.9, False, "L2", "p")
    man = {"kept": [], "dropped": []}
    kept = pack._fill([must, prose], 0, man)
    assert kept == [must] and man["dropped"][0]["id"] == "p"
    with pytest.raises(B.BenchError):
        B.preset_config("no-prose", "[routing]\nenabled = true")
    with pytest.raises(B.BenchError):
        B.preset_config("no-such")


def _rows(n=3):
    return [{"instance_id": f"p__r-{i}", "repo": "p/r", "base_commit": "a" * 40,
             "problem_statement": f"Issue {i}"} for i in range(n)]


def _run(tmp_path, name, *extra):
    inst = tmp_path / "i.jsonl"
    inst.write_text("".join(json.dumps(r) + "\n" for r in _rows()), encoding="utf-8")
    out = tmp_path / f"{name}.json"
    argv = ["--instances", str(inst), "--out", str(out), "--pilot", "--count", "3", "--trials", "1",
            "--work-dir", str(tmp_path / "w"), "--arm", name, "--arm-token-budget", "1000", *extra]
    return argv, out


def test_blinded_arm_records_hide_the_label_until_compare(tmp_path, monkeypatch):
    # Offline "real" path: prefetch reports every checkout unready, so no worker or model starts,
    # but the per-run records are written exactly as a real run writes them.
    monkeypatch.setattr(B, "prefetch_repos", lambda sel, d, **k: {
        "repos": {}, "instances": {s["instance_id"]: {"ok": False, "error": "offline"} for s in sel}})
    key = tmp_path / "keys" / "noprose.json"
    argv, out = _run(tmp_path, "noprose", "--arm-preset", "no-prose", "--blind", "--blind-key", str(key))
    assert B.main(argv + ["--real", "--gateway-db", str(tmp_path / "gw.db")]) == 0
    raw = out.read_text()
    rep = json.loads(raw)
    k = json.loads(key.read_text())
    assert "noprose" not in raw and "no-prose" not in raw and k["config_sha256"] not in raw
    assert rep["arm"]["blinded"] is True and rep["arm"]["name"] == k["blind_id"] != "noprose"
    assert rep["records"] and all(r["arm"] == k["blind_id"] for r in rep["records"])
    assert k["name"] == "noprose" and k["preset"] == "no-prose"
    # baseline arm, same selection and compute
    bargv, bout = _run(tmp_path, "baseline")
    assert B.main(bargv + ["--real", "--gateway-db", str(tmp_path / "gw.db")]) == 0
    reports = [json.loads(bout.read_text()), rep]
    blind = B.compare_arms(reports)
    assert set(blind["arms"]) == {"baseline", k["blind_id"]} and blind["still_blinded"] == [k["blind_id"]]
    shown = B.compare_arms(reports, [k])
    assert set(shown["arms"]) == {"baseline", "noprose"} and shown["still_blinded"] == []
    assert shown["arms"]["noprose"]["blind_id"] == k["blind_id"]
    assert shown["revealed"][k["blind_id"]]["preset"] == "no-prose"
    forged = dict(k, name="baseline2")
    with pytest.raises(B.BenchError, match="hash"):
        B.compare_arms(reports, [forged])
    # compare CLI reveals from the key file
    cmp_out = tmp_path / "arms.json"
    assert B.main(["compare", str(bout), str(out), "--keys", str(key), "--out", str(cmp_out)]) == 0
    assert "noprose" in json.loads(cmp_out.read_text())["arms"]


def test_blind_needs_a_separate_key_and_plain_arms_are_unchanged(tmp_path):
    argv, out = _run(tmp_path, "noprose", "--arm-preset", "no-prose", "--blind")
    with pytest.raises(B.BenchError, match="blind-key"):
        B.main(argv)
    argv, out = _run(tmp_path, "noprose", "--blind", "--blind-key", "")
    with pytest.raises(B.BenchError):
        B.main(argv)
    argv, out = _run(tmp_path, "routed")
    assert B.main(argv) == 0
    rep = json.loads(out.read_text())
    assert rep["arm"]["name"] == "routed" and "blinded" not in rep["arm"]
    assert "still_blinded" not in B.compare_arms([rep, json.loads(out.read_text()) | {
        "arm": B.arm_block("other", token_budget=1000, minutes=30, timeout=1800)}])
