"""Regression tests for GitHub issue #100 (round-6 redaction audit).

Policy:
1. Data artifacts are never substring-rewritten.  ``patch.diff``, ``brief.json``,
   supervisor intent/queue paths, result ``next``, and recorded repo/runs paths
   stay byte-exact even when an env secret-named value >= 8 chars is a common
   word.  An exact known process API key in a data artifact is not silently
   rewritten: status carries an explicit ``artifact_secret_detected`` warning.
   Log/free-text surfaces (status detail, events, trajectory) still redact exact
   known-secret values.
2. Positional/header rules do not corrupt ordinary code with no secret present.
3. Credentials in unmistakable log positions (Authorization Bearer, X-Auth-Token,
   Private-Token, API-key assignments) are redacted even when short.
"""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path

import pytest

from conftest import base_env, make_repo, run_cli, wait_terminal, write_stub
from agentkit import runner, supervisor
from agentkit import store as st

COMMON_SECRETS = {
    "POSTGRES_PASSWORD": "postgres",
    "DEV_TOKEN": "12345678",
    "LOCAL_TOKEN": "localhost",
    "CHANGE_TOKEN": "changeme",
}
FAKE_KEY = "FAKE_issue100_process_api_key_not_real"


@pytest.fixture(autouse=True)
def _clean_redaction_env(monkeypatch):
    for name in list(os.environ):
        if (
            st.is_secret_env_name(name)
            or name in st.PROXY_ENV_NAMES
            or name == "AGENTKIT_API_BASE"
        ):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(st, "_PROCESS_API_KEY", None)
    monkeypatch.setattr(st, "_PROCESS_API_KEY_BUF", None)


def _set_common_secrets(monkeypatch) -> None:
    for name, value in COMMON_SECRETS.items():
        monkeypatch.setenv(name, value)


# ---------------------------------------------------------------------------
# 1. Data artifacts are byte-exact; log surfaces still redact exact secrets.
# ---------------------------------------------------------------------------


def test_env_secret_common_words_are_redacted_in_free_text(monkeypatch):
    _set_common_secrets(monkeypatch)
    text = "postgres 12345678 localhost changeme ordinary"
    out = st.redact_text(text)
    for value in COMMON_SECRETS.values():
        assert value not in out, (value, out)
    assert "ordinary" in out


def test_data_artifacts_stay_byte_exact_under_common_word_env_secrets(tmp_path, monkeypatch):
    _set_common_secrets(monkeypatch)

    runs_dir = tmp_path / "postgres-runs" / "localhost-run"
    run_dir = runs_dir / "r1"
    run_dir.mkdir(parents=True)

    patch_bytes = (
        "diff --git a/notes.txt b/notes.txt\n"
        "--- a/notes.txt\n"
        "+++ b/notes.txt\n"
        "@@ -0,0 +1,4 @@\n"
        "+POSTGRES_PASSWORD=postgres\n"
        "+HOST=localhost\n"
        "+TOKEN=12345678\n"
        "+FLAG=changeme\n"
    ).encode("utf-8")
    brief_obj = {
        "run_id": "r1",
        "repo": str(tmp_path / "postgres-repo"),
        "worktree": str(tmp_path / "postgres-worktree"),
        "task": "fix postgres on localhost with 12345678 and changeme",
        "key": "job-postgres-12345678",
    }
    brief_bytes = (json.dumps(brief_obj, sort_keys=True) + "\n").encode("utf-8")
    next_cmd = f"agentkit run result r1 --runs-dir {shlex.quote(str(runs_dir))}"
    status_obj = {
        "run_id": "r1",
        "state": "done",
        "reason": "done",
        "next": next_cmd,
        "repo": str(tmp_path / "postgres-repo"),
        "path": str(run_dir / "patch.diff"),
        "patch": str(run_dir / "patch.diff"),
        "files": ["postgres.py", "localhost.txt"],
        "detail": "leaked postgres 12345678 localhost changeme in free text",
    }
    event_obj = {
        "seq": 1,
        "kind": "terminal",
        "reason": "leaked postgres 12345678 localhost changeme",
        "next": next_cmd,
        "paths": {"status": str(run_dir / "status.json"), "patch": str(run_dir / "patch.diff")},
    }
    trajectory = json.dumps(
        {"task": "postgres 12345678 localhost changeme", "note": "ordinary"}
    )
    worker_log = "worker saw postgres 12345678 localhost changeme\n"

    (run_dir / "patch.diff").write_bytes(patch_bytes)
    (run_dir / "brief.json").write_bytes(brief_bytes)
    (run_dir / "status.json").write_text(json.dumps(status_obj), encoding="utf-8")
    (run_dir / "events.jsonl").write_text(
        json.dumps(event_obj, separators=(",", ":")) + "\n", encoding="utf-8"
    )
    (run_dir / "trajectory.json").write_text(trajectory, encoding="utf-8")
    (run_dir / "worker.log").write_text(worker_log, encoding="utf-8")

    st.scrub_run_files(run_dir)

    # Data artifacts are never rewritten.
    assert (run_dir / "patch.diff").read_bytes() == patch_bytes
    assert (run_dir / "brief.json").read_bytes() == brief_bytes

    # Structured data fields stay exact; free-text log fields are redacted.
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    assert status["next"] == next_cmd
    assert status["repo"] == str(tmp_path / "postgres-repo")
    assert status["path"] == str(run_dir / "patch.diff")
    assert status["patch"] == str(run_dir / "patch.diff")
    assert status["files"] == ["postgres.py", "localhost.txt"]
    for value in COMMON_SECRETS.values():
        assert value not in status["detail"], (value, status["detail"])

    event = json.loads((run_dir / "events.jsonl").read_text(encoding="utf-8").strip())
    assert event["next"] == next_cmd
    assert event["paths"] == {
        "status": str(run_dir / "status.json"),
        "patch": str(run_dir / "patch.diff"),
    }
    for value in COMMON_SECRETS.values():
        assert value not in event["reason"], (value, event["reason"])

    for name in ("trajectory.json", "worker.log"):
        text = (run_dir / name).read_text(encoding="utf-8")
        for value in COMMON_SECRETS.values():
            assert value not in text, (name, value, text)


def test_end_to_end_common_word_env_secrets_keep_artifacts_and_next_exact(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "postgres-repo")
    runs_dir = tmp_path / "postgres-runs"
    stub = write_stub(
        tmp_path,
        [
            "echo POSTGRES_PASSWORD=postgres > notes.txt",
            "echo HOST=localhost >> notes.txt",
            "echo TOKEN=12345678 >> notes.txt",
            "echo FLAG=changeme >> notes.txt",
            "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
        ],
    )
    env = base_env(
        {
            **COMMON_SECRETS,
            "AGENTKIT_STUB_TRANSCRIPT": str(stub),
        }
    )
    args = [
        "run",
        "start",
        "--repo",
        str(repo),
        "--task",
        "fix postgres on localhost with 12345678 and changeme",
        "--runs-dir",
        str(runs_dir),
        "--key",
        "job-postgres-12345678",
    ]
    rc, out, _, err = run_cli(args, env=env)
    assert rc == 0, (out, err)
    run_id = out["run_id"]
    assert str(runs_dir) in out["next"]

    # Same-key second start returns the same run_id and launches nothing new.
    rc2, out2, _, err2 = run_cli(args, env=env)
    assert rc2 == 0, (out2, err2)
    assert out2["run_id"] == run_id

    final = wait_terminal(runs_dir, run_id, env)
    assert final["state"] == "done", final
    assert final["next"] == f"agentkit run result {shlex.quote(run_id)}{st.runs_dir_flag(runs_dir)}"

    run_dir = runs_dir / run_id
    patch_before = (run_dir / "patch.diff").read_bytes()
    brief_before = (run_dir / "brief.json").read_bytes()
    for value in ("postgres", "12345678", "localhost", "changeme"):
        assert value.encode() in patch_before
    assert b"***REDACTED***" not in patch_before

    brief = json.loads(brief_before.decode("utf-8"))
    assert brief["repo"] == str(repo)
    assert "postgres" in brief["worktree"]
    assert "***REDACTED***" not in brief["worktree"]
    assert brief["key"] == "job-postgres-12345678"
    assert brief["task"] == "fix postgres on localhost with 12345678 and changeme"

    rc_res, result, _, err_res = run_cli(
        ["run", "result", run_id, "--runs-dir", str(runs_dir)], env=env
    )
    assert rc_res == 0, (result, err_res)
    expected_next = (
        f"git -C {shlex.quote(str(repo))} apply --check "
        f"{shlex.quote(str((run_dir / 'patch.diff').resolve()))}"
    )
    assert result["next"] == expected_next

    # Result/status reads call scrub_run_files; data artifacts must remain exact.
    assert (run_dir / "patch.diff").read_bytes() == patch_before
    assert (run_dir / "brief.json").read_bytes() == brief_before

    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    assert status["patch"] == str((run_dir / "patch.diff").resolve())
    assert "***REDACTED***" not in json.dumps(status.get("files", []))

    # One run dir and one started event: no double launch.
    run_dirs = [
        p
        for p in runs_dir.iterdir()
        if p.is_dir() and p.name != "worktrees" and (p / "status.json").is_file()
    ]
    assert len(run_dirs) == 1, run_dirs
    events = [
        line
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert sum(1 for line in events if '"started"' in line) == 1


def test_supervisor_intent_queue_paths_stay_byte_exact(tmp_path, monkeypatch):
    _set_common_secrets(monkeypatch)
    runs_dir = tmp_path / "postgres-runs"
    run_dir = runs_dir / "r1"
    run_dir.mkdir(parents=True)
    qpath = runs_dir / "queue" / "localhost-001.json"
    sealed = runs_dir / "queue" / "changeme-sealed.json"
    intent = {
        "event_id": "r1:1",
        "next_queue": str(qpath),
        "next_queue_hash": "a" * 64,
        "sealed_queue": str(sealed),
        "sealed_queue_hash": "b" * 64,
        "consume_queues": [{"path": str(qpath), "sha256": "c" * 64}],
        "next_run_id": "r2",
        "next_key": "job-postgres-12345678",
        "reason": "done",
    }
    supervisor.write_state(
        run_dir,
        {
            "acked_id": None,
            "actions": ["launch_next"],
            "retry_count": 0,
            "restart_used": False,
            "next_started": False,
            "next_intent": intent,
        },
    )
    state = json.loads(supervisor.state_path(run_dir).read_text(encoding="utf-8"))
    got = state["next_intent"]
    assert got["next_queue"] == str(qpath)
    assert got["sealed_queue"] == str(sealed)
    assert got["consume_queues"] == [{"path": str(qpath), "sha256": "c" * 64}]
    assert got["next_key"] == "job-postgres-12345678"


def test_process_key_in_data_artifact_is_flagged_not_rewritten(tmp_path):
    st.set_process_api_key(FAKE_KEY)
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    patch_bytes = (
        "diff --git a/leak.txt b/leak.txt\n"
        "--- a/leak.txt\n"
        "+++ b/leak.txt\n"
        "@@ -0,0 +1 @@\n"
        f"+{FAKE_KEY}\n"
    ).encode("utf-8")
    brief_bytes = json.dumps({"task": f"use {FAKE_KEY}", "key": "job-1"}).encode("utf-8")
    next_cmd = f"agentkit run result r1 --runs-dir {shlex.quote(str(tmp_path / 'runs'))}"
    (run_dir / "patch.diff").write_bytes(patch_bytes)
    (run_dir / "brief.json").write_bytes(brief_bytes)
    (run_dir / "status.json").write_text(
        json.dumps({"run_id": "r1", "state": "done", "next": next_cmd}),
        encoding="utf-8",
    )

    st.scrub_run_files(run_dir)

    assert (run_dir / "patch.diff").read_bytes() == patch_bytes
    assert (run_dir / "brief.json").read_bytes() == brief_bytes
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    assert status["next"] == next_cmd
    assert status.get("artifact_secret_detected") is True
    assert "patch.diff" in status.get("artifact_secret_paths", [])
    assert "brief.json" in status.get("artifact_secret_paths", [])
    assert status.get("artifact_secret_warning")

    # Free-text/log surfaces still redact the exact known key.
    (run_dir / "worker.log").write_text(f"echo {FAKE_KEY}\n", encoding="utf-8")
    st.scrub_run_files(run_dir)
    assert FAKE_KEY not in (run_dir / "worker.log").read_text(encoding="utf-8")
    assert FAKE_KEY not in st.redact_text(f"log line {FAKE_KEY}")


# ---------------------------------------------------------------------------
# 2. Positional/header rules do not corrupt ordinary code.
# ---------------------------------------------------------------------------


ORDINARY_CODE = [
    '{"Authorization": "Bearer {token}"}',
    "{'Authorization': 'Bearer {token}'}",
    '{"Authorization": "Bearer " + token}',
    "{'Authorization': 'Bearer ' + token}",
    '{"Authorization": "Bearer ${TOKEN}"}',
    '{"api-key": "***REDACTED***"}',
    "{'x-api-key': '***REDACTED***'}",
    '{"api-key": "${API_KEY}"}',
    "{'x-api-key': '{api_key}'}",
    "ssh://git@github.com/org/repo.git",
    "'ssh://git@github.com/org/repo.git'",
    "# bearer tokens are rotated daily",
    '"# bearer tokens are rotated daily"',
    "# bearer ***REDACTED*** are rotated daily",
    '{"Authorization": ***REDACTED***"Bearer {token}"}',
    '{"Authorization": "***REDACTED*** " + token}',
    '{"api-key": "***REDACTED***}"}',
    "ssh://***REDACTED***@github.com/org/repo.git",
    '"# bearer ***REDACTED*** are rotated daily"',
]


@pytest.mark.parametrize("text", ORDINARY_CODE)
def test_positional_rules_do_not_corrupt_ordinary_code(tmp_path, monkeypatch, text):
    monkeypatch.setenv("DEV_TOKEN", "12345678")
    assert st.redact_text(text) == text

    # Also inside a patch.diff-style payload: no known secret is present, so
    # redact_text must leave every line byte-identical.
    patch = (
        "diff --git a/example.py b/example.py\n"
        "--- a/example.py\n"
        "+++ b/example.py\n"
        "@@ -1 +1 @@\n"
        f"+{text}\n"
    )
    assert st.redact_text(patch) == patch


# ---------------------------------------------------------------------------
# 3. Positional coverage where position truly identifies a credential.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "form,secret,expected",
    [
        (
            "Authorization: Bearer dXNlcjpwYXNz",
            "dXNlcjpwYXNz",
            "Authorization: Bearer ***REDACTED***",
        ),
        (
            "Authorization: bearer tok_abc123",
            "tok_abc123",
            "Authorization: bearer ***REDACTED***",
        ),
        (
            'Authorization: Bearer "dXNlcjpwYXNz"',
            "dXNlcjpwYXNz",
            'Authorization: Bearer "***REDACTED***"',
        ),
        (
            "Authorization: 'Bearer tok_abc123'",
            "tok_abc123",
            "Authorization: 'Bearer ***REDACTED***'",
        ),
        (
            "X-Auth-Token: abc123",
            "abc123",
            "X-Auth-Token: ***REDACTED***",
        ),
        (
            "x-auth-token: 'abc123'",
            "abc123",
            "x-auth-token: '***REDACTED***'",
        ),
        (
            "Private-Token: xyz789",
            "xyz789",
            "Private-Token: ***REDACTED***",
        ),
        (
            'private-token: "xyz789"',
            "xyz789",
            'private-token: "***REDACTED***"',
        ),
        (
            "OPENAI_API_KEY=abc123",
            "abc123",
            "OPENAI_API_KEY=***REDACTED***",
        ),
        (
            "OPENAI_API_KEY='abc123'",
            "abc123",
            "OPENAI_API_KEY='***REDACTED***'",
        ),
        (
            "api_key=abc123",
            "abc123",
            "api_key=***REDACTED***",
        ),
        (
            "api_key = 'abc'",
            "abc",
            "api_key = '***REDACTED***'",
        ),
        (
            "api-key=abc123",
            "abc123",
            "api-key=***REDACTED***",
        ),
        (
            "x-api-key=abc123",
            "abc123",
            "x-api-key=***REDACTED***",
        ),
    ],
)
def test_positional_credentials_redacted_even_when_short(form, secret, expected):
    out = st.redact_text(form)
    assert out == expected
    assert secret not in out
