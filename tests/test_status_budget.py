"""status/v1 must not truncate needs_you at the default output budget."""
from pathlib import Path

from agentkit.core import CHARS_PER_TOKEN, Ctx, envelope, finalize
from agentkit.owner_status import STATUS_BUDGET_TOKENS, _state, cmd_status


def _ctx(tmp_path, argv=None):
    return Ctx(root=Path(tmp_path), cwd=Path(tmp_path), argv=argv or ["status", "--json"])


def test_status_result_raises_budget(tmp_path, monkeypatch):
    monkeypatch.setattr("agentkit.owner_status.build", lambda ctx: {"needs_you": []})
    res = cmd_status(_ctx(tmp_path), None)
    assert res.budget_chars == STATUS_BUDGET_TOKENS * CHARS_PER_TOKEN


def test_status_explicit_budget_wins(tmp_path, monkeypatch):
    monkeypatch.setattr("agentkit.owner_status.build", lambda ctx: {"needs_you": []})
    res = cmd_status(_ctx(tmp_path, ["status", "--json", "--budget", "500"]), None)
    assert res.budget_chars is None


def test_finalize_keeps_all_needs_you(tmp_path, monkeypatch):
    items = [{"id": f"t{i:04d}", "title": "x" * 120} for i in range(44)]
    monkeypatch.setattr("agentkit.owner_status.build", lambda ctx: {"needs_you": items})
    ctx = _ctx(tmp_path)
    res = cmd_status(ctx, None)
    env = finalize(ctx, envelope(True, res.data), res.budget_chars)
    assert env["truncated"] is False
    assert len(env["data"]["needs_you"]) == 44


def test_accepted_task_is_done_not_awaiting_owner():
    assert _state({"status": "done", "verdict": "needs_review", "accepted": True}) == "done"
    assert _state({"status": "done", "verdict": "needs_review"}) == "awaiting_owner"


def test_terminal_failed_cancelled_not_awaiting():
    assert _state({"status": "failed"}) == "failed"
    assert _state({"status": "cancelled"}) == "failed"
    assert _state({"status": "paused"}) == "awaiting_manager"  # resumable stays actionable


def test_rejected_task_is_terminal():
    assert _state({"status": "done", "verdict": "needs_review", "rejected": True}) == "failed"
