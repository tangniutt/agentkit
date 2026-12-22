# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""The checker logic of ``eval/e2e_joints.py``: statuses, formatting, selection and exit codes.

The joints themselves run for real in ``python -m eval.e2e_joints`` (a real dispatch against a
scripted model server). Here only the *checker* is pinned down, with the subprocess boundary
mocked, so a regression in the runner shows up in the normal test suite in milliseconds:

  * a joint that returns is PASS, a JointFailed is FAIL, a JointSkipped is SKIP, and anything
    else is a FAIL with its traceback tail (never a crash of the runner);
  * one FAIL makes the process exit nonzero, SKIP does not;
  * --only/--skip select in registry order and a typo cannot silently run nothing;
  * the CLI helper turns a non-JSON answer into a loud joint failure instead of a retry loop.
"""
import json
import subprocess
from pathlib import Path

import pytest

from eval import e2e_joints as E


# ------------------------------------------------------------------ run_joint statuses


def test_a_returning_joint_is_a_pass_with_its_detail():
    r = E.run_joint("ok", lambda ctx: "did the thing", {})
    assert r["status"] == E.PASS and r["detail"] == "did the thing"
    assert r["joint"] == "ok" and r["seconds"] >= 0


def test_a_joint_failure_is_a_fail_not_a_crash():
    def broken(ctx):
        E.need(False, "the worktree is empty")
    r = E.run_joint("b", broken, {})
    assert r["status"] == E.FAIL and "the worktree is empty" in r["detail"]


def test_an_unexpected_exception_fails_with_its_traceback_tail():
    def boom(ctx):
        return {}["missing"]
    r = E.run_joint("boom", boom, {})
    assert r["status"] == E.FAIL
    assert "KeyError" in r["detail"]


def test_a_skip_is_not_a_failure():
    def skip(ctx):
        raise E.JointSkipped("no gateway on this host")
    r = E.run_joint("s", skip, {})
    assert r["status"] == E.SKIP and "no gateway" in r["detail"]


def test_a_slow_joint_fails_the_budget():
    def slow(ctx):
        E.time.sleep(0.05)
        return "eventually"
    r = E.run_joint("slow", slow, {}, timeout=0.01)
    assert r["status"] == E.FAIL and "exceeded" in r["detail"]


# ------------------------------------------------------------------ formatting and exit code


def _rows():
    return [{"joint": "config", "status": E.PASS, "detail": "ok", "seconds": 0.1},
            {"joint": "patch", "status": E.FAIL, "detail": "empty patch\nsecond line",
             "seconds": 0.2},
            {"joint": "metering", "status": E.SKIP, "detail": "no gateway", "seconds": 0.0}]


def test_every_joint_gets_exactly_one_line_and_a_summary():
    text = E.format_results(_rows())
    lines = text.splitlines()
    assert lines[0].startswith("PASS") and "config" in lines[0]
    assert lines[1].startswith("FAIL") and "patch" in lines[1]
    assert lines[2].strip().startswith("second line")   # detail continuation
    assert "SKIP" in text
    assert "1 passed, 1 failed, 1 skipped" in text and "3 joints" in text


def test_one_fail_makes_the_run_nonzero_and_skip_alone_does_not():
    assert E.exit_code(_rows()) == 1
    clean = [{"joint": "a", "status": E.PASS, "detail": "", "seconds": 0},
             {"joint": "b", "status": E.SKIP, "detail": "no gateway", "seconds": 0}]
    assert E.exit_code(clean) == 0


# ------------------------------------------------------------------ selection


def test_only_and_skip_select_in_registry_order():
    chosen = E.select_joints(["patch", "config"], [])
    assert [n for n, _ in chosen] == ["config", "patch"]
    chosen = E.select_joints([], ["dispatch"])
    assert "dispatch" not in [n for n, _ in chosen]
    assert len(chosen) == len(E.JOINTS) - 1


def test_a_typo_cannot_silently_run_nothing():
    with pytest.raises(SystemExit):
        E.select_joints(["patсh"], [])
    with pytest.raises(SystemExit):
        E.select_joints([], E.JOINT_NAMES)


def test_the_registry_covers_all_thirteen_joints():
    assert len(E.JOINTS) == 13
    assert [n for n, _ in E.JOINTS] == E.JOINT_NAMES
    assert E.JOINT_NAMES[:3] == ["config", "brief-lint", "dispatch"]


# ------------------------------------------------------------------ CLI helper (mocked subprocess)


def test_the_cli_helper_fails_loudly_on_non_json(tmp_path, monkeypatch):
    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "Traceback: boom", "")

    monkeypatch.setattr(E.subprocess, "run", fake_run)
    with pytest.raises(E.JointFailed) as e:
        E.agentkit(tmp_path, "status", "--json")
    assert "printed no JSON" in str(e.value)


def test_the_cli_helper_parses_json_and_survives_a_timeout(tmp_path, monkeypatch):
    def ok_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "data": {}}), "")

    monkeypatch.setattr(E.subprocess, "run", ok_run)
    assert E.agentkit(tmp_path, "status")["ok"] is True

    def slow_run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(E.subprocess, "run", slow_run)
    with pytest.raises(E.JointFailed) as e:
        E.agentkit(tmp_path, "status")
    assert "timed out" in str(e.value)


def test_wait_done_polls_until_the_task_finishes(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] < 2:
            return {"ok": True, "data": {"done": False}}
        return {"ok": True, "data": {"done": True, "tasks": [{"status": "done"}]}}

    monkeypatch.setattr(E, "agentkit", fake)
    assert E.wait_done(tmp_path, "t1", env={})["status"] == "done"
    assert calls["n"] == 2


def test_wait_done_gives_up_with_a_clear_message(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "agentkit", lambda *a, **k: {"ok": True, "data": {"done": False}})
    with pytest.raises(E.JointFailed) as e:
        E.wait_done(tmp_path, "t1", env={}, timeout=0.05)
    assert "did not finish" in str(e.value)


def test_a_worker_that_cannot_import_agentkit_skips_dispatch(tmp_path, monkeypatch):
    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "No module named agentkit")

    monkeypatch.setattr(E.subprocess, "run", fake_run)
    assert E.worker_importable()[0] is False
    ctx = {"tmp": tmp_path, "repo": tmp_path, "env": {}}
    assert E.run_joint("dispatch", E.joint_dispatch, ctx)["status"] == E.SKIP


# ------------------------------------------------------------------ joints that need no subprocess


def test_dependent_joints_skip_when_dispatch_did_not_run():
    ctx = {"tmp": Path("/tmp"), "repo": Path("/tmp"), "env": {}}
    for fn in (E.joint_worker_edit, E.joint_acceptance, E.joint_patch):
        r = E.run_joint("dep", fn, ctx)
        assert r["status"] == E.SKIP, (fn.__name__, r)


def test_infra_retry_joint_retries_once_and_pair_excludes():
    assert "retried once" in E.joint_infra_retry({})


def test_checkpoint_joint_round_trips(tmp_path):
    assert "torn" in E.joint_checkpoint({"tmp": str(tmp_path)})


def test_bare_arm_joint_extracts_and_keeps_the_prompt_clean():
    assert "extracted" in E.joint_bare_arm({})


def test_classify_joint_maps_codes():
    assert "stable" in E.joint_classify({})


def test_dashboard_joint_keeps_the_payload_shape():
    assert "host-neutral" in E.joint_dashboard({})


def test_config_and_lint_joints_work_on_a_written_config(tmp_path):
    root = tmp_path / "repo"
    (root / ".agentkit").mkdir(parents=True)
    (root / ".agentkit" / "config.toml").write_text(
        '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake-model"\n'
        'key_env = "FAKE_KEY"\n\n[sandbox]\nmode = "policy"\n', encoding="utf-8")
    assert "sandbox policy" in E.joint_config({"repo": root})
    assert "warning" in E.joint_brief_lint({"repo": root})


# ------------------------------------------------------------------ main() wiring


def _stub_main(monkeypatch, joints, ctx=None):
    monkeypatch.setattr(E, "build_ctx", lambda tmp: ctx or {"tmp": tmp, "repo": tmp, "env": {}})
    monkeypatch.setattr(E, "JOINTS", joints)
    monkeypatch.setattr(E, "JOINT_NAMES", [n for n, _ in joints])


def test_main_exits_zero_when_every_joint_passes(monkeypatch, tmp_path, capsys):
    _stub_main(monkeypatch, [("a", lambda ctx: "fine"), ("b", lambda ctx: "fine too")])
    assert E.main(["--keep"]) == 0
    out = capsys.readouterr().out
    assert "2 passed, 0 failed, 0 skipped" in out


def test_main_exits_nonzero_on_the_first_fail(monkeypatch, capsys):
    def bad(ctx):
        E.need(False, "patch is empty")
    _stub_main(monkeypatch, [("a", lambda ctx: "fine"), ("b", bad)])
    assert E.main(["--keep"]) == 1
    assert "patch is empty" in capsys.readouterr().out


def test_main_writes_the_json_report_and_stops_the_server(monkeypatch, tmp_path):
    stopped = {"n": 0}

    class Server:
        def stop(self):
            stopped["n"] += 1

    ctx = {"tmp": tmp_path, "repo": tmp_path, "env": {}, "server": Server()}
    _stub_main(monkeypatch, [("a", lambda c: "fine")], ctx=ctx)
    out = tmp_path / "results.json"
    assert E.main(["--json", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["failed"] == 0 and data["joints"][0]["status"] == E.PASS
    assert stopped["n"] == 1


def test_main_list_prints_the_joints(capsys):
    assert E.main(["--list"]) == 0
    printed = capsys.readouterr().out.split()
    assert printed == E.JOINT_NAMES
