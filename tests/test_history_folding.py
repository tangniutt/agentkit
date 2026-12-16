# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""History folding for long builtin worker runs.

Once a run exceeds [worker] fold_after tool calls, tool results older than the last
fold_keep_recent rounds are replaced in the builtin message history by a one-line stub
(tool name + target + result size + first line). Errors are never folded, the most recent
results stay verbatim, folding is idempotent and 0 disables it.
"""

import json

from agentkit.worker import FOLDED, fold_tool_history


def _history(n, errors=(), big=400):
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}]
    for i in range(n):
        cid = f"c{i}"
        name = "read" if i % 2 == 0 else "run"
        args = {"spec": f"f{i}.py"} if name == "read" else {"command": f"echo {i}"}
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
        env = {"ok": True, "data": {"i": i, "blob": "x" * big}}
        if i in errors:
            env = {"ok": False, "error": {"what": f"boom {i}"}}
        msgs.append({"role": "tool", "tool_call_id": cid, "content": json.dumps(env)})
    return msgs


def _tool_contents(msgs):
    return [m["content"] for m in msgs if m.get("role") == "tool"]


def test_old_successes_fold_recent_stay_verbatim():
    msgs = _history(40)
    before = _tool_contents(msgs)
    folded = fold_tool_history(msgs, fold_after=30, keep_recent=10)
    assert folded == 30
    after = _tool_contents(msgs)
    # the newest 10 results are untouched
    assert after[-10:] == before[-10:]
    for content in after[-10:]:
        assert json.loads(content)["ok"] is True
    # older ones are one-line stubs with tool name + target + size + head
    for content in after[:30]:
        assert content.startswith(FOLDED)
        assert "\n" not in content
        assert " chars" in content
    assert "read" in after[0] and "f0.py" in after[0]
    assert "run" in after[1] and "echo 1" in after[1]


def test_errors_are_never_folded():
    msgs = _history(40, errors={0, 3, 5})
    before = _tool_contents(msgs)
    folded = fold_tool_history(msgs, fold_after=30, keep_recent=10)
    after = _tool_contents(msgs)
    assert folded == 27
    for i in (0, 3, 5):
        assert after[i] == before[i]
    assert after[1].startswith(FOLDED)


def test_disabled_at_zero():
    msgs = _history(40)
    before = _tool_contents(msgs)
    assert fold_tool_history(msgs, fold_after=0, keep_recent=10) == 0
    assert _tool_contents(msgs) == before
    # keep_recent=0 would fold everything; never fold the current round's result
    msgs = _history(40)
    assert fold_tool_history(msgs, fold_after=30, keep_recent=0) == 39


def test_below_threshold_leaves_history_alone():
    msgs = _history(20)
    before = _tool_contents(msgs)
    assert fold_tool_history(msgs, fold_after=30, keep_recent=10) == 0
    assert _tool_contents(msgs) == before


def test_idempotent():
    msgs = _history(40)
    assert fold_tool_history(msgs, fold_after=30, keep_recent=10) == 30
    once = _tool_contents(msgs)
    assert fold_tool_history(msgs, fold_after=30, keep_recent=10) == 0
    assert _tool_contents(msgs) == once


def test_defaults_fold_after_30_keep_10():
    from agentkit.config import EXAMPLE

    text = EXAMPLE
    assert "fold_after = 30" in text
    assert "fold_keep_recent = 10" in text
