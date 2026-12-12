# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Post-0.3.1 batch 2: the rolling per-model feedback table is RECORD ONLY.

Every test here is offline and synthetic: task records written as plain JSON plus a real SQLite
gateway file. Acceptance is a sabotage control -- on the pristine 0.3.1 tree there is no
``agentkit.model_ledger`` and no ``model-ledger`` command, so this module fails to import and
every test errors.

What is pinned down:
* the aggregation math (only an independently verified pass counts; infra is out of the rate but
  reported; unmeasured is counted and never enters the token math);
* the fixed infrastructure table, and its stated limit (pause/cooldown spans are not provable from
  a task record and the report says so);
* read-only behaviour: the gateway DB is byte-identical after the command and no files appear;
* JSON/human parity: the table is rendered from the same numbers the JSON rows carry.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

import pytest

from agentkit import model_ledger as L

START = 1_700_000_000
NOW = START + 40 * 86400          # inside the 30-day default? no: START is 40 days back, so use --days
MODEL = "fake"
COLUMNS = ("created_at", "token_name", "model_name", "prompt_tokens", "completion_tokens", "other")


def gateway_db(path: Path, rows: list, *, quota_column: bool = False) -> Path:
    """A real SQLite file shaped like the gateway's ``logs`` table (the WP0 subset)."""
    cols = list(COLUMNS) + (["quota"] if quota_column else [])
    types = {"created_at": "INTEGER", "prompt_tokens": "INTEGER", "completion_tokens": "INTEGER",
             "quota": "INTEGER"}
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE logs (" + ", ".join(f"{c} {types.get(c, 'TEXT')}" for c in cols) + ")")
    con.executemany("INSERT INTO logs (" + ",".join(cols) + ") VALUES (" +
                    ",".join("?" for _ in cols) + ")", rows)
    con.commit()
    con.close()
    return path


def task(root: Path, tid: str, *, model: str = MODEL, status: str = "done", verdict=None,
         error_code=None, created=None, ended=None, **extra) -> dict:
    rec = {"id": tid, "model": model, "status": status, "created": START + 100 if created is None else created,
           "usage_token": "gw-" + tid, "backend": "builtin"}
    if verdict is not None:
        rec["verdict"] = verdict
    if error_code is not None:
        rec["error_code"] = error_code
    if ended is not None:
        rec["ended"] = ended
    rec.update(extra)
    d = root / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True, exist_ok=True)
    (d / "task.json").write_text(json.dumps(rec), encoding="utf-8")
    return rec


def cfg(db: Path, *, enabled: bool = True) -> dict:
    return {"usage": {"enabled": enabled, "gateway_db": str(db)},
            "models": {"fake": {"base_url": "http://127.0.0.1:1/v1", "model": MODEL,
                                "key_env": "AK_USAGE_FAKE"}}}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- aggregation math


def test_only_an_independently_verified_pass_counts_and_infra_leaves_the_denominator(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [])
    # 6 dispatches: 2 verified passes, 1 capability fail, 1 infra (429), 1 pending (paused), 1 invalid
    task(root, "t000001", verdict="pass")
    task(root, "t000002", verdict="pass")
    task(root, "t000003", status="done", verdict="fail", error_code="AK-VERIFY-FAIL")
    task(root, "t000004", status="paused", error_code="AK-MODEL-429")
    task(root, "t000005", status="paused")                      # paused with no code: pending
    task(root, "t000006", status="done", verdict="invalid")      # AK-ENV-INVALID: a failure
    out = L.collect(root, cfg(db), days=3650, now=NOW)
    row = out["models"][0]
    assert row["dispatched"] == 6 and row["verified_pass"] == 2
    assert row["fail"] == 2 and row["infra"] == 1 and row["pending"] == 1
    assert row["infra_codes"] == {"AK-MODEL-429": 1}
    assert row["fail_codes"] == {"AK-VERIFY-FAIL": 1, "AK-ENV-INVALID": 1}
    # rate = pass / (dispatched - infra - pending) = 2 / 4
    assert row["denominator"] == 4 and row["pass_rate"] == 0.5
    assert out["totals"]["verified_pass"] == 2 and out["totals"]["pass_rate"] == 0.5


def test_needs_review_is_not_a_pass_and_boundaries_are_inclusive(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [])
    since = NOW - 30 * 86400
    task(root, "t000001", verdict="needs_review", error_code="AK-VERIFY-SUSPICIOUS", created=since)
    task(root, "t000002", verdict="pass", created=since)              # inclusive lower edge
    task(root, "t000003", verdict="pass", created=since - 1)          # one second too old
    out = L.collect(root, cfg(db), days=30, now=NOW)
    row = out["models"][0]
    assert row["dispatched"] == 2 and row["verified_pass"] == 1
    assert out["skipped"]["outside_window"] == 1
    assert row["pass_rate"] == 0.5          # needs_review is a failure, in the denominator


def test_a_done_task_without_a_verdict_is_a_failure_not_a_success(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [])
    task(root, "t000001", status="done", verdict=None)
    task(root, "t000002", status="done", verdict="pass")
    row = L.collect(root, cfg(db), days=3650, now=NOW)["models"][0]
    assert row["verified_pass"] == 1 and row["fail"] == 1
    assert row["fail_codes"] == {"no-verdict": 1}
    assert row["pass_rate"] == 0.5


def test_model_aliases_are_separate_rows_and_an_unreadable_record_is_skipped(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [])
    task(root, "t000001", model="alpha", verdict="pass")
    task(root, "t000002", model="beta", verdict="fail", error_code="AK-VERIFY-FAIL")
    bad = root / ".agentkit" / "tasks" / "t000003"
    bad.mkdir(parents=True)
    (bad / "task.json").write_text("{not json", encoding="utf-8")
    out = L.collect(root, cfg(db), days=3650, now=NOW)
    assert [m["model"] for m in out["models"]] == ["alpha", "beta"]
    assert out["models"][0]["pass_rate"] == 1.0
    assert out["models"][1]["pass_rate"] == 0.0
    assert out["skipped"]["no_created_time"] == 0    # an unreadable file is not counted as a task


def test_no_tasks_at_all_is_an_empty_ledger_not_an_error(tmp_path):
    out = L.collect(tmp_path / "missing", {}, days=30, now=NOW)
    assert out["models"] == [] and out["totals"]["dispatched"] == 0
    assert out["totals"]["pass_rate"] is None
    assert out["table"][0].startswith("model") and out["table"][-1].startswith("TOTAL")


# ---------------------------------------------------------------- tokens + unmeasured


def test_tokens_come_from_the_gateway_and_split_per_verified_pass(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [
        (START + 110, "gw-t000001", MODEL, 100, 40, '{"cache_tokens": 20}'),
        (START + 120, "gw-t000001", MODEL, 100, 10, '{"cache_tokens": 5}'),
        (START + 130, "gw-t000002", MODEL, 800, 200, '{"cache_tokens": 80}'),  # a failure, still spends
    ])
    task(root, "t000001", verdict="pass", ended=START + 200)
    task(root, "t000002", verdict="fail", error_code="AK-VERIFY-FAIL", ended=START + 200)
    row = L.collect(root, cfg(db), days=3650, now=NOW)["models"][0]
    tok = row["tokens"]
    assert tok["measured_tasks"] == 2 and tok["unmeasured_tasks"] == 0
    assert tok["prompt_tokens"] == 1000 and tok["completion_tokens"] == 250
    assert tok["cache_read_tokens"] == 105
    assert tok["cache_unknown_requests"] == 0
    per = row["per_pass"]
    assert per["prompt_tokens"] == 1000 and per["completion_tokens"] == 250
    assert per["cache_read_share"] == 0.105
    assert "quota" not in tok                    # the ledger has no quota column: unmeasured


def test_a_task_with_no_gateway_rows_is_unmeasured_counted_never_zero_filled(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [
        (START + 110, "gw-t000001", MODEL, 50, 10, None),
    ])
    task(root, "t000001", verdict="pass", ended=START + 200)
    task(root, "t000002", verdict="pass", ended=START + 200)        # no rows for this token
    row = L.collect(root, cfg(db), days=3650, now=NOW)["models"][0]
    assert row["verified_pass"] == 2
    assert row["tokens"]["measured_tasks"] == 1 and row["tokens"]["unmeasured_tasks"] == 1
    assert row["tokens"]["prompt_tokens"] == 50     # the unmeasured task adds nothing
    # 50 measured tokens across ALL passes: the divisor is every verified pass, never just the
    # measured ones (that would quietly inflate the number). The split is stated in the notes.
    assert row["per_pass"]["prompt_tokens"] == 25
    assert row["unmeasured_reasons"]


def test_an_unknown_model_id_is_unmeasured_with_the_reason_named(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [])
    task(root, "t000001", model="removed-alias", verdict="pass", ended=START + 200)
    out = L.collect(root, cfg(db), days=3650, now=NOW)
    row = out["models"][0]
    assert row["tokens"]["measured_tasks"] == 0 and row["tokens"]["unmeasured_tasks"] == 1
    assert row["per_pass"] is None
    assert any("gateway model id is unknown" in r for r in row["unmeasured_reasons"])
    assert out["gateway"]["unmeasured_tasks"] == 1 and out["gateway"]["reason"]


def test_usage_disabled_is_all_unmeasured_and_never_opens_anything(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = tmp_path / "gw.db"          # deliberately never created
    task(root, "t000001", verdict="pass")
    out = L.collect(root, cfg(db, enabled=False), days=3650, now=NOW)
    row = out["models"][0]
    assert row["tokens"] == {"measured_tasks": 0, "unmeasured_tasks": 1}
    assert row["per_pass"] is None
    assert out["gateway"]["enabled"] is False and out["gateway"]["reason"]
    assert not db.exists()


def test_a_quota_column_is_summed_when_the_ledger_has_one(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [
        (START + 110, "gw-t000001", MODEL, 100, 10, None, 3),
        (START + 120, "gw-t000001", MODEL, 100, 10, None, 5),
    ], quota_column=True)
    task(root, "t000001", verdict="pass", ended=START + 200)
    row = L.collect(root, cfg(db), days=3650, now=NOW)["models"][0]
    assert row["tokens"]["quota"] == 8
    assert row["per_pass"]["quota"] == 8


# ---------------------------------------------------------------- the stated limits


def test_every_report_states_what_a_task_record_cannot_prove(tmp_path):
    out = L.collect(tmp_path / "r", {}, days=30, now=NOW)
    text = " ".join(out["notes"])
    assert "record only" in text and "cooldown" in text
    assert "box pause/cooldown spans" in text and "whether a dead worker had edited" in text
    assert "AK-ENV-INVALID" in text and "unmeasured" in text


def test_the_infrastructure_table_is_closed_and_every_code_is_explained():
    for code, why in L.INFRA.items():
        assert code.startswith("AK-") and why
    # capability codes stay in the denominator (worker fault), not in the infra table
    assert "AK-VERIFY-FAIL" not in L.INFRA and "AK-ENV-INVALID" not in L.INFRA
    assert "AK-MODEL-429" in L.INFRA and "AK-MODEL-UNAVAILABLE" in L.INFRA


# ---------------------------------------------------------------- read only


def test_the_gateway_database_and_the_tree_are_untouched(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [
        (START + 110, "gw-t000001", MODEL, 100, 10, '{"cache_tokens": 3}'),
    ])
    task(root, "t000001", verdict="pass", ended=START + 200)
    before_db = (sha(db), db.stat().st_mtime_ns)
    before_files = sorted(p.relative_to(root) for p in root.rglob("*"))
    L.collect(root, cfg(db), days=3650, now=NOW)
    assert (sha(db), db.stat().st_mtime_ns) == before_db, "the ledger must only be read"
    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before_files, "nothing may be written"
    # and a run with no .agentkit at all creates none
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    L.collect(fresh, {}, days=30, now=NOW)
    assert not (fresh / ".agentkit").exists()


# ---------------------------------------------------------------- JSON / human parity


def test_the_table_renders_the_same_numbers_as_the_json(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    db = gateway_db(tmp_path / "gw.db", [
        (START + 110, "gw-t000001", MODEL, 100, 40, '{"cache_tokens": 10}'),
        (START + 120, "gw-t000003", MODEL, 60, 20, None),
    ])
    task(root, "t000001", verdict="pass", ended=START + 200)
    task(root, "t000002", verdict="fail", error_code="AK-VERIFY-FAIL", ended=START + 200)
    task(root, "t000003", status="paused", error_code="AK-MODEL-429")
    out = L.collect(root, cfg(db), days=3650, now=NOW)
    row = out["models"][0]
    table = out["table"]
    assert table[0].split()[:4] == ["model", "dispatched", "pass", "rate"]
    row_cells = table[2].split()
    assert row_cells[0] == row["model"]
    assert int(row_cells[1]) == row["dispatched"] and int(row_cells[2]) == row["verified_pass"]
    assert row_cells[3] == "50.0%" and row["pass_rate"] == 0.5
    assert int(row_cells[4]) == row["infra"] and int(row_cells[6]) == row["tokens"]["unmeasured_tasks"]
    total = table[-1].split()
    assert total[0] == "TOTAL" and int(total[1]) == out["totals"]["dispatched"]
    assert total[3] == "50.0%" and out["totals"]["pass_rate"] == 0.5


def test_a_rate_with_no_evidence_prints_a_dash_not_a_zero(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    task(root, "t000001", status="paused", error_code="AK-MODEL-429")
    task(root, "t000002", status="paused")
    out = L.collect(root, cfg(tmp_path / "gw.db"), days=3650, now=NOW)
    row = out["models"][0]
    assert row["pass_rate"] is None and row["per_pass"] is None
    assert out["table"][2].split()[3] == "-"


# ---------------------------------------------------------------- the command


def _cli(tmp_path, ak, *args, env=None):
    return ak("model-ledger", *args, env=env)


def test_the_command_prints_the_ledger_and_rejects_a_bad_window(repo, ak):
    out = _cli(repo, ak)
    assert out["ok"] and out["data"]["days"] == 30 and "table" in out["data"]
    out = _cli(repo, ak, "--days", "7")
    assert out["ok"] and out["data"]["days"] == 7
    out = _cli(repo, ak, "--days", "0")
    assert not out["ok"] and out["error"]["code"] == "AK-USAGE"
    # collect() validates its own days too, so the library entry point cannot be called with 0
    with pytest.raises(L.AKError) as e:
        L.collect(repo, {}, days=0)
    assert e.value.code == "AK-USAGE"


def test_the_command_reads_task_records_on_disk(repo, ak, monkeypatch):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    task(repo, "t000001", model="alpha", verdict="pass")
    task(repo, "t000002", model="alpha", verdict="fail", error_code="AK-VERIFY-FAIL")
    out = _cli(repo, ak, "--days", "3650")
    assert out["ok"]
    row = out["data"]["models"][0]
    assert row["model"] == "alpha" and (row["dispatched"], row["verified_pass"]) == (2, 1)


def test_the_command_is_classified_read_only_for_config():
    """A broken config must not block it: the ledger only reads what is on disk."""
    from agentkit.cli import _config_command_is_read_only, build_parser

    a = build_parser().parse_args(["model-ledger"])
    assert _config_command_is_read_only(a) is True


def test_the_command_is_not_a_different_existing_name():
    """`feedback` already exists (C-04 issue drafting); the ledger must not reuse it."""
    from agentkit.cli import build_parser

    parser = build_parser()
    sub = next(x for x in parser._actions if isinstance(x, __import__("argparse")._SubParsersAction))
    assert "model-ledger" in sub.choices
    assert "model_ledger" not in sub.choices
    assert "feedback" in sub.choices


def test_human_output_is_the_table_with_the_same_numbers_inside_the_data(repo):
    """`--human` prints `data.table` and the caveats; the JSON `data.table` carries the numbers."""
    import os
    import subprocess
    import sys

    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
           "AGENTKIT_USER_CONFIG_SNAPSHOT": "{}"}
    task(repo, "t000001", model="alpha", verdict="pass")
    task(repo, "t000002", model="alpha", verdict="fail", error_code="AK-VERIFY-FAIL")
    p = subprocess.run([sys.executable, "-m", "agentkit", "model-ledger", "--days", "3650", "--human"],
                       cwd=str(repo), capture_output=True, text=True, encoding="utf-8", env=env)
    assert p.returncode == 0, p.stderr[-400:]
    lines = p.stdout.splitlines()
    assert lines[0].startswith("model  dispatched") and lines[2].startswith("alpha")
    assert "50.0%" in lines[2]
    assert lines[-1].startswith("- a handed-off task")
    assert "window: last 3650 days" in p.stdout and "record only" in p.stdout
    # and the JSON path carries the identical table
    j = subprocess.run([sys.executable, "-m", "agentkit", "model-ledger", "--days", "3650"],
                       cwd=str(repo), capture_output=True, text=True, encoding="utf-8", env=env)
    data = json.loads(j.stdout)["data"]
    assert data["table"][:3] == lines[:3]
    assert data["models"][0]["model"] == "alpha" and data["models"][0]["pass_rate"] == 0.5
