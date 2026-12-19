# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP5: the tools-zone eval gate — frozen corpus, pure arm construction, offline matrix,
pre-registered non-inferiority math and the token rule.

All offline: the fake model and a synthetic stand-in project. No real-model calls, no
network, no gateway database.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from eval import c26_eval as G

ROOT = Path(__file__).resolve().parent.parent
CHECK = "{py} -m pytest -q -p no:cacheprovider tests"

FROZEN = {
    "c23-fix": "tuning", "curator-fix": "tuning", "c26-wp2": "tuning",
    "c26-wp3": "tuning", "c25-duty-officer": "tuning",
    "c26-wp1": "heldout", "c26-wp4": "heldout", "c26-wp0": "heldout",
    "curator-window": "heldout", "sedimentation": "heldout",
}


# ---------------------------------------------------------------- corpus


def test_corpus_is_frozen_exactly_these_ids_and_splits():
    corpus = G.load_corpus()
    got = {e["id"]: e["split"] for e in corpus["entries"]}
    assert got == FROZEN, "the corpus is frozen; change the design, not this test"
    assert G.corpus_sha256() == G.corpus_sha256()  # stable read
    assert corpus.get("epsilon") == G.EPSILON


def test_every_entry_carries_brief_goal_and_real_checks():
    corpus = G.load_corpus()
    for entry in corpus["entries"]:
        assert entry["brief_ref"].startswith("brief") and entry["brief_ref"].endswith(".md")
        assert len(entry["goal"].splitlines()) == 1 and entry["goal"].strip()
        assert entry["checks"] and all(c.startswith("tests/") and c.endswith(".py")
                                       for c in entry["checks"])
        assert entry["base_ref"] is None or isinstance(entry["base_ref"], str)
    # refs are grounded or explicitly absent; never invented
    grounded = [e for e in corpus["entries"] if e["base_ref"]]
    assert {e["id"] for e in grounded} >= {"c23-fix", "curator-fix", "c26-wp2", "c26-wp3",
                                           "c25-duty-officer", "c26-wp1", "c26-wp4", "c26-wp0",
                                           "sedimentation"}


def _entry(eid="x", **extra):
    base = {"id": eid, "split": "heldout", "brief_ref": "brief-box-x.md",
            "goal": "do one thing", "checks": ["tests/test_x.py"], "base_ref": None}
    base.update(extra)
    return base


def test_corpus_schema_rejects_broken_entries():
    with pytest.raises(G.CorpusError, match="unknown split"):
        G.validate_corpus({"entries": [_entry(split="validation")]})
    with pytest.raises(G.CorpusError, match="duplicate id"):
        G.validate_corpus({"entries": [_entry("a"), _entry("a")]})
    with pytest.raises(G.CorpusError, match="checks"):
        G.validate_corpus({"entries": [_entry(checks=[])]})
    with pytest.raises(G.CorpusError, match="checks"):
        G.validate_corpus({"entries": [_entry(checks=[" "])]})
    with pytest.raises(G.CorpusError, match="brief_ref"):
        G.validate_corpus({"entries": [{k: v for k, v in _entry().items() if k != "brief_ref"}]})
    with pytest.raises(G.CorpusError, match="one line"):
        G.validate_corpus({"entries": [_entry(goal="line one\nline two")]})
    with pytest.raises(G.CorpusError, match="base_ref"):
        G.validate_corpus({"entries": [_entry(base_ref="")]})
    with pytest.raises(G.CorpusError, match="epsilon"):
        G.validate_corpus({"epsilon": 0.2, "entries": [_entry()]})
    assert G.validate_corpus({"entries": [_entry()]})["entries"][0]["id"] == "x"


# ---------------------------------------------------------------- arms (pure)


def test_arm_construction_only_changes_the_mcp_variable():
    entry = _entry("e1")
    a = G.arm_args(entry, "A", registry=("svc", "two"), backend="builtin", model="fake")
    b = G.arm_args(entry, "B", registry=("svc", "two"), backend="builtin", model="fake")
    c = G.arm_args(entry, "C", registry=("svc", "two"), backend="builtin", model="fake")
    # identical everywhere except the MCP fields
    for key in ("entry", "split", "goal", "checks", "backend", "model", "config"):
        assert a[key] == b[key] == c[key]
    assert a["mcp"] == [] and a["mcp_auto"] is False and a["mcp_allow"] == []
    assert a["config"] == b["config"] == c["config"] == {}


def test_arm_a_has_no_mcp_grants_and_arm_b_is_whole_server():
    entry = _entry("e1")
    a = G.arm_args(entry, "A", registry=("svc", "two"))
    b = G.arm_args(entry, "B", registry=("svc", "two"))
    c = G.arm_args(entry, "C", registry=("svc", "two"))
    cmd_a = G.create_command(a)
    cmd_b = G.create_command(b)
    cmd_c = G.create_command(c)
    assert "--mcp" not in cmd_a and "--mcp-auto" not in cmd_a
    # B: every registered server, whole-server (NAME, never NAME:TOOL)
    assert [cmd_b[i + 1] for i, x in enumerate(cmd_b) if x == "--mcp"] == ["svc", "two"]
    assert "--mcp-auto" not in cmd_b
    # C: auto only, no explicit names
    assert cmd_c.count("--mcp-auto") == 1 and "--mcp" not in cmd_c
    assert a["entry"] == b["entry"] == c["entry"]
    with pytest.raises(ValueError):
        G.arm_args(entry, "B")  # whole-registry arm must know the registry
    with pytest.raises(ValueError):
        G.arm_args(entry, "D")


def test_task_create_arguments_are_identical_across_arms_except_mcp():
    entry = _entry("e1")
    goal = "goal text [C26:e1]"
    rendered = {arm: G.create_command(G.arm_args(entry, arm, registry=("svc",)),
                                      goal=goal, checks=[CHECK], usage_token="t-e1-a",
                                      budget_minutes=7)
                for arm in ("A", "B", "C")}
    for arm in ("A", "B", "C"):
        cmd = rendered[arm]
        assert cmd[0] == "task" and cmd[1] == "create" and cmd[2] == goal
        assert "--backend" in cmd and cmd[cmd.index("--backend") + 1] == "builtin"
        assert cmd[cmd.index("--model") + 1] == "fake"
        assert cmd[cmd.index("--budget-minutes") + 1] == "7"
        assert cmd[cmd.index("--usage-token") + 1] == "t-e1-a"
    def mcp_fields(cmd):
        out = []
        i = 0
        while i < len(cmd):
            if cmd[i] in ("--mcp", "--mcp-auto", "--mcp-allow"):
                out.append(cmd[i] if cmd[i] == "--mcp-auto" else (cmd[i], cmd[i + 1]))
                i += 1 if cmd[i] == "--mcp-auto" else 2
            else:
                i += 1
        return out
    assert mcp_fields(rendered["A"]) == []
    assert mcp_fields(rendered["B"]) == [("--mcp", "svc")]
    assert mcp_fields(rendered["C"]) == ["--mcp-auto"]
    # a real-run arm flips --allow-baseline-pass identically on all three arms
    for arm in ("A", "B", "C"):
        real = G.arm_args(_entry("e1"), arm, registry=("svc",))
        real["allow_baseline_pass"] = True
        assert G.create_command(real).count("--allow-baseline-pass") == 1


# ---------------------------------------------------------------- gate math


def test_paired_bootstrap_equal_arms_does_not_reject_noninferiority():
    c = [1, 0, 1, 1, 0, 1]
    boot = G.paired_bootstrap(c, list(c))
    assert boot["point"] == 0.0 and boot["lower"] == 0.0 and boot["upper"] == 0.0
    assert boot["pass_rate_ok"] is True and boot["seed"] == G.BOOTSTRAP_SEED


def test_paired_bootstrap_detects_a_much_worse_arm_c():
    c = [0, 0, 0, 0, 0, 0, 0, 0]
    b = [1, 1, 1, 1, 1, 1, 1, 1]
    boot = G.paired_bootstrap(c, b)
    assert boot["point"] == -1.0 and boot["lower"] < -G.EPSILON
    assert boot["pass_rate_ok"] is False


def test_paired_bootstrap_is_deterministic_and_seeded():
    c = [1, 0, 1, 0, 0, 1, 1, 0, 1]
    b = [1, 1, 0, 1, 0, 0, 1, 0, 0]
    one = G.paired_bootstrap(c, b, seed=7, resamples=500)
    two = G.paired_bootstrap(c, b, seed=7, resamples=500)
    assert one == two
    assert one["seed"] == 7
    assert one["lower"] <= one["point"] <= one["upper"]
    # the seed actually drives the resampling (percentiles are coarse at n<10, so compare a family)
    bounds = {(G.paired_bootstrap(c, b, seed=s, resamples=500)["lower"],
               G.paired_bootstrap(c, b, seed=s, resamples=500)["upper"]) for s in range(20)}
    assert len(bounds) > 1, "different seeds must resample differently"
    with pytest.raises(ValueError):
        G.paired_bootstrap([1], [1, 0])
    with pytest.raises(ValueError):
        G.paired_bootstrap([], [])


def _rec(eid, split, arm, pass_, usage=None):
    return {"entry": eid, "split": split, "arm": arm, "mode": "offline", "pass": bool(pass_),
            "verdict": "pass" if pass_ else "fail", "checks": ["tests/test_x.py"],
            "seconds": 0.1, "rounds": 1,
            "usage": usage if usage is not None else
                     {"source": "gateway", "prompt_tokens": 100, "completion_tokens": 10,
                      "cache_read_tokens": 0}}


def _corpus(eids_splits):
    return {"entries": [_entry(eid, split=split) for eid, split in eids_splits]}


def test_tuning_entries_never_enter_the_gate():
    corpus = _corpus([("t1", "tuning"), ("h1", "heldout"), ("h2", "heldout")])
    cheaper = {"source": "gateway", "prompt_tokens": 60, "completion_tokens": 10}
    # tuning: C is terrible; heldout: C equals B and is cheaper. The gate must ignore tuning.
    records = [_rec("t1", "tuning", "B", True), _rec("t1", "tuning", "C", False),
               _rec("h1", "heldout", "B", True), _rec("h1", "heldout", "C", True, usage=cheaper),
               _rec("h2", "heldout", "B", False), _rec("h2", "heldout", "C", False, usage=cheaper)]
    report = G.evaluate(records, corpus)
    assert report["entries"]["tuning"] == ["t1"]
    assert report["bootstrap"]["heldout"] == ["h1", "h2"]
    assert "t1" not in json.dumps(report["bootstrap"]).replace("tuning", "")
    assert report["gate"]["verdict"] == "pass", report["gate"]


def test_gate_cannot_pass_when_c_tokens_are_not_below_b():
    corpus = _corpus([("h1", "heldout"), ("h2", "heldout")])
    records = [_rec("h1", "heldout", "B", True, usage={"source": "gateway", "prompt_tokens": 100,
                                                       "completion_tokens": 10}),
               _rec("h1", "heldout", "C", True, usage={"source": "gateway", "prompt_tokens": 150,
                                                       "completion_tokens": 10}),
               _rec("h2", "heldout", "B", True, usage={"source": "gateway", "prompt_tokens": 100,
                                                       "completion_tokens": 10}),
               _rec("h2", "heldout", "C", True, usage={"source": "gateway", "prompt_tokens": 150,
                                                       "completion_tokens": 10})]
    report = G.evaluate(records, corpus)
    assert report["tokens"]["verdict"] == "fail"
    assert report["gate"]["verdict"] == "fail"
    assert "C total 320 >= B total 220" in report["gate"]["reasons"][-1]


def test_no_paired_heldout_runs_is_unknown_never_pass():
    corpus = _corpus([("h1", "heldout")])
    records = [_rec("h1", "heldout", "B", True)]   # arm C missing
    report = G.evaluate(records, corpus)
    assert report["bootstrap"]["available"] is False
    assert report["gate"]["verdict"] == "unknown"
    # only tuning runs, even with C present, still cannot form a heldout pair
    corpus = _corpus([("t1", "tuning")])
    report = G.evaluate([_rec("t1", "tuning", "B", True), _rec("t1", "tuning", "C", True)], corpus)
    assert report["gate"]["verdict"] == "unknown"


def test_skipped_runs_never_enter_the_gate():
    """A real run skips an entry it cannot prepare; the gate must not read that as a result.

    The skipped entry is not a B/C pair (it never enters the bootstrap) and it is not silently
    dropped from the token comparison either: an unrun heldout entry makes the token verdict
    ``unknown``, so a corpus with an ungrounded entry cannot produce a ``pass``.
    """
    corpus = _corpus([("h1", "heldout"), ("h2", "heldout"), ("h3", "heldout")])
    records = [_rec("h1", "heldout", "B", True), _rec("h1", "heldout", "C", True),
               {**_rec("h2", "heldout", "B", False), "skipped": "no base_ref"},
               {**_rec("h2", "heldout", "C", False), "skipped": "no base_ref"},
               _rec("h3", "heldout", "B", True, usage={"source": "gateway", "prompt_tokens": 50,
                                                       "completion_tokens": 5}),
               _rec("h3", "heldout", "C", True, usage={"source": "gateway", "prompt_tokens": 40,
                                                       "completion_tokens": 5})]
    report = G.evaluate(records, corpus)
    assert report["bootstrap"]["heldout"] == ["h1", "h3"]
    assert report["bootstrap"]["missing"] == ["h2"]
    assert "skipped runs: h2" in report["tokens"]["reason"]
    assert report["tokens"]["verdict"] == "unknown"
    assert report["gate"]["verdict"] == "unknown", "a skipped heldout entry cannot pass the gate"
    # a skipped run is counted separately, never as a fail in an arm's pass rate
    for arm in ("B", "C"):
        heldout = report["arms"][arm]["heldout"]
        assert heldout["runs"] == 2 and heldout["skipped"] == 1
        assert heldout["pass_rate"] == 1.0
    assert "skipped" in G.format_summary(report)


def test_equal_token_totals_also_fail_the_gate():
    """The rule is C < B, not C <= B: equal totals cannot pass."""
    corpus = _corpus([("h1", "heldout")])
    same = {"source": "gateway", "prompt_tokens": 100, "completion_tokens": 10}
    records = [_rec("h1", "heldout", "B", True, usage=dict(same)),
               _rec("h1", "heldout", "C", True, usage=dict(same))]
    report = G.evaluate(records, corpus)
    assert report["tokens"]["verdict"] == "fail"
    assert report["gate"]["verdict"] == "fail"


def test_unmeasured_usage_makes_the_gate_unknown_never_pass():
    corpus = _corpus([("h1", "heldout")])
    records = [_rec("h1", "heldout", "B", True),
               _rec("h1", "heldout", "C", True, usage={"source": "unmeasured", "reason": "no token"})]
    report = G.evaluate(records, corpus)
    assert report["tokens"]["verdict"] == "unknown"
    assert report["gate"]["verdict"] == "unknown"
    assert "unmeasured" in report["tokens"]["reason"]
    # even a zero-looking unmeasured dict is not a number
    assert G.usage_tokens({"source": "unmeasured", "prompt_tokens": 0}) is None
    assert G.usage_tokens(None) is None
    assert G.usage_tokens({"source": "gateway", "prompt_tokens": 5, "completion_tokens": 5}) == 10


def test_gate_fails_on_pass_rate_even_when_tokens_drop():
    corpus = _corpus([("h1", "heldout"), ("h2", "heldout")])
    cheaper = {"source": "gateway", "prompt_tokens": 10, "completion_tokens": 5}
    records = [_rec("h1", "heldout", "B", True), _rec("h1", "heldout", "C", False, usage=cheaper),
               _rec("h2", "heldout", "B", True), _rec("h2", "heldout", "C", False, usage=cheaper)]
    report = G.evaluate(records, corpus)
    assert report["tokens"]["verdict"] == "ok"
    assert report["gate"]["verdict"] == "fail"
    assert report["bootstrap"]["lower"] < -G.EPSILON


def test_gate_report_shape_and_determinism():
    corpus = _corpus([("h1", "heldout"), ("h2", "heldout")])
    cheaper = {"source": "gateway", "prompt_tokens": 70, "completion_tokens": 10,
               "cache_read_tokens": 5}
    records = [_rec("h1", "heldout", "B", True), _rec("h1", "heldout", "C", True, usage=cheaper),
               _rec("h2", "heldout", "B", True), _rec("h2", "heldout", "C", True, usage=cheaper)]
    one = G.evaluate(records, corpus)
    two = G.evaluate(list(reversed(records)), corpus)
    assert one == two
    assert one["seed"] == G.BOOTSTRAP_SEED and one["epsilon"] == G.EPSILON
    for arm in ("A", "B", "C"):
        block = one["arms"][arm]
        assert {"mcp", "tuning", "heldout"} <= set(block)
        for split in ("tuning", "heldout"):
            assert {"runs", "pass", "pass_rate", "seconds", "tokens"} <= set(block[split])
    summary = G.format_summary(one)
    assert "gate: PASS" in summary and "bootstrap" in summary
    with pytest.raises(ValueError, match="unknown arm"):
        G.evaluate([{**records[0], "arm": "Z"}], corpus)
    with pytest.raises(ValueError, match="duplicate"):
        G.evaluate([records[0], records[0]], corpus)
    with pytest.raises(ValueError, match="boolean pass"):
        G.evaluate([{**records[0], "pass": "yes"}], corpus)


def test_epsilon_is_a_constant_not_configurable_via_cli_or_env(monkeypatch):
    assert G.EPSILON == 0.05
    ap_src = G.main
    # the entry surface never offers an --epsilon flag
    with pytest.raises(SystemExit):
        G.main(["--epsilon", "0.5", "--offline", "--entries", "c26-wp0"])
    monkeypatch.setenv("C26_EPSILON", "0.5")
    corpus = _corpus([("h1", "heldout")])
    records = [_rec("h1", "heldout", "B", True), _rec("h1", "heldout", "C", False)]
    report = G.evaluate(records, corpus)
    assert report["epsilon"] == 0.05
    assert G.paired_bootstrap([0], [1])["epsilon"] == 0.05
    assert G.EPSILON == 0.05  # env did not change it


# ---------------------------------------------------------------- offline matrix


def test_offline_matrix_2_entries_x_3_arms_completes_with_honest_unmeasured_usage(tmp_path):
    code = G.main(["--offline", "--entries", "c26-wp4,c26-wp0",
                   "--out", str(tmp_path / "gate.json"), "--workdir", str(tmp_path / "work")])
    assert code == 0
    report = json.loads((tmp_path / "gate.json").read_text(encoding="utf-8"))
    records = report["records"]
    assert len(records) == 6
    assert {(r["entry"], r["arm"]) for r in records} == {
        (e, a) for e in ("c26-wp4", "c26-wp0") for a in G.ARMS}
    for r in records:
        assert r["mode"] == "offline" and r["backend"] == "builtin" and r["model"] == "fake"
        assert isinstance(r["pass"], bool) and r["verdict"] in ("pass", "fail", "needs_review")
        assert r["pass"] is True, r  # the fake model follows the scripted fix
        assert isinstance(r["seconds"], (int, float)) and r["seconds"] >= 0
        assert r["usage"]["source"] == "unmeasured"   # honest: [usage] is off offline
        assert r["checks"] == [CHECK.replace("{py}", sys.executable)]
    # gate = unknown on tokens; pass rate says nothing is worse; verdict is never pass
    assert report["tokens"]["verdict"] == "unknown"
    assert report["gate"]["verdict"] == "unknown"
    assert report["bootstrap"]["point"] == 0.0
    # one stand-in repo per (entry, arm), all separate
    assert len({r["tid"] for r in records}) == 6


def test_offline_matrix_fails_loudly_when_the_worker_cannot_fix(tmp_path, monkeypatch):
    # sabotage: the scripted fix is wrong, so the worker never passes; records say so
    monkeypatch.setattr(G, "offline_steps", lambda: [
        {"call": "read", "args": {"spec": "calc.py"}}, {"call": "finish", "args": {"summary": "x"}}])
    code = G.main(["--offline", "--entries", "c26-wp1", "--arms", "A",
                   "--out", str(tmp_path / "g.json"), "--workdir", str(tmp_path / "w")])
    assert code == 0
    rec = json.loads((tmp_path / "g.json").read_text())["records"][0]
    assert rec["pass"] is False and rec["verdict"] != "pass"
    assert rec["usage"]["source"] == "unmeasured"


def test_offline_full_matrix_is_capable_and_deterministic(tmp_path):
    """The design says the offline mode must be able to complete all 10 x 3; run it once."""
    code = G.main(["--offline", "--out", str(tmp_path / "full.json"),
                   "--workdir", str(tmp_path / "w"), "--budget-minutes", "5",
                   "--resamples", "200"])
    assert code == 0
    report = json.loads((tmp_path / "full.json").read_text())
    assert len(report["records"]) == 30
    again = tmp_path / "full2.json"
    code = G.main(["--offline", "--out", str(again), "--workdir", str(tmp_path / "w2"),
                   "--resamples", "200"])
    assert code == 0
    other = json.loads(again.read_text())
    stress = lambda r: [{k: v for k, v in x.items() if k not in ("seconds", "tid")}
                        for x in r["records"]]
    assert stress(report) == stress(other), "same inputs must give the same records"
    assert report["gate"] == other["gate"] and report["bootstrap"] == other["bootstrap"]


# ---------------------------------------------------------------- real-run preparation


def _git_init(path, files: dict, message: str) -> str:
    path.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", message]):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env=env)
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True,
                          check=True).stdout.decode().strip()


def test_real_run_checkout_uses_base_ref_and_overlays_landed_tests(tmp_path):
    src = tmp_path / "src"
    base = _git_init(src, {"calc.py": "x = 1\n", ".gitignore": "__pycache__/\n"}, "base")
    landed = _git_init(src, {"tests/test_new.py": "def test_ok():\n    assert True\n"},
                       "slice landed")
    # later main moves on (and even rewrites the file): acceptance must come from landed_ref
    _git_init(src, {"tests/test_new.py": "def test_later():\n    assert False\n",
                    "later.py": "# later\n"}, "later")
    head_now = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"],
                              capture_output=True, check=True).stdout.decode().strip()
    assert not head_now.startswith(landed[:12])
    entry = _entry("slice", base_ref=base[:12], checks=["tests/test_new.py"])
    entry["landed_ref"] = landed[:12]
    prepared = G.prepare_entry_repo(src, entry, tmp_path / "prep")
    root = Path(prepared["root"])
    assert (root / "calc.py").read_text() == "x = 1\n"
    assert "test_ok" in (root / "tests" / "test_new.py").read_text()
    assert "test_later" not in (root / "tests" / "test_new.py").read_text()
    assert not (root / "later.py").exists()
    assert prepared["source_base"].startswith(base[:12])
    # the harness commit is HEAD of the fresh repo; that is what task create would use as base
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                          check=True).stdout.decode().strip()
    assert head == prepared["head"]
    # the acceptance tests are part of the harness commit, not a worker diff
    show = subprocess.run(["git", "-C", str(root), "show", "--name-only", "--format=", "HEAD"],
                          capture_output=True, text=True).stdout
    assert "tests/test_new.py" in show


def test_real_run_skips_an_entry_without_a_base_ref(tmp_path):
    src = tmp_path / "src"
    _git_init(src, {"calc.py": "x = 1\n"}, "base")
    entry = _entry("noground", base_ref=None)
    rec = G.run_real_entry(entry, "A", repo=src, workdir=tmp_path / "w", backend="builtin",
                           model="fake", config="[models.fake]\nbase_url = \"http://127.0.0.1:1/v1\"\n")
    assert rec["skipped"] and "no base_ref" in rec["skipped"]
    assert rec["pass"] is False and rec["usage"]["source"] == "unmeasured"


def _load_toml(text: str) -> dict:
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib
    return tomllib.loads(text)


def test_real_config_writes_usage_and_sandbox_but_never_a_key(tmp_path):
    cfg = G._real_config("builtin", "gw", base_url="http://127.0.0.1:9/v1", model_id="m",
                         key_env="C26_KEY_VAR", gateway_db="/tmp/gw.db")
    parsed = _load_toml(cfg)
    assert parsed["models"]["gw"]["base_url"] == "http://127.0.0.1:9/v1"
    assert parsed["models"]["gw"]["key_env"] == "C26_KEY_VAR"
    assert parsed["usage"] == {"enabled": True, "gateway_db": "/tmp/gw.db"}
    assert parsed["sandbox"]["mode"] == "policy"
    assert "sk-" not in cfg and "key =" not in cfg.replace("key_env", "")
    with pytest.raises(ValueError):
        G._real_config("builtin", "gw")
    # external backends may come without a builtin model block
    external = G._real_config("opencode", "fake/model", worker_config='[sandbox]\nmode = "policy"\n')
    assert "[models." not in external and external.count("[sandbox]") == 1


def test_missing_acceptance_file_is_skipped_not_invented(tmp_path):
    src = tmp_path / "src"
    base = _git_init(src, {"calc.py": "x = 1\n"}, "base")
    entry = _entry("nofile", base_ref=base[:12], checks=["tests/test_absent.py"])
    rec = G.run_real_entry(entry, "B", repo=src, workdir=tmp_path / "w", backend="builtin",
                           model="fake", config="[models.fake]\nbase_url = \"http://127.0.0.1:1/v1\"\n")
    assert rec["skipped"] and "test_absent.py" in rec["skipped"]


def test_preflight_requires_the_tests_to_fail_at_base(tmp_path):
    fails = tmp_path / "fails"
    _git_init(fails, {"tests/test_x.py": "def test_x():\n    assert False\n"}, "nope")
    proof = G.preflight_entry(fails, ["tests/test_x.py"], timeout=60)
    assert proof["ok"] is True and proof["results"][0]["exit"] not in (0, None)
    already = tmp_path / "already"
    _git_init(already, {"tests/test_x.py": "def test_x():\n    assert True\n"}, "done")
    proof = G.preflight_entry(already, ["tests/test_x.py"], timeout=60)
    assert proof["ok"] is False and "already passes" in proof["reason"]
    # a test that does not exist is a run, not a pass
    proof = G.preflight_entry(already, ["tests/absent.py"], timeout=60)
    assert proof["ok"] is True and proof["results"][0]["exit"] != 0


def test_real_run_skips_when_the_prepared_base_already_passes(tmp_path):
    src = tmp_path / "src"
    base = _git_init(src, {"calc.py": "x = 1\n", "tests/test_x.py": "def test_x():\n    assert True\n"},
                     "base")
    entry = _entry("done", base_ref=base[:12], checks=["tests/test_x.py"])
    rec = G.run_real_entry(entry, "A", repo=src, workdir=tmp_path / "w", backend="builtin",
                           model="fake", config="[models.fake]\nbase_url = \"http://127.0.0.1:1/v1\"\n")
    assert rec["skipped"] and "already passes" in rec["skipped"]
    assert rec["pass"] is False


# ---------------------------------------------------------------- CLI


def test_cli_help_and_input_validation():
    r = subprocess.run([sys.executable, "-m", "eval.c26_eval", "--help"], capture_output=True,
                       text=True, cwd=str(ROOT))
    assert r.returncode == 0
    for flag in ("--offline", "--entries", "--arms", "--out", "--repo", "--briefs-dir",
                 "--gateway-db"):
        assert flag in r.stdout
    assert "--epsilon" not in r.stdout
    with pytest.raises(SystemExit):
        G.main(["--offline", "--entries", "not-an-entry"])
    with pytest.raises(SystemExit):
        G.main(["--offline", "--arms", "A,Z"])
