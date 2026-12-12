# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP0: per-task usage read from the local new-api gateway log, read-only and never estimated.

The gateway is the source of truth (one row per request). Attribution is the gateway token name
plus the model name plus the task's time window. Anything the gateway cannot answer is
``{"source": "unmeasured", "reason": ...}`` — never a guess. All tests are offline.
"""
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentkit import config as C
from agentkit import report as R
from agentkit import tasks
from agentkit.report import FIELDS

sys.path.insert(0, str(Path(__file__).parent))
from conftest import AK, git  # noqa: E402

PY = sys.executable
CHECK = f"{PY} -m pytest -q -p no:cacheprovider tests"
START = 1_700_000_000
END = START + 1000
MODEL = "fake"
# assembled at runtime so no scanner mistakes the fixture for a real credential
FAKE_KEY = "fk" + "-" + "wp0" + "9" * 24

COLUMNS = ("created_at", "token_name", "model_name", "prompt_tokens", "completion_tokens",
           "channel_id", "other")


@pytest.fixture
def U():
    """The module under test, imported per test so a missing module fails its own test only."""
    from agentkit import usage as module

    return module


def gateway_db(path: Path, rows: list, *, table: bool = True) -> Path:
    """A real SQLite file with the gateway's ``logs`` column subset."""
    con = sqlite3.connect(path)
    if table:
        con.execute("CREATE TABLE logs (created_at INTEGER, token_name TEXT, model_name TEXT, "
                    "prompt_tokens INTEGER, completion_tokens INTEGER, channel_id INTEGER, other TEXT)")
        con.executemany("INSERT INTO logs (" + ",".join(COLUMNS) + ") VALUES (" +
                        ",".join("?" for _ in COLUMNS) + ")", rows)
    con.commit()
    con.close()
    return path


def _cfg(repo: Path, text: str) -> None:
    p = repo / ".agentkit" / "config.toml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- aggregation


def test_two_tasks_with_distinct_tokens_never_cross_contaminate(tmp_path, U):
    db = gateway_db(tmp_path / "gw.db", [
        (START + 10, "gw-a", MODEL, 100, 40, 1, '{"cache_tokens": 30}'),
        (START + 20, "gw-a", MODEL, 50, 10, 1, None),
        (START + 15, "gw-b", MODEL, 7, 3, 1, '{"cache_tokens": 2}'),
        (START + 30, "gw-c", MODEL, 999, 999, 1, None),           # another task, same window
        (START + 40, "gw-a", "other-model", 888, 888, 1, None),    # same token, other model
    ])
    a = U.task_usage(db, token_name="gw-a", model_name=MODEL, start_epoch=START, end_epoch=END)
    b = U.task_usage(db, token_name="gw-b", model_name=MODEL, start_epoch=START, end_epoch=END)
    assert a["source"] == b["source"] == "gateway"
    assert (a["requests"], a["prompt_tokens"], a["completion_tokens"]) == (2, 150, 50)
    assert (b["requests"], b["prompt_tokens"], b["completion_tokens"]) == (1, 7, 3)
    assert a["cache_read_tokens"] == 30 and b["cache_read_tokens"] == 2


def test_cache_tokens_come_from_other_and_unknown_ones_are_counted_not_guessed(tmp_path, U):
    rows = [
        (START + 1, "gw", MODEL, 1, 1, 1, '{"cache_tokens": 11}'),
        (START + 2, "gw", MODEL, 1, 1, 1, '{"cache_tokens": 4, "provider": "x"}'),
        (START + 3, "gw", MODEL, 1, 1, 1, None),                   # missing
        (START + 4, "gw", MODEL, 1, 1, 1, "not json"),             # invalid
        (START + 5, "gw", MODEL, 1, 1, 1, '{"provider": "x"}'),     # lacks the key
        (START + 6, "gw", MODEL, 1, 1, 1, '{"cache_tokens": "12"}'),  # wrong type
        (START + 7, "gw", MODEL, 1, 1, 1, '{"cache_tokens": null}'),
    ]
    db = gateway_db(tmp_path / "gw.db", rows)
    out = U.task_usage(db, token_name="gw", model_name=MODEL, start_epoch=START, end_epoch=END)
    assert out["source"] == "gateway" and out["requests"] == 7
    assert out["cache_read_tokens"] == 15
    assert out["cache_unknown_requests"] == 5
    assert out["prompt_tokens"] == 7 and out["completion_tokens"] == 7


def test_task_window_starts_at_create_and_covers_every_resume(U):
    record = {"created": START, "started": START + 500, "status": "running"}   # resumed once
    assert U.task_window(record, end_epoch=START + 900) == (START, START + 900)
    assert U.task_window({"started": START}, end_epoch=START + 10) == (START, START + 10)
    assert U.task_window({"created": "soon"}, end_epoch=START) == (None, None)
    assert U.task_window({"created": START}, end_epoch=START - 5) == (START, START)   # end never precedes start


def test_window_boundaries_are_respected(tmp_path, U):
    db = gateway_db(tmp_path / "gw.db", [
        (START - 1, "gw", MODEL, 1, 1, 1, None),
        (START, "gw", MODEL, 2, 2, 1, None),        # inclusive start
        (END, "gw", MODEL, 4, 4, 1, None),          # inclusive end
        (END + 1, "gw", MODEL, 8, 8, 1, None),
    ])
    out = U.task_usage(db, token_name="gw", model_name=MODEL, start_epoch=START, end_epoch=END)
    assert out["requests"] == 2 and out["prompt_tokens"] == 6 and out["completion_tokens"] == 6


# ---------------------------------------------------------------- failure paths: unmeasured


def test_missing_database_is_unmeasured_and_never_created(tmp_path, U):
    missing = tmp_path / "nope.db"
    out = U.task_usage(missing, token_name="gw", model_name=MODEL, start_epoch=START, end_epoch=END)
    assert out["source"] == "unmeasured" and out["reason"]
    assert "requests" not in out and "prompt_tokens" not in out
    assert not missing.exists()


def test_schema_mismatch_is_unmeasured(tmp_path, U):
    db = gateway_db(tmp_path / "gw.db", [], table=False)
    out = U.task_usage(db, token_name="gw", model_name=MODEL, start_epoch=START, end_epoch=END)
    assert out["source"] == "unmeasured" and out["reason"]


def test_missing_attribution_key_is_unmeasured(tmp_path, U):
    db = gateway_db(tmp_path / "gw.db", [(START + 1, "gw", MODEL, 1, 1, 1, None)])
    base = {"token_name": "gw", "model_name": MODEL, "start_epoch": START, "end_epoch": END}
    for override in ({"token_name": ""}, {"model_name": ""}, {"model_name": None},
                     {"start_epoch": None}, {"end_epoch": "soon"},
                     {"start_epoch": END, "end_epoch": START}):
        out = U.task_usage(db, **{**base, **override})
        assert out["source"] == "unmeasured" and out["reason"], override


def test_read_only_aggregation_leaves_the_file_untouched(tmp_path, U):
    db = gateway_db(tmp_path / "gw.db", [(START + 1, "gw", MODEL, 9, 4, 1, '{"cache_tokens": 3}')])
    os.chmod(db, 0o444)
    before = (db.read_bytes(), db.stat().st_mtime_ns, sorted(p.name for p in tmp_path.iterdir()))
    out = U.task_usage(db, token_name="gw", model_name=MODEL, start_epoch=START, end_epoch=END)
    assert out["source"] == "gateway" and out["prompt_tokens"] == 9
    after = (db.read_bytes(), db.stat().st_mtime_ns, sorted(p.name for p in tmp_path.iterdir()))
    assert after == before, "aggregation must only read the gateway database"


def test_a_directory_is_unmeasured_not_a_crash(tmp_path, U):
    out = U.task_usage(tmp_path, token_name="gw", model_name=MODEL, start_epoch=START, end_epoch=END)
    assert out["source"] == "unmeasured" and out["reason"]


def test_the_connection_is_opened_read_only_by_uri(tmp_path, U):
    """The proof that no write is ever attempted is the connection itself: URI ``mode=ro``."""
    db = gateway_db(tmp_path / "gw.db", [(START + 1, "gw", MODEL, 9, 4, 1, None)])
    seen = []
    real = sqlite3.connect

    def spy(*args, **kwargs):
        seen.append((args, kwargs))
        return real(*args, **kwargs)

    import agentkit.usage as module

    original = module.sqlite3.connect
    module.sqlite3.connect = spy
    try:
        out = U.task_usage(db, token_name="gw", model_name=MODEL, start_epoch=START, end_epoch=END)
    finally:
        module.sqlite3.connect = original
    assert out["source"] == "gateway"
    assert len(seen) == 1
    (args, kwargs), = seen
    assert "mode=ro" in args[0] and kwargs.get("uri") is True


# ---------------------------------------------------------------- config


def test_usage_config_defaults_and_validation(monkeypatch):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    assert C.config_problems({"usage": {"enabled": False, "gateway_db": ""}}) == []
    assert C.config_problems({"usage": {"enabled": True, "gateway_db": "/tmp/gw.db"}}) == []
    assert C.config_problems({"usage": {"enabled": "yes"}})
    assert C.config_problems({"usage": {"gateway_db": 5}})
    assert C.config_problems({"usage": 5})
    assert C.usage_settings({}) == {"enabled": False, "gateway_db": ""}
    assert C.usage_settings({"usage": {"enabled": "yes"}}) == {"enabled": False, "gateway_db": ""}


# ---------------------------------------------------------------- verify_task wiring


def _repo(repo: Path, usage_cfg: str = "") -> str:
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n.agentkit/\n", encoding="utf-8")
    if usage_cfg:
        _cfg(repo, usage_cfg)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()


def _task(repo: Path, base: str, tid: str = "t0a1b2c", **extra) -> tuple[str, Path, Path]:
    wt = repo / ".agentkit" / "worktrees" / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-q", "-b", f"agentkit/{tid}", str(wt), base)
    acceptance = {"checks": [CHECK], "allow": [], "baseline_must_fail": False}
    task = {
        "id": tid, "goal": "fix add", "checks": [CHECK], "allow": [], "model": MODEL, "tier": "low",
        "budget": {"tokens": 1000, "usd": 0, "minutes": 5}, "hash": "h", "base": base,
        "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "status": "verifying",
        "worker_status": "submitted", "created": time.time() - 300, "rounds": 1, "tokens": 10, "usd": 0.0,
        "acceptance": acceptance, "acceptance_sha256": tasks._acceptance_sha(acceptance), "claim": "done",
    }
    task.update(extra)
    d = repo / ".agentkit" / "tasks" / tid
    d.mkdir(parents=True)
    (d / "task.json").write_text(json.dumps(task), encoding="utf-8")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    return tid, wt, d


def _usage_cfg(db: Path, enabled: bool = True, extra: str = "") -> str:
    # a builtin model named "fake" whose gateway id is also "fake" (the alias is resolved at verify)
    return (f"[usage]\nenabled = {'true' if enabled else 'false'}\n"
            f"gateway_db = {json.dumps(str(db))}\n"
            '[models.fake]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "fake"\n'
            f'key_env = "AK_USAGE_FAKE"\n{extra}')


def test_verify_writes_gateway_numbers_for_the_task_window(repo, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    now = int(time.time())
    db = gateway_db(tmp_path / "gw.db", [
        (now - 200, "gw-task-a", MODEL, 120, 30, 1, '{"cache_tokens": 40}'),
        (now - 100, "gw-task-a", MODEL, 80, 20, 1, '{"cache_tokens": 10}'),
        (now - 150, "gw-task-b", MODEL, 500, 500, 1, None),       # other task, same window/model
        (now + 600, "gw-task-a", MODEL, 777, 777, 1, None),       # after verify: excluded
    ])
    base = _repo(repo, _usage_cfg(db))
    tid, _wt, d = _task(repo, base, usage_token="gw-task-a")
    rep = tasks.verify_task(repo, tid)
    u = rep["usage"]
    assert u["source"] == "gateway"
    assert (u["requests"], u["prompt_tokens"], u["completion_tokens"]) == (2, 200, 50)
    assert u["cache_read_tokens"] == 50 and u["cache_unknown_requests"] == 0
    assert u["token"] == "gw-task-a" and u["model"] == MODEL
    stored = json.loads((d / "report.json").read_text(encoding="utf-8"))
    assert stored["usage"] == u
    assert rep["verdict"] == "pass"          # accounting never changes the verdict


def test_verify_attributes_by_the_model_id_the_gateway_saw_not_the_alias(repo, monkeypatch, tmp_path):
    """The task record stores the AgentKit alias; the gateway logs ``spec.model_id``."""
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    now = int(time.time())
    db = gateway_db(tmp_path / "gw.db", [
        (now - 100, "gw-alias", "vendor/model-id", 60, 6, 1, None),
        (now - 100, "gw-alias", "alias-name", 900, 900, 1, None),   # the alias is not what was sent
    ])
    model_cfg = ('\n[models.alias-name]\nbase_url = "http://127.0.0.1:1/v1"\n'
                 'model = "vendor/model-id"\nkey_env = "AK_USAGE_KEY"\n')
    base = _repo(repo, _usage_cfg(db) + model_cfg)
    tid, _wt, _d = _task(repo, base, model="alias-name", usage_token="gw-alias")
    u = tasks.verify_task(repo, tid)["usage"]
    assert u["source"] == "gateway" and u["model"] == "vendor/model-id"
    assert (u["requests"], u["prompt_tokens"], u["completion_tokens"]) == (1, 60, 6)


def test_a_handoff_sums_every_model_the_record_remembers(repo, monkeypatch, tmp_path):
    """Same token, same window; the earlier model's rows are still this task's usage."""
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    now = int(time.time())
    db = gateway_db(tmp_path / "gw.db", [
        (now - 100, "gw-handoff", "first/model", 40, 4, 1, None),
        (now - 50, "gw-handoff", "second/model", 60, 6, 1, None),
    ])
    history = [{"from": "first/model", "to": "second/model", "reason": "429", "at": now - 60}]
    base = _repo(repo, _usage_cfg(db))
    tid, _wt, _d = _task(repo, base, usage_token="gw-handoff", backend="claude_code",
                         model="second/model", model_history=history, created=now - 300)
    u = tasks.verify_task(repo, tid)["usage"]
    assert u["source"] == "gateway"
    assert (u["requests"], u["prompt_tokens"], u["completion_tokens"]) == (2, 100, 10)
    assert u["models"] == ["second/model", "first/model"]
    assert u["model"] == "second/model"


def test_gateway_model_for_an_external_backend_is_the_recorded_model():
    cfg = {}
    t = {"backend": "claude_code", "model": "claude-sonnet-5-5"}
    assert tasks._gateway_models(cfg, t) == ["claude-sonnet-5-5"]


def test_an_unresolvable_builtin_alias_is_unmeasured_never_queried_verbatim():
    """The alias was never sent to the gateway, so querying it could match another model's rows."""
    t = {"backend": "builtin", "model": "removed-alias", "usage_token": "gw", "created": START}
    assert tasks._gateway_models({}, t) is None
    out = tasks._task_usage({}, t, {"gateway_db": "/nonexistent.db"}, end_epoch=START + 10)
    assert out["source"] == "unmeasured" and "model id" in out["reason"]


def test_disabled_usage_leaves_report_and_config_untouched(repo, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    now = int(time.time())
    db = gateway_db(tmp_path / "gw.db", [(now - 100, "gw-task-a", MODEL, 1, 1, 1, None)])
    base = _repo(repo, _usage_cfg(db, enabled=False))
    tid, _wt, d = _task(repo, base, usage_token="gw-task-a")
    rep = tasks.verify_task(repo, tid)
    assert "usage" not in rep
    stored = json.loads((d / "report.json").read_text(encoding="utf-8"))
    assert "usage" not in stored
    assert stored["handover"]["status"]


def test_enabled_without_a_token_is_unmeasured_and_verify_still_runs(repo, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    db = gateway_db(tmp_path / "gw.db", [])
    base = _repo(repo, _usage_cfg(db))
    tid, _wt, _d = _task(repo, base)                 # no usage_token on the record
    rep = tasks.verify_task(repo, tid)
    assert rep["usage"]["source"] == "unmeasured"
    assert rep["verdict"] == "pass" and rep["handover"]["status"] == "submitted"


def test_enabled_with_a_missing_database_is_unmeasured_and_verify_still_runs(repo, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    base = _repo(repo, _usage_cfg(tmp_path / "never-created.db"))
    tid, _wt, _d = _task(repo, base, usage_token="gw-task-a")
    rep = tasks.verify_task(repo, tid)
    assert rep["usage"]["source"] == "unmeasured" and rep["usage"]["reason"]
    assert rep["verdict"] == "pass"
    assert not (tmp_path / "never-created.db").exists()


def test_secret_material_never_reaches_report_events_or_logs(repo, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTKIT_USER_CONFIG_SNAPSHOT", "{}")
    monkeypatch.setenv("NEW_API_KEY", FAKE_KEY)
    now = int(time.time())
    db = gateway_db(tmp_path / "gw.db", [
        (now - 100, "gw-task-a", MODEL, 10, 5, 1,
         json.dumps({"cache_tokens": 2, "api_key": FAKE_KEY, "authorization": "Bearer " + FAKE_KEY})),
    ])
    base = _repo(repo, _usage_cfg(db, extra=f"api_key = {json.dumps(FAKE_KEY)}\n"))
    tid, _wt, d = _task(repo, base, usage_token="gw-task-a")
    rep = tasks.verify_task(repo, tid)
    assert rep["usage"]["source"] == "gateway" and rep["usage"]["cache_read_tokens"] == 2
    haystacks = [(d / "report.json").read_text(encoding="utf-8"),
                 (repo / ".agentkit" / "tasks" / tid / "task.json").read_text(encoding="utf-8")]
    log_dir = repo / ".agentkit" / "logs"
    for p in list(log_dir.glob("*")) + list((repo / ".agentkit").glob("events*.jsonl")):
        if p.is_file():
            haystacks.append(p.read_text(encoding="utf-8", errors="replace"))
    assert not any(FAKE_KEY in text for text in haystacks), "token key material leaked into a record"


# ---------------------------------------------------------------- compact view


def test_compact_report_carries_a_one_line_usage_summary():
    rep = {"verdict": "pass", "checks": [], "changed": [], "suspicious": [], "cost": {},
           "handover": R.structure(status="done"),
           "usage": {"source": "gateway", "token": "gw", "model": MODEL,
                     "window": {"start": START, "end": END}, "requests": 3, "prompt_tokens": 100,
                     "completion_tokens": 20, "cache_read_tokens": 30, "cache_unknown_requests": 1}}
    out, _trunc = tasks.compact_report(rep)
    assert out["usage"] == {"source": "gateway", "requests": 3, "prompt": 100, "completion": 20,
                            "cache_read": 30, "cache_unknown": 1}
    assert set(out["handover"]) >= set(FIELDS)


def test_compact_report_shows_unmeasured_without_numbers():
    rep = {"verdict": "pass", "checks": [], "changed": [], "suspicious": [], "cost": {},
           "handover": R.structure(status="done"),
           "usage": {"source": "unmeasured", "reason": "gateway database not found"}}
    out, _trunc = tasks.compact_report(rep)
    assert out["usage"] == {"source": "unmeasured", "reason": "gateway database not found"}
    assert set(out["handover"]) >= set(FIELDS)


# ---------------------------------------------------------------- CLI: --usage-token


def _project(repo: Path, ak: AK) -> None:
    ak.env["AGENTKIT_USER_CONFIG_SNAPSHOT"] = "{}"
    ak.env["FAKE_KEY"] = "x"
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n.agentkit/\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    r = ak("model", "add", "fake", "--base-url", "http://127.0.0.1:1/v1", "--key-env", "FAKE_KEY")
    assert r["ok"], r


def _append(repo: Path, text: str) -> None:
    p = repo / ".agentkit" / "config.toml"
    p.write_text(p.read_text(encoding="utf-8").rstrip("\n") + "\n" + text + "\n", encoding="utf-8")


def test_cli_records_only_the_token_name(repo, ak):
    _project(repo, ak)
    _append(repo, '[sandbox]\nmode = "policy"\n[tasks]\nconcurrency = 1\n')
    r = ak("task", "create", "probe [USAGE]", "--check", "true", "--backend", "builtin",
           "--model", "fake", "--usage-token", "gw-task-a", "--budget-minutes", "1")
    assert r["ok"], r
    t = tasks.load(repo, r["data"]["id"])
    assert t["usage_token"] == "gw-task-a"
    ak("task", "cancel", r["data"]["id"])


def test_cli_without_the_flag_leaves_the_record_unchanged(repo, ak):
    _project(repo, ak)
    _append(repo, '[sandbox]\nmode = "policy"\n[tasks]\nconcurrency = 1\n')
    r = ak("task", "create", "probe [NOPTOKEN]", "--check", "true", "--backend", "builtin",
           "--model", "fake", "--budget-minutes", "1")
    assert r["ok"], r
    t = tasks.load(repo, r["data"]["id"])
    assert "usage_token" not in t
    ak("task", "cancel", r["data"]["id"])


def test_generated_worker_config_is_byte_identical_with_usage_present_but_disabled(repo, ak, tmp_path):
    _project(repo, ak)
    _append(repo, '[sandbox]\nmode = "policy"\n[run]\ntimeout = 5\n[tasks]\nconcurrency = 1\n')
    first = ak("task", "create", "probe [CFG1]", "--check", "true", "--backend", "builtin",
               "--model", "fake", "--budget-minutes", "1")
    assert first["ok"], first
    wt1 = repo / tasks.load(repo, first["data"]["id"])["worktree"]
    before = (wt1 / ".agentkit" / "config.toml").read_bytes()
    ak("task", "cancel", first["data"]["id"])

    _append(repo, f"[usage]\nenabled = false\ngateway_db = {json.dumps(str(tmp_path / 'gw.db'))}\n")
    second = ak("task", "create", "probe [CFG2]", "--check", "true", "--backend", "builtin",
                "--model", "fake", "--budget-minutes", "1")
    assert second["ok"], second
    wt2 = repo / tasks.load(repo, second["data"]["id"])["worktree"]
    after = (wt2 / ".agentkit" / "config.toml").read_bytes()
    ak("task", "cancel", second["data"]["id"])
    assert after == before
    assert "usage" not in after.decode("utf-8")
