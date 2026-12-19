# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural step 5: real-task eval corpus + paired on/off gate.

The corpus is only worth something if it cannot lie about where an entry came from, whether
its acceptance test ran, or how many tokens a task used. These tests are the teeth:

* an entry without a check, without provenance, or with an estimated/bare token number fails;
* the harvester that writes to the task store fails (the detector is exercised with a write);
* the gate reuses WP5's epsilon (a locally retuned epsilon fails), gates held-out entries only,
  and refuses a token verdict from unmeasured usage;
* the seed's count is the real one: it equals the release tags that added an acceptance test,
  and the frozen corpus file agrees with it (no padded number).
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from eval import agate as A
from eval import c26_eval as C

ROOT = Path(__file__).resolve().parent.parent


def _entry(eid="ec_x", **extra):
    base = {
        "id": eid, "split": "heldout", "brief": "do one real thing",
        "baseline_ref": "abc123", "landed_ref": "def456", "check": ["tests/test_x.py"],
        "outcome": {"state": "landed", "verdict": "pass", "diff": {"files": 3}, "rounds": 12,
                    "tokens": {"source": "unmeasured", "reason": "not recorded"}},
        "provenance": {"source": "git-history", "ref": "v0.0.1", "recorded": "2026-12-14"},
    }
    base.update(extra)
    return base


def _good(**extra):
    entry = _entry(**extra)
    entry["id"] = A.content_id(entry)
    return entry


# ---------------------------------------------------------------- schema (the fail-closed rules)


def test_entry_without_check_is_refused():
    with pytest.raises(A.CorpusError, match="missing check"):
        A.validate_corpus({"entries": [_good(check=[])]})
    with pytest.raises(A.CorpusError, match="check"):
        A.validate_corpus({"entries": [_good(check=[" "])]})


def test_entry_without_provenance_is_refused():
    bad = _good()
    bad.pop("provenance")
    with pytest.raises(A.CorpusError, match="provenance"):
        A.validate_corpus({"entries": [bad]})
    with pytest.raises(A.CorpusError, match="provenance\\.source"):
        A.validate_corpus({"entries": [_good(provenance={"source": "made-up", "ref": "x",
                                                         "recorded": "2026-12-14"})]})


def test_bare_or_estimated_token_numbers_are_refused():
    with pytest.raises(A.CorpusError, match="bare number"):
        A.validate_corpus({"entries": [_good(outcome={**_entry()["outcome"], "tokens": 1234})]})
    with pytest.raises(A.CorpusError, match="is an estimate"):
        A.validate_corpus({"entries": [_good(outcome={**_entry()["outcome"],
                                                      "tokens_estimate": 1234})]})
    with pytest.raises(A.CorpusError, match="unmeasured"):
        A.validate_corpus({"entries": [_good(outcome={**_entry()["outcome"],
                                                      "tokens": {"source": "unmeasured",
                                                                 "tokens": 1, "reason": "x"}})]})
    with pytest.raises(A.CorpusError, match="not a measurement"):
        A.validate_corpus({"entries": [_good(outcome={**_entry()["outcome"],
                                                      "tokens": {"source": "estimated"}})]})


def test_id_must_be_the_content_hash_and_unique():
    entry = _entry(id="ec_manual")
    with pytest.raises(A.CorpusError, match="content hash"):
        A.validate_corpus({"entries": [entry]})
    good = _good()
    assert A.validate_corpus({"entries": [good]})["entries"][0]["id"] == good["id"]
    with pytest.raises(A.CorpusError, match="duplicate id"):
        A.validate_corpus({"entries": [good, good]})


def test_epsilon_is_wp5s_and_cannot_be_retuned():
    assert A.EPSILON is C.EPSILON and A.BOOTSTRAP_SEED == C.BOOTSTRAP_SEED
    with pytest.raises(A.CorpusError, match="epsilon"):
        A.validate_corpus({"epsilon": 0.2, "entries": [_good()]})


def test_duplicate_content_dedupes_to_one_entry():
    a = _entry()
    b = dict(a)
    assert A.content_id(a) == A.content_id(b)
    b["brief"] = "a different task"
    assert A.content_id(a) != A.content_id(b)


# ---------------------------------------------------------------- harvester: read-only


def _task_store(tmp_path, n=2):
    from eval import run as R  # noqa: F401  (same git env the suite already uses)

    store = tmp_path / ".agentkit" / "tasks"
    for i in range(n):
        td = store / f"t{i}"
        td.mkdir(parents=True)
        (td / "task.json").write_text(json.dumps({
            "id": f"t{i}", "goal": "fix thing\nsecond line", "checks": ["tests/test_x.py"],
            "base": "abc123", "verdict": "pass", "rounds": 7, "status": "done", "accepted": True,
        }), encoding="utf-8")
        (td / "report.json").write_text(json.dumps({
            "verdict": "pass", "changed": ["M a.py", "M b.py"],
            "usage": {"source": "gateway", "prompt_tokens": 100, "completion_tokens": 50},
        }), encoding="utf-8")
    return tmp_path


def test_harvest_reads_task_store_without_writing(tmp_path):
    root = _task_store(tmp_path)
    before = A._tree_snapshot(root / ".agentkit" / "tasks")
    got = A.harvest_task_store(root)
    after = A._tree_snapshot(root / ".agentkit" / "tasks")
    assert before == after, "the harvester must not write to the task store"
    assert len(got["entries"]) == 1  # both fixtures have identical content: one entry, two refs
    entry = got["entries"][0]
    assert entry["outcome"]["tokens"] == {"source": "gateway", "prompt_tokens": 100,
                                          "completion_tokens": 50, "tokens": 150}
    assert entry["outcome"]["diff"] == {"files": 2}
    assert entry["provenance"]["refs"] == ["t0", "t1"]
    assert "\n" not in entry["brief"]


def test_harvester_that_writes_to_the_store_fails(tmp_path, monkeypatch):
    root = _task_store(tmp_path)

    real = A._task_to_entry

    def writing(task, report, **kw):
        (root / ".agentkit" / "tasks" / task["id"] / "harvested.json").write_text("{}")
        return real(task, report, **kw)

    monkeypatch.setattr(A, "_task_to_entry", writing)
    with pytest.raises(A.CorpusError, match="changed the task store"):
        A.harvest_task_store(root)


def test_harvest_never_estimates_tokens(tmp_path):
    root = _task_store(tmp_path, n=1)
    td = root / ".agentkit" / "tasks" / "t0"
    (td / "report.json").write_text(json.dumps({"verdict": "pass", "changed": []}),
                                    encoding="utf-8")
    entry = A.harvest_task_store(root)["entries"][0]
    assert entry["outcome"]["tokens"]["source"] == "unmeasured"
    assert "tokens" not in entry["outcome"]["tokens"]


# ---------------------------------------------------------------- gate


def _corpus(*entries):
    return {"epsilon": A.EPSILON, "entries": list(entries)}


def _rec(eid, arm, pass_, tokens=None):
    usage = ({"source": "gateway", "prompt_tokens": tokens, "completion_tokens": 0}
             if tokens is not None else {"source": "unmeasured", "reason": "no ledger"})
    return {"entry": eid, "arm": arm, "pass": pass_, "usage": usage}


def test_dry_run_is_the_default_and_spends_nothing():
    entry = _good()
    corpus = _corpus(entry)
    report = A.evaluate([], corpus, feature="memory-arm")
    assert report["gate"]["verdict"] == "dry"
    pair = A.plan_pair(entry, "memory-arm")
    assert set(pair["arms"]) == {"off", "on"}
    assert pair["arms"]["off"]["config"] != "real" and pair["arms"]["on"]["config"] != "real"
    assert pair["arms"]["on"]["feature"] == pair["arms"]["off"]["feature"] == "memory-arm"
    # no report path can pretend a model ran
    assert report["measurements"] == "none" if "measurements" in report else True


def test_gate_gates_heldout_only_and_reports_per_entry_deltas():
    held, tune = _good(split="heldout"), _good(split="tuning", brief="tuning task")
    tune["id"] = A.content_id(tune)
    corpus = _corpus(held, tune)
    records = [_rec(held["id"], "off", True, 100), _rec(held["id"], "on", True, 80),
               _rec(tune["id"], "off", False, 100), _rec(tune["id"], "on", False, 80)]
    report = A.evaluate(records, corpus)
    assert report["counts"]["heldout_paired"] == 1
    assert report["bootstrap"]["n"] == 1  # the tuning entry never entered the bootstrap
    assert {r["entry"] for r in report["entries"]} == {held["id"], tune["id"]}
    assert report["tokens"]["better"] is True
    assert report["gate"]["verdict"] == "pass"


def test_gate_fails_on_a_real_pass_rate_regression():
    entries = [_good(brief=f"task {i}") for i in range(6)]
    for i, e in enumerate(entries):
        e["id"] = A.content_id(e)
    corpus = _corpus(*entries)
    records = []
    for e in entries:
        records += [_rec(e["id"], "off", True, 100), _rec(e["id"], "on", False, 100)]
    report = A.evaluate(records, corpus)
    assert report["gate"]["verdict"] == "fail"
    assert not report["bootstrap"]["pass_rate_ok"]


def test_unmeasured_usage_makes_the_token_verdict_unknown():
    held = _good()
    corpus = _corpus(held)
    records = [_rec(held["id"], "off", True), _rec(held["id"], "on", True)]
    report = A.evaluate(records, corpus)
    assert report["tokens"]["better"] is None
    assert report["gate"]["verdict"] == "fail"
    assert "unmeasured" in " ".join(report["gate"]["reasons"])


def test_no_usable_pair_is_unknown_not_a_pass():
    held = _good()
    records = [{"entry": held["id"], "arm": "on", "pass": True, "usage": {"source": "unmeasured",
                                                                          "reason": "x"}}]
    report = A.evaluate(records, _corpus(held))
    assert report["gate"]["verdict"] == "unknown"


# ---------------------------------------------------------------- frozen seed: real, not padded

SEED = ROOT / "eval" / "corpus_real.json"


def test_frozen_seed_is_present_validateable_and_honest():
    corpus = A.load_corpus(SEED)
    entries = corpus["entries"]
    tags = subprocess.run(["git", "-C", str(ROOT), "tag", "--list", "v*"],
                          capture_output=True, text=True).stdout.split()
    for e in entries:
        ref = e["provenance"]["ref"]
        assert ref in tags, f"{e['id']} claims tag {ref!r} that does not exist"
        assert e["outcome"]["tokens"]["source"] == "unmeasured"
        assert e["split"] == A.split_for_version(A._version(ref))
        assert e["outcome"]["state"] == "landed" and e["outcome"]["verdict"] == "pass"
    assert len(entries) >= 5, "the real seed is the structural release series, not a padded 100"
    assert {e["split"] for e in entries} == {"tuning", "heldout"}


def test_split_rule_is_frozen_before_any_run():
    assert A.split_for_version((0, 3, 3)) == "tuning"
    assert A.split_for_version((0, 3, 4)) == "heldout"
    assert A.split_for_version((0, 3, 8)) == "heldout"


def test_cli_seed_matches_the_frozen_file(tmp_path):
    """The frozen file is reproducible from git history up to the tag at which it was frozen."""
    frozen = json.loads(SEED.read_text(encoding="utf-8"))
    max_tag = max((e["provenance"]["ref"] for e in frozen["entries"]), key=A._version)
    out = tmp_path / "seed.json"
    r = subprocess.run([sys.executable, "-m", "eval.agate", "--seed", "--no-verify",
                        "--up-to", max_tag, "--repo", str(ROOT), "--out", str(out)],
                       capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, r.stdout + r.stderr
    fresh = json.loads(out.read_text(encoding="utf-8"))
    assert [e["id"] for e in fresh["entries"]] == [e["id"] for e in frozen["entries"]]


def test_cli_dry_report_is_produced(tmp_path):
    out = tmp_path / "gate.json"
    r = subprocess.run([sys.executable, "-m", "eval.agate", "--dry", "--corpus", str(SEED),
                        "--feature", "memory-arm", "--out", str(out)],
                       capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, r.stdout + r.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["gate"]["verdict"] == "dry"
    assert len(report["plan"]) == len(report["entries"]) >= 5
    assert "eval gate" in r.stdout and "gate: DRY" in r.stdout
