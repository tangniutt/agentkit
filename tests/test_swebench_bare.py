# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""The bare-model arm: one gateway completion, same instance, same budget, patch extracted.

The arm exists as the control condition of the SWE-bench comparison, so the contract is:
  * it never runs AgentKit (no task, no pack, no acceptance gate);
  * its prompt holds the problem statement and nothing else from the dataset row;
  * its patch file is byte-identical in *format* to the AgentKit arm's (patches/<id>-t<n>.patch);
  * its tokens are gateway-sourced, and it never declares itself resolved.
"""
import json
import urllib.error
from pathlib import Path

import pytest

from eval import swebench_lite_bench as B


def _instance(i=0):
    return {"instance_id": f"proj__repo-{i:05d}", "repo": "proj/repo",
            "base_commit": "a" * 40,
            "problem_statement": f"Issue {i}: the parser drops trailing commas.",
            "patch": f"GOLD_PATCH_{i}", "test_patch": f"TEST_PATCH_{i}",
            "hints_text": f"HINT_{i}", "FAIL_TO_PASS": [f"test_{i}"],
            "PASS_TO_PASS": [f"other_{i}"], "version": "3.10"}


def _instances(n=50):
    return [_instance(i) for i in range(n)]


def _write_instances(tmp_path, rows):
    p = tmp_path / "instances.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return p


PATCH = """diff --git a/pkg/parse.py b/pkg/parse.py
index 1111111..2222222 100644
--- a/pkg/parse.py
+++ b/pkg/parse.py
@@ -10,7 +10,7 @@ def parse(text):
-    return text.split(",")
+    return [part for part in text.split(",") if part]
"""


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status = status

    def read(self, *_args):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_gateway(monkeypatch, *, content, usage=None, captured=None):
    """Stub the network at urlopen so the real request build/parse path is exercised."""
    captured = {} if captured is None else captured
    body = {"choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": usage if usage is not None else {"prompt_tokens": 1200,
                                                      "completion_tokens": 300}}

    def fake_urlopen(req, timeout=None):
        if captured is not None:
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
        return _FakeResponse(body)

    monkeypatch.setattr(B.urllib.request, "urlopen", fake_urlopen)
    return captured


@pytest.fixture
def bare_repo(monkeypatch, tmp_path):
    """Skip the real git clone: the checkout path is already covered by the other suite."""
    root = tmp_path / "checkout"
    root.mkdir()

    def fake_prepare(instance, *, repos_dir, workdir, trial):
        return root

    monkeypatch.setattr(B, "prepare_repo", fake_prepare)
    return root


# ---------------------------------------------------------------- diff extraction


def test_extract_diff_reads_a_fenced_diff_block():
    answer = "Here is the fix:\n\n```diff\n" + PATCH + "```\n\nThat should do it.\n"
    assert B.extract_diff(answer) == PATCH


def test_extract_diff_reads_a_fence_without_a_language_tag():
    assert B.extract_diff("```\n" + PATCH + "```") == PATCH


def test_extract_diff_reads_an_unfenced_diff_and_drops_trailing_prose():
    answer = "Sure.\n\n" + PATCH + "\nThis changes how parsing works.\n"
    assert B.extract_diff(answer) == PATCH


def test_extract_diff_reads_a_bare_minus_plus_pair():
    body = "--- a/pkg/parse.py\n+++ b/pkg/parse.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    assert B.extract_diff(body) == body


def test_extract_diff_is_empty_when_the_answer_has_no_diff():
    for answer in ("", "   ", "I cannot fix this.", "IMPOSSIBLE",
                   "```python\nprint('not a diff')\n```"):
        assert B.extract_diff(answer) == ""


def test_extract_diff_ignores_a_non_diff_fence_before_the_diff():
    answer = ("```python\nx = 1\n```\n\n```diff\n" + PATCH + "```\n")
    assert B.extract_diff(answer) == PATCH


# ---------------------------------------------------------------- flag parsing


def test_arm_defaults_to_the_agentkit_strategy():
    assert B.resolve_arm("") == {"strategy": "agentkit", "label": ""}
    assert B.resolve_arm(None) == {"strategy": "agentkit", "label": ""}
    assert B.DEFAULT_STRATEGY == "agentkit"


def test_arm_bare_selects_the_bare_strategy_without_a_label():
    assert B.resolve_arm("bare") == {"strategy": "bare", "label": ""}
    assert B.resolve_arm("agentkit") == {"strategy": "agentkit", "label": ""}


def test_arm_names_still_tag_a_compute_matched_benchmark_arm():
    assert B.resolve_arm("baseline")["strategy"] == "agentkit"
    assert B.resolve_arm("baseline")["label"] == "baseline"
    assert B.resolve_arm("bare", token_budget=400000) == {"strategy": "bare", "label": "bare"}
    assert B.resolve_arm("agentkit", token_budget=400000) == {"strategy": "agentkit",
                                                              "label": "agentkit"}
    assert B.resolve_arm("noprose", arm_preset="no-prose")["label"] == "noprose"


def test_dry_run_reports_the_strategy_and_no_arm_block(tmp_path):
    p = _write_instances(tmp_path, _instances())
    out = tmp_path / "bare.json"
    rc = B.main(["--instances", str(p), "--out", str(out), "--count", "30", "--arm", "bare"])
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["strategy"] == "bare"
    assert "arm" not in report and report["records"] == []

    out2 = tmp_path / "agentkit.json"
    assert B.main(["--instances", str(p), "--out", str(out2), "--count", "30"]) == 0
    assert json.loads(out2.read_text(encoding="utf-8"))["strategy"] == "agentkit"


def test_arm_only_options_still_need_arm(tmp_path):
    p = _write_instances(tmp_path, _instances())
    with pytest.raises(B.BenchError):
        B.main(["--instances", str(p), "--out", str(tmp_path / "x.json"), "--count", "30",
                "--arm-token-budget", "400000"])


def test_bare_real_run_needs_a_gateway_url(tmp_path, monkeypatch):
    monkeypatch.delenv("GW_URL", raising=False)
    p = _write_instances(tmp_path, _instances())
    with pytest.raises(B.BenchError) as e:
        B.main(["--instances", str(p), "--out", str(tmp_path / "x.json"), "--count", "30",
                "--real", "--arm", "bare", "--gateway-db", str(tmp_path / "gw.db")])
    assert "GW_URL" in str(e.value)


# ---------------------------------------------------------------- url handling


def test_gateway_url_accepts_host_v1_and_full_endpoint():
    assert B.chat_completions_url("http://127.0.0.1:3000") == \
        "http://127.0.0.1:3000/chat/completions"
    assert B.chat_completions_url("http://127.0.0.1:3000/v1/") == \
        "http://127.0.0.1:3000/v1/chat/completions"
    assert B.chat_completions_url("http://h/v1/chat/completions") == \
        "http://h/v1/chat/completions"
    assert B.chat_completions_url("") == ""


def test_gateway_url_is_read_from_env():
    assert B.gateway_url({}) == ""
    assert B.gateway_url({"GW_URL": " http://gw:4000/v1 "}) == "http://gw:4000/v1"


# ---------------------------------------------------------------- the bare trial


def test_bare_trial_posts_one_shot_and_writes_the_agentkit_patch_format(monkeypatch, tmp_path,
                                                                       bare_repo):
    cap = _fake_gateway(monkeypatch, content="Fixed:\n```diff\n" + PATCH + "```\n")
    instance = _instance(3)
    rec = B.run_bare_one(instance, 2, workdir=tmp_path, repos_dir=tmp_path / "repos",
                         model="gw", model_id="the-model", base_url="http://gw:4000/v1",
                         gateway_key="k-123", budget_minutes=30, timeout=1800)

    assert rec["error"] is None and rec["infra"] is False
    assert rec["backend"] == "bare" and rec["strategy"] == "bare"
    assert rec["instance"] == instance["instance_id"] and rec["trial"] == 2
    # Patch file: same directory, same name shape and same content as the agentkit arm.
    assert rec["patch_file"] == str(tmp_path / "patches" / f"{instance['instance_id']}-t2.patch")
    assert (tmp_path / "patches" / f"{instance['instance_id']}-t2.patch").read_text() == PATCH
    assert rec["patch_bytes"] == len(PATCH.encode())
    # One shot, gateway-metered, and never resolved by the runner itself.
    assert rec["rounds"] == 1
    assert rec["usage"] == {"source": "gateway", "prompt_tokens": 1200,
                            "completion_tokens": 300}
    assert "resolved" not in rec and "resolved_by" not in rec
    # Request shape.
    assert cap["url"] == "http://gw:4000/v1/chat/completions"
    assert cap["payload"]["model"] == "the-model"
    assert cap["payload"]["messages"][0]["role"] == "user"
    assert instance["problem_statement"] in cap["payload"]["messages"][0]["content"]
    assert any(v == "Bearer k-123" for k, v in cap["headers"].items() if k.lower() == "authorization")
    assert rec["seconds"] >= 0


def test_bare_trial_prompt_leaks_no_dataset_answer_fields(monkeypatch, tmp_path, bare_repo):
    cap = _fake_gateway(monkeypatch, content="```diff\n" + PATCH + "```")
    instance = _instance(5)
    B.run_bare_one(instance, 1, workdir=tmp_path, repos_dir=tmp_path,
                   model="gw", model_id="m", base_url="http://gw/v1")
    prompt = cap["payload"]["messages"][0]["content"]
    assert B.goal_is_clean(instance, prompt)
    for leaked in ("GOLD_PATCH_5", "TEST_PATCH_5", "HINT_5", "FAIL_TO_PASS", "3.10"):
        assert leaked not in prompt


def test_bare_trial_records_an_answer_without_a_diff_as_no_patch(monkeypatch, tmp_path,
                                                                bare_repo):
    _fake_gateway(monkeypatch, content="I could not fix this.")
    rec = B.run_bare_one(_instance(), 1, workdir=tmp_path, repos_dir=tmp_path,
                         model="gw", model_id="m", base_url="http://gw/v1")
    assert rec["status"] == "no_patch" and rec["error"]
    assert rec["patch_bytes"] == 0
    assert (tmp_path / "patches" / f"{_instance()['instance_id']}-t1.patch").read_text() == ""
    assert rec["verdict"] is None and rec["worker_pass"] is False


def test_bare_trial_marks_a_gateway_failure_as_infra(monkeypatch, tmp_path, bare_repo):
    def boom(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 429, "too many requests", {}, None)

    monkeypatch.setattr(B.urllib.request, "urlopen", boom)
    rec = B.run_bare_one(_instance(), 1, workdir=tmp_path, repos_dir=tmp_path,
                         model="gw", model_id="m", base_url="http://gw/v1")
    assert rec["infra"] is True and rec["infra_kind"] == "gateway"
    assert "429" in rec["error"]
    assert rec["patch_file"] is None


def test_bare_trial_marks_an_unreachable_gateway_as_infra(monkeypatch, tmp_path, bare_repo):
    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(B.urllib.request, "urlopen", boom)
    rec = B.run_bare_one(_instance(), 1, workdir=tmp_path, repos_dir=tmp_path,
                         model="gw", model_id="m", base_url="http://gw/v1")
    assert rec["infra"] is True and "connection refused" in rec["error"]


def test_bare_usage_stays_unmeasured_when_the_gateway_omits_it(monkeypatch, tmp_path,
                                                               bare_repo):
    def fake(req, timeout=None):
        return _FakeResponse({"choices": [{"message": {"content": "```diff\n" + PATCH + "```"}}]})

    monkeypatch.setattr(B.urllib.request, "urlopen", fake)
    rec = B.run_bare_one(_instance(), 1, workdir=tmp_path, repos_dir=tmp_path,
                         model="gw", model_id="m", base_url="http://gw/v1")
    assert rec["usage"]["source"] == B.UNMEASURED
    assert B.usage_tokens(rec["usage"]) is None
    assert rec["patch_bytes"] > 0


def test_bare_completion_refuses_a_response_without_choices(monkeypatch):
    monkeypatch.setattr(B.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeResponse({"error": "nope"}))
    with pytest.raises(B.BenchError):
        B.bare_completion("hi", url="http://gw/v1/chat/completions", model="m")


def test_real_bare_run_writes_agentkit_shaped_predictions(tmp_path, monkeypatch):
    """End to end through main(): bare arm -> records + predictions.jsonl + gateway tokens."""
    monkeypatch.setenv("GW_URL", "http://gw:4000/v1")
    monkeypatch.delenv("GW_KEY", raising=False)
    p = _write_instances(tmp_path, _instances())
    root = tmp_path / "co"
    root.mkdir()
    monkeypatch.setattr(B, "prepare_repo", lambda *a, **k: root)
    monkeypatch.setattr(B, "prefetch_repos", lambda sel, repos_dir, **k: {
        "ok": True, "repos": {},
        "instances": {str(r["instance_id"]): {"ok": True, "error": None} for r in sel}})
    _fake_gateway(monkeypatch, content="```diff\n" + PATCH + "```")
    out = tmp_path / "bare.json"
    rc = B.main(["--instances", str(p), "--out", str(out), "--count", "30", "--pilot",
                 "--trials", "1", "--real", "--arm", "bare",
                 "--gateway-db", str(tmp_path / "gw.db"),
                 "--work-dir", str(tmp_path / "work"), "--repos-dir", str(tmp_path / "repos")])
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["strategy"] == "bare"
    assert len(report["records"]) == 30
    rec = report["records"][0]
    assert rec["backend"] == "bare" and rec["strategy"] == "bare"
    assert rec["patch_bytes"] == len(PATCH.encode())
    assert rec["usage"] == {"source": "gateway", "prompt_tokens": 1200,
                            "completion_tokens": 300}
    assert "resolved" not in rec
    rows = Path(report["predictions_t1"]).read_text(encoding="utf-8").splitlines()
    assert json.loads(rows[0])["model_patch"] == PATCH
    assert report["summary"]["tokens"]["measured_runs"] == 30
    assert report["summary"]["resolved"] == B.UNMEASURED
