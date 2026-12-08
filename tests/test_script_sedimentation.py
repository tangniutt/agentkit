# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Script sedimentation (contract-script-sedimentation.md): propose -> verify -> store -> run.

Covers the lifecycle, the edit-invalidates-verification rule, the production-failure
suspension rule, credential refusal and the sabotage control: a deliberately broken variant of
the demo script must FAIL its fixtures and be REFUSED storage.
"""

import json
from pathlib import Path

import pytest

from agentkit import scripts
from agentkit.core import Ctx
from agentkit.scripts import verify_script

# One small deterministic operation standing in for the real gateway check: given a health
# response, say whether it is healthy. Real fixtures below are actual probe results.
GOOD_SCRIPT = '''import json, sys
req = json.loads(sys.argv[1] if len(sys.argv) > 1 else "{}")
code = int(req.get("status", 0))
ok = code == 200
out = {"healthy": ok, "status": code, "action": "none" if ok else "restart"}
print(json.dumps(out))
if not ok and req.get("strict"):
    print("endpoint down", file=sys.stderr)
    sys.exit(1)
'''

# Sabotage control: plausible-looking but wrong (treats any answered probe as healthy).
BROKEN_SCRIPT = GOOD_SCRIPT.replace("ok = code == 200", "ok = code != 0")

FIXTURES = [
    {"name": "up-200", "kind": "success", "input": {"status": 200},
     "check": {"stdout": {"healthy": True, "status": 200, "action": "none"}}},
    {"name": "gateway-503", "edge": True, "kind": "success", "input": {"status": 503},
     "check": {"stdout": {"healthy": False, "action": "restart"}}},
    {"name": "probe-unreachable", "edge": True, "kind": "success", "input": {"status": 0},
     "check": {"stdout": {"healthy": False, "action": "restart"}}},
    {"name": "strict-failure-exits", "kind": "failure", "input": {"status": 502, "strict": True},
     "check": {"exit_nonzero": True, "stdout_contains": "restart"}},
]


def _write(repo, rel: str, text: str) -> Path:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _write_fixtures(repo, base: str, fixtures=None) -> Path:
    d = repo / base / "fixtures"
    d.mkdir(parents=True, exist_ok=True)
    for i, f in enumerate(fixtures if fixtures is not None else FIXTURES):
        (d / f"{i}-{f['name']}.json").write_text(json.dumps(f), encoding="utf-8")
    return d


def _propose(repo, script=GOOD_SCRIPT, fixtures=FIXTURES):
    src = _write(repo, "proposals/health.py", script)
    _write_fixtures(repo, "proposals", fixtures)
    return src


def _store(ak, repo, *extra):
    return ak("script", "store", "health", "--file", "proposals/health.py",
              "--purpose", "probe an endpoint and say whether it is healthy",
              "--input", "status:int", "--output", "healthy:bool", "--from", "t0123abcd", *extra)


# ---------------------------------------------------------------- lifecycle: verify -> store -> run


def test_verify_alone_stores_nothing_then_store_persists_metadata(ak, repo):
    _propose(repo)
    r = ak("script", "verify", "health", "--file", "proposals/health.py")
    assert r["ok"] and r["data"]["ok"] and not r["data"].get("stored")
    assert not (repo / ".agentkit" / "scripts" / "health" / "meta.json").exists()

    r = _store(ak, repo)
    assert r["ok"] and r["data"]["stored"] and r["data"]["status"] == "verified"
    meta = json.loads((repo / ".agentkit" / "scripts" / "health" / "meta.json").read_text())
    assert meta["name"] == "health" and meta["purpose"]
    assert meta["source_tasks"] == ["t0123abcd"]
    assert meta["verified_at"] and meta["verified_sha"] and meta["fixtures"]
    assert {f["kind"] for f in meta["fixtures"]} == {"success", "failure"}
    assert any(f["edge"] for f in meta["fixtures"])

    # fixtures and the script are code in the repo, copied into the registry
    sd = repo / ".agentkit" / "scripts" / "health"
    assert (sd / "script.py").read_text() == GOOD_SCRIPT
    assert len(list((sd / "fixtures").glob("*.json"))) == len(FIXTURES)


def test_run_is_direct_and_records_the_track_record(ak, repo):
    _propose(repo)
    assert _store(ak, repo)["ok"]
    r = ak("script", "run", "health", "--input", '{"status": 503}')
    assert r["ok"] and r["data"]["exit"] == 0 and r["data"]["tokens"] == 0
    assert r["data"]["output"] == {"healthy": False, "status": 503, "action": "restart"}

    r = ak("script", "show", "health")
    assert r["data"]["runs"] == 1 and r["data"]["failures"] == 0 and not r["data"]["stale"]
    listed = ak("script", "list")["data"]
    assert listed["total"] == 1 and listed["scripts"][0].startswith("health: verified")


def test_unverified_script_never_enters_the_registry(ak, repo):
    src = repo / "proposals" / "bad.py"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text('print("not json")\n', encoding="utf-8")
    d = repo / "proposals" / "fixtures"
    d.mkdir()
    (d / "f.json").write_text(json.dumps({"name": "up", "input": {}, "check": {"stdout": {"x": 1}}}), encoding="utf-8")

    r = ak("script", "store", "broken", "--file", "proposals/bad.py", "--purpose", "x")
    assert r["ok"] and not r["data"]["stored"] and r["data"]["status"] == "unverified"
    assert not (repo / ".agentkit" / "scripts" / "broken" / "meta.json").exists()
    assert ak("script", "list")["data"]["total"] == 0


def test_fixtures_must_include_success_failure_and_edge(ak, repo):
    only_success = [FIXTURES[0]]
    _propose(repo, fixtures=only_success)
    r = _store(ak, repo)
    assert r["ok"] and not r["data"]["stored"]
    problems = " ".join(r["data"]["verification"]["problems"])
    assert "failure fixture" in problems and "edge" in problems


# ---------------------------------------------------------------- sabotage control


def test_broken_variant_is_refused_storage(ak, repo):
    src = _write(repo, "proposals/health.py", BROKEN_SCRIPT)
    _write_fixtures(repo, "proposals")
    r = _store(ak, repo)
    assert r["ok"] and r["data"]["stored"] is False
    failed = [f for f in r["data"]["verification"]["fixtures"] if not f["ok"]]
    # the deliberate bug (a non-200 answer counted as healthy) is what the edge/failure checks catch
    assert failed and {f["name"] for f in failed} == {"gateway-503", "strict-failure-exits"}
    assert "healthy" in failed[0]["why"]
    assert not (repo / ".agentkit" / "scripts" / "health" / "meta.json").exists()


def test_a_check_identical_on_both_variants_is_not_evidence(repo):
    """Unit-level: the same fixture set passes GOOD and fails BROKEN, so it discriminates."""
    work = repo / "verify"
    assert verify_script(GOOD_SCRIPT, FIXTURES, work)["ok"]
    report = verify_script(BROKEN_SCRIPT, FIXTURES, work)
    assert not report["ok"]
    # a fixture set whose edge/failure cases cannot tell the two apart is not evidence: the
    # broken variant passes it, which is why it would be invalid for storage
    blind = [{"name": "up", "kind": "success", "input": {"status": 200}, "check": {"stdout": {"healthy": True}}},
             {"name": "edge-down", "kind": "success", "edge": True, "input": {"status": 0},
              "check": {"stdout": {"healthy": False}}},
             {"name": "fail-strict", "kind": "failure", "input": {"status": 0, "strict": True},
              "check": {"exit_nonzero": True}}]
    assert verify_script(GOOD_SCRIPT, blind, work)["ok"]
    assert verify_script(BROKEN_SCRIPT, blind, work)["ok"], "this set cannot detect the bug"


# ---------------------------------------------------------------- edit invalidates verification


def test_edit_invalidates_verification_and_blocks_the_next_run(ak, repo):
    _propose(repo)
    assert _store(ak, repo)["ok"]
    # a behaviour-preserving edit still changes the source hash, so verification is void
    _write(repo, "proposals/health_v2.py", GOOD_SCRIPT.replace("ok = code == 200", "ok = (code == 200)"))
    r = ak("script", "edit", "health", "--file", "proposals/health_v2.py")
    assert r["ok"] and r["data"]["status"] == "unverified"

    blocked = ak("script", "run", "health", "--input", '{"status": 200}')
    assert not blocked["ok"] and blocked["error"]["code"] == "AK-SCRIPT-UNVERIFIED"
    assert "changed since verification" in blocked["error"]["what"]
    assert ak("script", "show", "health")["data"]["stale"] is True

    # the edit clears the evidence: no verified_at until the fixtures pass again
    before = ak("script", "show", "health")["data"]
    assert "verified_at" not in before and before["status"] == "unverified"

    fixed = ak("script", "verify", "health")
    assert fixed["ok"] and fixed["data"]["stored"] is True
    show = ak("script", "show", "health")["data"]
    assert show["status"] == "verified" and not show["stale"] and show["verified_at"]
    assert show["verified_sha"] == show["code_sha"]
    assert ak("script", "run", "health", "--input", '{"status": 200}')["data"]["output"] == {
        "healthy": True, "status": 200, "action": "none"}


def test_verify_edit_that_breaks_fixtures_leaves_it_unverified(ak, repo):
    _propose(repo)
    assert _store(ak, repo)["ok"]
    _write(repo, "proposals/health_v3.py", BROKEN_SCRIPT)
    assert ak("script", "edit", "health", "--file", "proposals/health_v3.py")["ok"]
    r = ak("script", "verify", "health")
    assert r["ok"] and not r["data"]["ok"] and not r["data"].get("stored")
    assert ak("script", "run", "health", "--input", "{}")["error"]["code"] == "AK-SCRIPT-UNVERIFIED"


# ---------------------------------------------------------------- production failure suspends


def test_production_failure_suspends_until_review(ak, repo):
    _propose(repo)
    assert _store(ak, repo)["ok"]
    r = ak("script", "run", "health", "--input", '{"status": 500, "strict": true}')
    assert not r["ok"] and r["error"]["code"] == "AK-SCRIPT-FAILED"
    assert "suspended" in r["error"]["what"]

    show = ak("script", "show", "health")["data"]
    assert show["status"] == "suspended" and show["failures"] == 1
    hint = ak("script", "list", "--status", "suspended")["data"]
    assert hint["total"] == 1

    again = ak("script", "run", "health", "--input", '{"status": 200}')
    assert not again["ok"] and again["error"]["code"] == "AK-SCRIPT-SUSPENDED"

    resumed = ak("script", "resume", "health")
    assert resumed["ok"] and resumed["data"]["status"] == "verified"
    assert ak("script", "run", "health", "--input", '{"status": 200}')["ok"]


def test_suspend_command_then_resume_requires_passing_fixtures(ak, repo):
    _propose(repo)
    assert _store(ak, repo)["ok"]
    assert ak("script", "suspend", "health", "--reason", "under review")["data"]["reason"] == "under review"
    assert ak("script", "run", "health")["error"]["code"] == "AK-SCRIPT-SUSPENDED"

    # a suspension is not lifted by editing without proof
    _write(repo, "proposals/health_v4.py", BROKEN_SCRIPT)
    ak("script", "edit", "health", "--file", "proposals/health_v4.py")
    r = ak("script", "resume", "health")
    assert not r["ok"] and r["error"]["code"] == "AK-SCRIPT-UNVERIFIED"


# ---------------------------------------------------------------- credentials + grants


def test_script_that_touches_credentials_is_refused(ak, repo):
    leaky = GOOD_SCRIPT + '\nimport os\nKEY = os.environ["OPENAI_API_KEY"]\n'
    _write(repo, "proposals/leaky.py", leaky)
    _write_fixtures(repo, "proposals")
    r = ak("script", "store", "leaky", "--file", "proposals/leaky.py", "--purpose", "x")
    assert not r["ok"] and r["error"]["code"] == "AK-SCRIPT-SECRET"
    assert not (repo / ".agentkit" / "scripts" / "leaky").exists()


def test_grant_requires_a_verified_registry_entry(repo):
    with pytest.raises(Exception) as err:
        scripts.dispatch_script_grants({}, repo, ["health"])
    assert getattr(err.value, "code", "") == "AK-SCRIPT-UNKNOWN"

    src = _propose(repo)
    ctx = Ctx(root=repo, cwd=repo, config={}, run_id="test")
    from types import SimpleNamespace

    a = SimpleNamespace(name="health", file=str(src), purpose="probe", input=["status:int"], output=[],
                        from_=["t0123abcd"], fixtures=None, script_cmd="store")
    assert scripts.cmd_script(ctx, a).data["stored"] is True
    grants = scripts.dispatch_script_grants({}, repo, ["health"])
    assert grants[0]["script"] == "health" and grants[0]["granted_by"] == "dispatch" and grants[0]["sha256"]


def test_unknown_script_and_bad_names_are_stable_errors(ak, repo):
    r = ak("script", "show", "ghost")
    assert not r["ok"] and r["error"]["code"] == "AK-SCRIPT-UNKNOWN"
    r = ak("script", "show", "Bad Name")
    assert not r["ok"] and r["error"]["code"] == "AK-SCRIPT-NAME"


def test_script_manual_entries_exist_and_stay_small(ak, repo):
    assert ak("script", "list")["data"]["total"] == 0
    for words in (["script"], ["script", "store"], ["script", "run"]):
        r = ak("manual", *words)
        assert r["ok"] and r["data"]["commands"]
    sizes = ak("manual", "script")["_raw"]
    assert len(sizes) // 4 < 1900


# ---------------------------------------------------------------- acceptance demo: gateway health-check + restart

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "scripts" / "gateway-health"


def test_gateway_health_example_verifies_and_its_broken_variant_is_refused(tmp_path):
    fixtures = scripts._load_fixtures(EXAMPLE)
    kinds = {f.get("kind") for f in fixtures}
    assert kinds == {"success", "failure"} and any(f.get("edge") for f in fixtures)
    good = scripts.verify_script((EXAMPLE / "script.py").read_text(encoding="utf-8"), fixtures, tmp_path / "good")
    assert good["ok"], good
    bad = scripts.verify_script((EXAMPLE / "broken_no_wait.py").read_text(encoding="utf-8"), fixtures, tmp_path / "bad")
    assert not bad["ok"]
    failed = {r["name"] for r in bad["fixtures"] if not r["ok"]}
    assert "edge-slow-start" in failed, bad
    assert not scripts.secret_refusal((EXAMPLE / "script.py").read_text(encoding="utf-8"))
