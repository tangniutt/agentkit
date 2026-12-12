# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP4, part B: the fixed seven-field completion report, one definition, three consumers.

The structure lives in ``agentkit/report.py``. These tests pin its contract (types, empty-value
rules, parse/degrade behaviour), its survival through ``compact_report``/``report.json``, and the
two producer paths (builtin transcript, external free text) — offline, no model, no network.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentkit import report as R
from agentkit import tasks
from agentkit.core import dumps
from agentkit.report import FIELDS

sys.path.insert(0, str(Path(__file__).parent))
from conftest import git  # noqa: E402

CHECK = f"{sys.executable} -m pytest -q -p no:cacheprovider tests"


# ---------------------------------------------------------------- the definition


def test_the_structure_has_exactly_the_seven_contract_fields():
    s = R.structure(status="done")
    assert tuple(f for f in FIELDS) == ("status", "changed_files", "commands_run", "checks",
                                        "dead_ends", "open_questions", "next_step")
    assert set(s) == set(FIELDS)
    R.validate(s)                                    # the empty structure is valid by construction


def test_empty_value_rules_are_explicit_not_invented():
    s = R.structure()
    assert s["status"] == "unknown"                  # never an empty string
    assert s["changed_files"] == [] and s["commands_run"] == [] and s["checks"] == []
    assert s["dead_ends"] == [] and s["open_questions"] == [] and s["next_step"] == ""
    # an optional key can never hold made-up content
    assert all(v in ([], "", "unknown") or not v for k, v in s.items() if k in FIELDS)


def test_commands_run_entries_always_carry_an_exit_code_key():
    s = R.structure(commands_run=[{"cmd": "pytest", "exit": 0}, {"cmd": "sleep 999", "exit": None}])
    assert all("exit" in c for c in s["commands_run"])
    # a command string without an observable exit is explicit None, not a guessed 0
    s2 = R.structure(commands_run=["pytest"])
    assert s2["commands_run"] == [{"cmd": "pytest", "exit": None}]


@pytest.mark.parametrize("bad", [
    {"status": ""},
    {"changed_files": "calc.py"},
    {"commands_run": [{"cmd": "x", "exit": "zero"}]},
    {"checks": ["not-a-dict"]},
])
def test_validate_rejects_a_malformed_structure(bad):
    s = R.structure(status="done")
    s.update(bad)
    with pytest.raises(ValueError):
        R.validate(s)
    assert not R.is_valid(s)


def test_validate_rejects_a_missing_field():
    s = R.structure(status="done")
    del s["next_step"]
    with pytest.raises(ValueError, match="missing field"):
        R.validate(s)


# ---------------------------------------------------------------- parse / degrade


def test_builtin_style_labeled_text_parses_where_possible():
    text = ("status: done\n"
            "changed_files: calc.py, tests/test_calc.py\n"
            "commands_run:\n- pytest -> 0\n- python -m pytest -q -> 1\n"
            "checks:\n"
            "dead_ends: patched the test first, then reverted\n"
            "open_questions: does mul need the same fix?\n"
            "next_step: run the full suite")
    s = R.parse(text)
    assert s["status"] == "done"
    assert s["changed_files"] == ["calc.py", "tests/test_calc.py"]
    assert s["commands_run"] == [{"cmd": "pytest", "exit": 0}, {"cmd": "python -m pytest -q", "exit": 1}]
    assert s["dead_ends"] == ["patched the test first", "then reverted"]
    assert s["open_questions"] == ["does mul need the same fix?"]
    assert s["next_step"] == "run the full suite"
    R.validate(s)


def test_json_text_parses():
    text = "```json\n" + json.dumps({"status": "done", "changed_files": ["calc.py"],
                                      "commands_run": [{"cmd": "pytest", "exit": 0}],
                                      "dead_ends": [], "open_questions": [], "next_step": "ship"}) + "\n```"
    s = R.parse(text)
    assert s["status"] == "done" and s["next_step"] == "ship"
    assert s["commands_run"] == [{"cmd": "pytest", "exit": 0}]


def test_free_text_that_is_not_structured_degrades_to_raw_not_to_invented_fields():
    text = "I fixed the sign bug and the tests pass now. Nothing else was needed."
    s = R.parse(text)
    R.validate(s)                                    # still a valid structure
    assert s["status"] == "unknown"
    assert s["changed_files"] == [] and s["commands_run"] == [] and s["dead_ends"] == []
    assert s["raw"] == text                          # nothing lost
    # every required field the text did not supply is reported as degraded, never invented
    assert {"status", "changed_files", "commands_run"} <= set(s["degraded"])


def test_partial_text_fills_only_what_it_states_and_keeps_the_rest_in_raw():
    text = "Fixed the bug.\nnext_step: run tests\ndead_ends: tried a regex rewrite"
    s = R.parse(text)
    assert s["next_step"] == "run tests" and s["dead_ends"] == ["tried a regex rewrite"]
    assert s["changed_files"] == []                  # absent, not guessed from the prose
    assert "degraded" in s and "raw" in s


def test_a_stated_absence_is_an_empty_list_not_an_item_called_none():
    """A worker writing ``dead_ends: none`` means "there were none"; it is never a dead end."""
    s = R.parse("dead_ends: none\nopen_questions: (none)\nnext_step: n/a\nchanged_files: none")
    assert s["dead_ends"] == [] and s["open_questions"] == []
    assert s["next_step"] == "" and s["changed_files"] == []
    # and a real list is untouched
    assert R.parse("dead_ends: tried X, then Y")["dead_ends"] == ["tried X", "then Y"]


def test_transcript_commands_fill_commands_run_without_overriding_the_text():
    tr = [{"cmd": "pytest", "exit": 0}, {"cmd": "ruff check", "exit": 2}]
    s = R.parse("status: done", transcript_commands=tr)
    assert s["commands_run"] == tr
    given = R.parse("commands_run:\n- pytest -> 0", transcript_commands=tr)
    assert given["commands_run"] == [{"cmd": "pytest", "exit": 0}]


def test_an_empty_claim_is_a_valid_structure_not_an_error():
    s = R.parse("")
    R.validate(s)
    assert s["status"] == "unknown" and s["changed_files"] == []


# ---------------------------------------------------------------- compact preservation


def _rich():
    return R.structure(
        status="needs_review",
        changed_files=[f"src/module_{i}.py" for i in range(30)],
        commands_run=[{"cmd": f"python -m pytest tests/test_{i}.py -q", "exit": i % 2} for i in range(15)],
        checks=[{"cmd": "pytest", "result": "fail", "why": "assert 1 == 2 in test_add"} for _ in range(6)],
        dead_ends=[f"approach {i} did not work" for i in range(10)],
        open_questions=[f"question {i} about the design" for i in range(10)],
        next_step="x" * 400)


def test_compact_keeps_all_seven_fields_even_when_everything_overflows():
    out = R.compact(_rich())
    assert set(out) >= set(FIELDS)
    assert out["status"] == "needs_review"
    # the short fallback is still all seven keys
    floor = R.compact(_rich(), items=0, item_chars=0, cmd_chars=0)
    assert set(floor) >= set(FIELDS)


def test_compact_trims_but_never_drops_under_a_measured_room():
    value = _rich()
    for room in (1200, 800, 500, 300, 160):
        cand = R.fits(value, room, size=len)
        assert set(cand) >= set(FIELDS), room
        # the values that survive are prefixes/truncations of real ones, never invented
        assert all(any(p.startswith(x.rstrip("…")) for p in value["changed_files"]) for x in cand["changed_files"])


def test_handover_carries_all_seven_into_the_resume_zone_shape():
    h = R.handover(_rich())
    assert h["files_changed"] and h["next_step"] and h["blockers"] and h["status"] == "needs_review"


def test_resume_zone_can_carry_the_structure_forward():
    """WP6 consumer check: report.handover -> resumepack.render needs no new WP6 code.

    The seven fields map onto the keys ``resumepack.render`` already prints (files_changed,
    next_step, blockers, status); the structural fields that do not fit its line format
    (commands_run, checks) are the WP6 gap -- they stay in ``report.json`` and WP6 reads them
    from there when it builds the downstream brief. ``test_..._commands`` below pins that the
    two fields genuinely are not carried by render(), so this is honest, not asserted away."""
    from agentkit import resumepack

    text = resumepack.render(R.handover(_rich()))
    assert text.startswith("RESUME PACK")
    assert "last outcome: needs_review" in text
    assert "next step" in text and "approach 0 did not work" in text   # dead_ends ride as blockers
    # Gap statement (WP6 must read these from report.json, not from the resume text):
    assert "commands_run" not in text and "pytest" not in text


# ---------------------------------------------------------------- end-to-end: report.json


def _repo(repo):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n.agentkit/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()


def _task(repo, base, claim="", worker_status="submitted"):
    tid = "t123abc"
    wt = repo / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-q", "-b", f"agentkit/{tid}", str(wt), base)
    acceptance = {"checks": [CHECK], "allow": [], "baseline_must_fail": True}
    task = {
        "id": tid, "goal": "fix add", "checks": [CHECK], "allow": [], "model": "fake", "tier": "low",
        "budget": {"tokens": 1000, "usd": 0, "minutes": 5}, "hash": "h", "base": base,
        "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "status": "verifying",
        "worker_status": worker_status, "created": 1, "rounds": 1, "tokens": 10, "usd": 0.0,
        "acceptance": acceptance, "acceptance_sha256": tasks._acceptance_sha(acceptance), "claim": claim,
    }
    d = repo / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")
    return tid, wt, d


def test_builtin_worker_summary_parses_into_the_structure(repo):
    base = _repo(repo)
    tid, wt, d = _task(repo, base, claim="status: done\nnext_step: ship the fix\n"
                                         "commands_run:\n- pytest -> 0")
    (d / "transcript.jsonl").write_text("\n".join(json.dumps(m) for m in [
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "run",
                                                                       "arguments": json.dumps({"command": "pytest"})}}]},
        {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"ok": True, "data": {"exit_code": 0}})},
    ]) + "\n", encoding="utf-8")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    h = rep["handover"]
    R.validate(h)
    assert h["status"] == "submitted"
    assert h["changed_files"] == ["calc.py"]
    assert {"status", "changed_files", "commands_run", "checks", "dead_ends", "open_questions", "next_step"} <= set(h)
    assert h["commands_run"] == [{"cmd": "pytest", "exit": 0}]


def test_builtin_transcript_is_authoritative_when_the_text_has_no_command_table(repo):
    base = _repo(repo)
    tid, wt, d = _task(repo, base, claim="done")
    (d / "transcript.jsonl").write_text("\n".join(json.dumps(m) for m in [
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "run",
                                                                       "arguments": json.dumps({"command": "pytest -q"})}}]},
        {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"ok": True, "data": {"exit_code": 0}})},
        {"role": "assistant", "tool_calls": [{"id": "c2", "function": {"name": "run",
                                                                       "arguments": json.dumps({"command": "ruff"})}}]},
        {"role": "tool", "tool_call_id": "c2", "content": json.dumps({"ok": True, "data": {"exit_code": 2}})},
    ]) + "\n", encoding="utf-8")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    assert rep["handover"]["commands_run"] == [{"cmd": "pytest -q", "exit": 0}, {"cmd": "ruff", "exit": 2}]


def test_external_free_text_parses_where_possible_and_degrades_otherwise(repo):
    base = _repo(repo)
    tid, wt, _d = _task(repo, base, claim="Fixed add() and the tests pass.")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    h = rep["handover"]
    R.validate(h)
    assert h["raw"] == "Fixed add() and the tests pass."       # nothing lost
    assert h["status"] == "submitted"                          # the worker status is known
    assert h["dead_ends"] == [] and h["open_questions"] == []   # never invented


def test_report_json_carries_the_structure_and_round_trips(repo):
    base = _repo(repo)
    tid, wt, d = _task(repo, base, claim="status: done\nnext_step: ship")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    tasks.verify_task(repo, tid)
    stored = json.loads((d / "report.json").read_text(encoding="utf-8"))
    assert R.is_valid(stored["handover"])
    assert stored["handover"]["next_step"] == "ship"
    assert stored["handover"]["changed_files"] == ["calc.py"]


def test_compact_report_preserves_all_seven_within_report_chars(repo):
    base = _repo(repo)
    tid, wt, _d = _task(repo, base, claim="status: done\nchanged_files: calc.py, tests/test_calc.py\n"
                                         "commands_run:\n- pytest -> 0\ndead_ends: none\n"
                                         "open_questions: none\nnext_step: ship")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    out, truncated = tasks.compact_report(rep)
    assert len(dumps(out)) <= tasks.REPORT_CHARS
    h = out["handover"]
    assert set(h) >= set(FIELDS)
    assert h["status"] and h["changed_files"] and h["commands_run"] and h["next_step"] == "ship"


def test_compact_report_view_never_loses_a_field_when_checks_are_huge(repo):
    base = _repo(repo)
    tid, wt, _d = _task(repo, base, claim="status: done\nnext_step: ship")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    rep = tasks.verify_task(repo, tid)
    rep["cost"] = {f"k{i}": "v" * 40 for i in range(40)}       # force the base view to overflow
    out, _trunc = tasks.compact_report(rep)
    assert set(out["handover"]) >= set(FIELDS)
    assert out["handover"]["status"] == "submitted"


def test_task_report_includes_all_seven_fields(ak, repo, fake):
    """Through the CLI: ``agentkit task report`` renders the seven fields, trimmed."""
    from test_m2_tasks import FIX, create, project, wait

    project(repo, ak, fake, cfg='[sandbox]\nmode = "policy"\n')
    fake.add("[WP4REP]", FIX)
    tid = create(ak, "fix add [WP4REP]", "--backend", "builtin", "--model", "fake")
    wait(ak, tid)
    view = ak("task", "report", tid)["data"]
    assert set(view["handover"]) >= set(FIELDS)
    full = ak("task", "report", tid, "--details", budget=8000)["data"]
    assert R.is_valid(full["handover"])
