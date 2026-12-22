# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""One fast end-to-end smoke: exercise every joint of the harness and print PASS/FAIL per joint.

Where the SWE-bench arm tests each piece in isolation, this script wires the real pieces together
in one run, in the order a real task goes through them, and fails loudly the moment a joint that
used to work stops working:

  1  config load                 the generated config parses into the model/sandbox the task needs
  2  brief lint                  a bad brief is warned about, a complete one is left alone
  3  dispatch                    a real `agentkit task create` on a synthetic git repo (add() bug)
  4  worker edit                 the worker's change lands in the task worktree, not the checkout
  5  acceptance verify           the verifier re-derives the verdict in a clean tree, frozen criteria
  6  patch extraction            a non-empty patch comes out of the worktree (the pilot's 0-byte bug)
  7  token metering              the gateway ledger answers with > 0 tokens (SKIP without a gateway)
  8  status --json               the envelope keeps its schema
  9  dashboard data              the owner dashboard payload keeps its shape
 10  retry classify/distill     error text -> stable code, task record -> ledger class
 11  bare arm diff extraction   the control arm's answer really becomes a patch
 12  infra retry / pair-exclude  a 429 is retried once, then the pair is dropped
 13  block checkpoint           a block checkpoint is written and read back (torn ones refused)

Everything runs on a throwaway repository under a temp directory and a scripted local OpenAI-shaped
model server: no network, no real key, no quota. A joint that cannot run for an environmental
reason is SKIPped, never silently PASSed.

Usage::

  python -m eval.e2e_joints                 # all joints, PASS/FAIL per joint, exit 1 on any FAIL
  python -m eval.e2e_joints --only dispatch --only patch
  python -m eval.e2e_joints --list
  AK_E2E_GATEWAY_DB=/var/lib/new-api/one-api.db python -m eval.e2e_joints --only metering
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval import swebench_lite_bench as B  # noqa: E402  (the harness under test)

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
JOINT_TIMEOUT = 300.0
CHECK_CMD = f"{PY} -m pytest -q -p no:cacheprovider tests"
GOAL_BAD = "fix it"
GOAL_GOOD = ("Fix add() in calc.py so it returns a + b. Reproduction: tests/test_calc.py fails. "
             "Only touch calc.py. If anything is unclear, pick the simplest option.")
FIX_SCRIPT = [{"call": "read", "args": {"spec": "calc.py"}},
              {"call": "edit", "args": {"path": "calc.py", "old": "a - b", "new": "a + b"}},
              {"call": "run", "args": {"command": CHECK_CMD}},
              {"call": "finish", "args": {"summary": "fixed add()"}}]


class JointFailed(AssertionError):
    """A joint that should work did not: this is a real FAIL and it fails the run."""


class JointSkipped(Exception):
    """The environment cannot exercise this joint (no gateway, no git, ...): SKIP and say why."""


def need(condition, message) -> None:
    """Fail the joint with a plain-language message when a condition does not hold."""
    if not condition:
        raise JointFailed(str(message))


# ------------------------------------------------------------------ running joints


def run_joint(name: str, fn, ctx: dict, *, timeout: float = JOINT_TIMEOUT) -> dict:
    """Run one joint and turn its outcome into a result row. Never lets an exception escape."""
    started = time.monotonic()
    status, detail = PASS, ""
    try:
        detail = str(fn(ctx) or "")
    except JointSkipped as e:
        status, detail = SKIP, str(e)
    except JointFailed as e:
        status, detail = FAIL, str(e)
    except Exception as e:  # noqa: BLE001 - a broken joint is a FAIL with its traceback tail
        status = FAIL
        detail = f"{e.__class__.__name__}: {e}\n" + traceback.format_exc(limit=3).strip().split("\n")[-1]
    seconds = round(time.monotonic() - started, 2)
    if seconds > timeout:
        status = FAIL
        detail = f"exceeded {timeout:g}s ({seconds}s): {detail}"
    return {"joint": name, "status": status, "detail": detail, "seconds": seconds}


def format_results(results: list) -> str:
    """One line per joint, aligned, with the detail underneath only when it is not a PASS."""
    width = max([len(r["joint"]) for r in results] + [8])
    out = []
    for r in results:
        out.append(f"{r['status']:<4}  {r['joint']:<{width}}  {r['seconds']:>6.2f}s  "
                   f"{r['detail'].splitlines()[0] if r['detail'] else ''}".rstrip())
        if r["status"] != PASS and r["detail"]:
            for line in r["detail"].splitlines()[1:]:
                out.append(f"        {line}")
    counts = {s: sum(1 for r in results if r["status"] == s) for s in (PASS, FAIL, SKIP)}
    out.append("")
    out.append(f"{counts[PASS]} passed, {counts[FAIL]} failed, {counts[SKIP]} skipped "
               f"({len(results)} joints, {sum(r['seconds'] for r in results):.1f}s)")
    return "\n".join(out)


def exit_code(results: list) -> int:
    """Nonzero as soon as one joint FAILs. SKIP is not a failure, it is an unexercised joint."""
    return 1 if any(r["status"] == FAIL for r in results) else 0


# ------------------------------------------------------------------ fixture: repo, config, model


def git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True)
    if r.returncode:
        raise JointFailed(f"git {' '.join(args)} failed: {(r.stderr or r.stdout)[-300:]}")
    return r.stdout


def make_repo(tmp: Path) -> Path:
    """The tiny bug used by every dispatch-shaped joint: add() subtracts."""
    root = tmp / "repo"
    root.mkdir(parents=True)
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_calc.py").write_text(
        "import os, sys\n"
        "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\n\n"
        "def test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "smoke@example.com")
    git(root, "config", "user.name", "smoke")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return root


def write_config(root: Path, base_url: str) -> Path:
    """A project config that points the builtin backend at the scripted server."""
    ak = root / ".agentkit"
    ak.mkdir(exist_ok=True)
    (ak / "config.toml").write_text(
        f'[models.fake]\nbase_url = {json.dumps(base_url)}\nmodel = "fake-model"\n'
        f'key_env = "FAKE_KEY"\nprice_in = 1\nprice_out = 2\n\n'
        f'[sandbox]\nmode = "policy"\n\n[worker]\nbackoff_s = 0.05\n', encoding="utf-8")
    return ak / "config.toml"


def agentkit(root: Path, *args, env: dict = None, timeout: float = 300.0) -> dict:
    """The CLI exactly as a supervising AI calls it; JSON stdout or a loud failure."""
    e = dict(os.environ)
    e["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT), e.get("PYTHONPATH")) if p)
    e.update(env or {})
    argv = [PY, "-m", "agentkit", *map(str, args)]
    try:
        r = subprocess.run(argv, cwd=str(root), capture_output=True, text=True, env=e,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        raise JointFailed(f"agentkit {' '.join(map(str, args))} timed out after {timeout:g}s")
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise JointFailed(f"agentkit {' '.join(map(str, args))} printed no JSON: "
                          f"{(r.stdout[-200:] + r.stderr[-200:]).strip()}") from None


def wait_done(root: Path, tid: str, *, env: dict, timeout: float = 180.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = agentkit(root, "task", "wait", tid, "--timeout", "20", "--no-report", env=env)
        data = out.get("data") or {}
        if data.get("done"):
            tasks = data.get("tasks") or []
            return tasks[0] if tasks else data
        if not out.get("ok", True):
            raise JointFailed(f"task wait failed: {out.get('error')}")
    raise JointFailed(f"task {tid} did not finish within {timeout:g}s")


def task_record(root: Path, tid: str) -> dict:
    p = root / ".agentkit" / "tasks" / tid / "task.json"
    need(p.is_file(), f"no task record at {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def task_report(root: Path, tid: str) -> dict:
    p = root / ".agentkit" / "tasks" / tid / "report.json"
    need(p.is_file(), f"no report at {p}")
    return json.loads(p.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ 1. config load


def joint_config(ctx: dict) -> str:
    """The generated config must parse and carry the model + sandbox the dispatch will use."""
    from agentkit import config as C

    root = ctx["repo"]
    cfg = C.load_config(root)
    need(isinstance(cfg, dict), "load_config did not return a dict")
    models = cfg.get("models") or {}
    need("fake" in models, f"model 'fake' missing from the parsed config: {sorted(models)}")
    need(str(models["fake"].get("model") or "") == "fake-model",
         f"model id did not round-trip: {models['fake'].get('model')!r}")
    need((cfg.get("sandbox") or {}).get("mode") == "policy",
         f"sandbox mode did not round-trip: {(cfg.get('sandbox') or {}).get('mode')!r}")
    return "config parses; model fake/fake-model and sandbox policy present"


# ------------------------------------------------------------------ 2. brief lint


def joint_brief_lint(ctx: dict) -> str:
    """A thin brief is warned about; a complete one (check, budget, paths, repro, ambiguity) is not."""
    import argparse

    from agentkit import config as C, tasks as T

    cfg = C.load_config(ctx["repo"])

    def args(check=None, budget=None, allow=None):
        return argparse.Namespace(check=check, budget_tokens=budget, budget_usd=None,
                                  budget_minutes=None, allow=allow, goal="")

    bad = T.brief_lint(cfg, args(), GOAL_BAD)
    need(bad, "a brief with no check, no budget, no paths and no steps produced no warnings")
    need(any(w.startswith("LINT-CHECK") for w in bad), f"no LINT-CHECK warning: {bad[:3]}")
    good = T.brief_lint(cfg, args(check=CHECK_CMD, budget=200000, allow=["calc.py"]), GOAL_GOOD)
    need(not good, f"a complete brief still warns: {good}")
    return f"bad brief -> {len(bad)} warning(s); good brief -> none"


# ------------------------------------------------------------------ 3. dispatch


def worker_importable() -> tuple:
    """The detached worker runs ``python -I``: it can only import an *installed* AgentKit.

    Isolated mode ignores PYTHONPATH, so a bare checkout that was never ``pip install -e .`` makes
    the worker die before startup ("No module named agentkit"). That is an environment problem,
    not a harness bug, so the dispatch-shaped joints SKIP with the fix instead of failing.
    """
    try:
        r = subprocess.run([PY, "-I", "-c", "import agentkit"], capture_output=True, text=True,
                           timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)[:200]
    return r.returncode == 0, (r.stderr or r.stdout).strip()[-200:]


def joint_dispatch(ctx: dict) -> str:
    """A real task create/wait through the CLI, on a real git repo, with a scripted model."""
    ok, why = worker_importable()
    if not ok:
        raise JointSkipped("the detached worker cannot import agentkit (`python -I`); "
                           "install the checkout first: pip install -e ." + (f" [{why}]" if why else ""))
    out = agentkit(ctx["repo"], "task", "create", f"{GOAL_GOOD} [E2E]", "--check", CHECK_CMD,
                   "--budget-tokens", "200000", "--model", "fake",
                   env=ctx["env"], timeout=180)
    need(out.get("ok"), f"task create failed: {out.get('error')}")
    tid = str((out.get("data") or {}).get("id") or "")
    need(tid, "task create returned no id")
    ctx["tid"] = tid
    done = wait_done(ctx["repo"], tid, env=ctx["env"])
    need(str(done.get("status") or "") == "done",
         f"task ended {done.get('status')!r} (verdict {done.get('verdict')!r})")
    ctx["done"] = done
    return f"task {tid} done, verdict {done.get('verdict')!r}"


# ------------------------------------------------------------------ 4. worker edit


def joint_worker_edit(ctx: dict) -> str:
    """The edit is in the task worktree and the main checkout is untouched: the pilot's whole bug."""
    tid = ctx.get("tid") or ""
    if not tid:
        raise JointSkipped("no dispatched task: the dispatch joint did not run")
    wt = ctx["repo"] / ".agentkit" / "worktrees" / tid
    need(wt.is_dir(), f"no worktree at {wt}")
    edited = (wt / "calc.py").read_text(encoding="utf-8")
    need("return a + b" in edited, f"worker edit missing from the worktree: {edited!r}")
    need("return a - b" in (ctx["repo"] / "calc.py").read_text(encoding="utf-8"),
         "the main checkout changed too; the worktree is supposed to isolate the worker")
    ctx["worktree"] = wt
    return f"edit only in {wt.relative_to(ctx['repo'])}; checkout still has the bug"


# ------------------------------------------------------------------ 5. acceptance verify


def joint_acceptance(ctx: dict) -> str:
    """The verifier re-runs the frozen checks in its own clean tree and refuses edited criteria."""
    tid = ctx.get("tid") or ""
    if not tid:
        raise JointSkipped("no dispatched task: the dispatch joint did not run")
    from agentkit import tasks as T
    from agentkit.core import AKError

    report = T.verify_task(ctx["repo"], tid)
    verdict = str(report.get("verdict") or "")
    need(verdict == "pass", f"independent verify returned {verdict!r}, not 'pass'")
    need(report.get("checks"), "verify produced no check results")
    src = ctx["repo"] / ".agentkit" / "tasks" / tid / "task.json"
    original = src.read_text(encoding="utf-8")
    try:
        record = json.loads(original)
        record.setdefault("acceptance", {})["checks"] = [f"{PY} -c 0"]  # worker-friendly no-op
        src.write_text(json.dumps(record), encoding="utf-8")
        try:
            T.verify_task(ctx["repo"], tid)
        except AKError as e:
            need("acceptance criteria changed" in str(e), f"unexpected refusal: {e}")
        else:
            raise JointFailed("editing the acceptance checks was accepted; criteria are not frozen")
    finally:
        src.write_text(original, encoding="utf-8")
    return f"verify pass in a clean tree; edited criteria refused ({len(report['checks'])} check(s))"


# ------------------------------------------------------------------ 6. patch extraction


def joint_patch(ctx: dict) -> str:
    """The patch comes out of the worktree, non-empty, without AgentKit's admin directory."""
    tid = ctx.get("tid") or ""
    if not tid:
        raise JointSkipped("no dispatched task: the dispatch joint did not run")
    base = git(ctx["repo"], "rev-parse", "HEAD").strip()
    found = B.worker_patch(ctx["repo"], base, task_id=tid)
    need(found["patch"].strip(), "the patch is empty although the worker edited its worktree")
    need(found["source"] == "worktree", f"patch came from {found['source']!r}, not the worktree")
    need("+    return a + b" in found["patch"], "the patch does not carry the worker's change")
    need(".agentkit" not in found["patch"], "the patch contains AgentKit's own admin directory")
    ctx["patch"] = found["patch"]
    return f"{len(found['patch'])} bytes from the worktree, .agentkit/ excluded"


# ------------------------------------------------------------------ 7. token metering


def joint_metering(ctx: dict) -> str:
    """A gateway ledger read must answer with > 0 tokens (SKIP when there is no gateway at all)."""
    import sqlite3

    db = os.environ.get("AK_E2E_GATEWAY_DB", "").strip()
    now = int(time.time())
    if db:
        rows = B.gateway_usage(db, token_name="e2e-smoke", models=["fake-model"],
                               start_epoch=now - 3600, end_epoch=now)
        need(rows.get("source") == "gateway",
             f"the real gateway ledger answered {rows.get('source')!r}: {rows.get('reason')}")
        need(B.usage_tokens(rows) > 0, "the gateway ledger returned 0 tokens for the last hour")
        return f"real ledger: {B.usage_tokens(rows)} tokens in the last hour"
    # No gateway on this host: exercise the same read path against a ledger built the way new-api
    # builds it (the key's name, not the --usage-token name), which is exactly the pilot's bug.
    synth = Path(ctx["tmp"]) / "one-api.db"
    con = sqlite3.connect(synth)
    con.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, token_name TEXT, model_name TEXT, "
                "created_at INTEGER, prompt_tokens INT, completion_tokens INT, other TEXT)")
    con.execute("INSERT INTO logs (token_name, model_name, created_at, prompt_tokens, "
                "completion_tokens, other) VALUES ('bench-key', 'fake-model', ?, 40, 12, NULL)",
                (now - 5,))
    con.commit()
    con.close()
    usage = B.reconcile_usage({"source": B.UNMEASURED, "reason": "no usage in the reply"},
                              gateway_db=str(synth), token_name="swelite-e2e-t1",
                              models=["fake-model"], start_epoch=now - 60, end_epoch=now)
    need(B.usage_tokens(usage) == 52, f"ledger fallback read {B.usage_tokens(usage)} tokens")
    need(usage.get("attribution") == "window+model", f"attribution {usage.get('attribution')!r}")
    return "synthetic ledger: 52 tokens via window+model fallback (no gateway configured)"


# ------------------------------------------------------------------ 8. status --json


def joint_status_json(ctx: dict) -> str:
    """The status envelope keeps its schema and still carries the dispatched task."""
    out = agentkit(ctx["repo"], "status", "--json", env=ctx["env"], timeout=120)
    need(out.get("ok"), f"status --json failed: {out.get('error')}")
    data = out.get("data") or {}
    need(data.get("schema_version") == "status/v1",
         f"schema_version is {data.get('schema_version')!r}")
    for key in ("needs_you", "workers", "queue", "landed"):
        need(key in data, f"status payload lost '{key}'")
        need(isinstance(data[key], list), f"status['{key}'] is not a list")
    need(set(data.get("infra") or {}) == {"version", "python"}, "status infra block changed")
    return f"status/v1 envelope intact ({sum(len(data[k]) for k in ('needs_you', 'workers', 'queue', 'landed'))} item(s))"


# ------------------------------------------------------------------ 9. dashboard data


def joint_dashboard(ctx: dict) -> str:
    """The owner dashboard payload keeps its shape and its verified_by contract."""
    from agentkit import owner_dashboard as OD

    snap = OD.build_snapshot([{"item_id": "t_e2e", "state": "running", "verified_by": "gate",
                               "title": "e2e smoke", "observed_at": "2026-01-01T00:00:00Z"}])
    need(snap.get("schema_version") == OD.SCHEMA_VERSION, "snapshot schema_version changed")
    for key in ("generated_at", "source", "items", "needs_you", "landed"):
        need(key in snap, f"dashboard payload lost '{key}'")
    need(len(snap["items"]) == 1, "the one seeded item did not survive normalisation")
    item = snap["items"][0]
    for key in ("item_id", "state", "verified_by", "age_sec", "staleness", "dispatchable"):
        need(key in item, f"dashboard item lost '{key}'")
    OD.assert_host_neutral(snap)
    return f"{OD.SCHEMA_VERSION} shape intact, host-neutral"


# ------------------------------------------------------------------ 10. classify / distill


def joint_classify(ctx: dict) -> str:
    """Error text -> stable code, and a task record -> the ledger's class (infra/pass/fail)."""
    from agentkit import events as E, model_ledger as ML

    cases = {"model test failed: rate_limited": "AK-MODEL-429",
             "model test failed: timeout": "AK-MODEL-TIMEOUT",
             "not a git repository": "AK-TASK-NOGIT",
             "disk almost full": "AK-DISK-FULL"}
    for text, code in cases.items():
        got = E.classify(text)
        need(got == code, f"classify({text!r}) = {got!r}, expected {code!r}")
    need(E.model_code("rate_limited") == "AK-MODEL-429", "model_code lost the 429 mapping")
    kind, code = ML._classify({"status": "paused", "error_code": "AK-MODEL-429"})
    need((kind, code) == ("infra", "AK-MODEL-429"), f"ledger class = {(kind, code)!r}")
    kind, _ = ML._classify({"status": "done", "verdict": "pass"})
    need(kind == "pass", f"a verified pass classifies as {kind!r}")
    kind, _ = ML._classify({"status": "running"})
    need(kind == "pending", f"a running task classifies as {kind!r}")
    return f"{len(cases)} codes stable; ledger classifies infra/pass/pending"


# ------------------------------------------------------------------ 11. bare arm


def joint_bare_arm(ctx: dict) -> str:
    """The control arm's answer becomes a patch, and its prompt leaks no benchmark field."""
    answer = ("Here you go:\n```diff\n--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n"
              " def add(a, b):\n-    return a - b\n+    return a + b\n```\n")
    diff = B.extract_diff(answer)
    need(diff.startswith("--- a/calc.py"), f"extract_diff returned {diff[:40]!r}")
    need("+    return a + b" in diff, "the extracted diff lost the hunk")
    need(B.extract_diff("I could not fix it. IMPOSSIBLE") == "", "prose became a patch")
    instance = {"instance_id": "proj__repo-00001", "repo": "proj/repo", "base_commit": "b" * 40,
                "problem_statement": "the parser drops trailing commas",
                "patch": "GOLD_PATCH_SENTINEL", "test_patch": "TEST_PATCH_SENTINEL",
                "hints_text": "HINT_SENTINEL", "FAIL_TO_PASS": ["proj/repo::t"]}
    prompt = B.bare_prompt(instance)
    need(B.goal_is_clean(instance, prompt), "a forbidden dataset field leaked into the bare prompt")
    need("GOLD_PATCH_SENTINEL" not in prompt and "HINT_SENTINEL" not in prompt,
         "gold patch or hints leaked into the bare prompt")
    return f"{len(diff)} bytes extracted; prompt clean of gold/test/hints fields"


# ------------------------------------------------------------------ 12. infra retry / pair-exclude


def joint_infra_retry(ctx: dict) -> str:
    """A 429 is retried exactly once; a still-failing instance is pair-excluded, never resolved."""
    calls = {"n": 0}

    def attempt():
        calls["n"] += 1
        return {"instance": "proj__repo-00002", "trial": 1, "infra": True,
                "infra_kind": "gateway", "error": "gateway HTTP 429: rate limited",
                "worker_pass": True, "resolved": True, "resolved_by": B.RESOLVED_BY,
                "usage": {"source": B.UNMEASURED, "reason": "infra"}}

    rec = B.run_with_retry(attempt, retries=1, delay=0, sleep=lambda _s: None)
    need(calls["n"] == 2, f"the 429 was attempted {calls['n']} time(s), expected 2")
    need(rec.get("attempts") == 2, f"attempts recorded as {rec.get('attempts')!r}")
    need(rec.get("pair_excluded") is True, "a still-failing instance was not pair-excluded")
    need(rec.get("resolution") == B.PAIR_EXCLUDED, "resolution is not pair_excluded")
    need("resolved" not in rec and "resolved_by" not in rec,
         "a pair-excluded record kept a verdict")
    dead = lambda: {"instance": "x", "trial": 1, "infra": True, "infra_kind": "repo_cache",  # noqa: E731
                    "error": "base checkout failed"}
    rec2 = B.run_with_retry(dead, retries=1, delay=0, sleep=lambda _s: None)
    need(rec2.get("attempts") == 1, "a broken checkout was retried")
    need(rec2.get("pair_excluded") is True, "a broken checkout was not pair-excluded")
    return "429 retried once then pair-excluded; a bad checkout is never retried"


# ------------------------------------------------------------------ 13. block checkpoint


def joint_checkpoint(ctx: dict) -> str:
    """A block checkpoint is written, read back, and a torn one is refused."""
    path = Path(ctx["tmp"]) / "cp.json"
    records = [{"instance": "proj__repo-00003", "trial": 1, "infra": False,
                "usage": {"source": "gateway", "prompt_tokens": 9, "completion_tokens": 3},
                "verdict": "pass", "worker_pass": True}]
    B.write_checkpoint(path, {"count": 1, "records": []}, records=records, trial=1, block=2,
                       blocks_total=4)
    got = B.read_checkpoint(path)
    need(got["records"] == records, "the records did not round-trip")
    need(got["next"] == {"trial": 1, "block": 3, "blocks_total": 4},
         f"resume point is {got['next']!r}")
    summary = B.summarize(got["records"], expected_instances=1, expected_trials=1, pilot=True)
    need(summary["tokens"]["total"] == 12, f"the resumed records do not summarize: {summary['tokens']}")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["records"].append({"instance": "torn"})
    path.write_text(json.dumps(data), encoding="utf-8")
    try:
        B.read_checkpoint(path)
    except B.BenchError:
        pass
    else:
        raise JointFailed("a torn checkpoint was accepted")
    return "write/read/summarize OK; a torn checkpoint is refused"


# ------------------------------------------------------------------ registry + main

JOINTS = [
    ("config", joint_config),
    ("brief-lint", joint_brief_lint),
    ("dispatch", joint_dispatch),
    ("worker-edit", joint_worker_edit),
    ("acceptance", joint_acceptance),
    ("patch", joint_patch),
    ("metering", joint_metering),
    ("status-json", joint_status_json),
    ("dashboard", joint_dashboard),
    ("classify", joint_classify),
    ("bare-arm", joint_bare_arm),
    ("infra-retry", joint_infra_retry),
    ("checkpoint", joint_checkpoint),
]
JOINT_NAMES = [name for name, _ in JOINTS]


def build_ctx(tmp: Path) -> dict:
    """The shared fixture: a throwaway repo, a project config and the scripted model server."""
    from eval.fake_openai import FakeOpenAI

    server = FakeOpenAI().start()
    server.add("[E2E]", FIX_SCRIPT)
    repo = make_repo(tmp)
    write_config(repo, server.url)
    env = {"AGENTKIT_HOME": str(tmp / "home"), "FAKE_KEY": "fk-" + "e2e" + "0" * 20,
           "XDG_DATA_HOME": str(tmp / "xdg")}
    (tmp / "home").mkdir(exist_ok=True)
    return {"tmp": tmp, "repo": repo, "env": env, "server": server}


def select_joints(only: list, skip: list) -> list:
    """--only/--skip, in registry order, validated so a typo cannot silently run nothing."""
    unknown = [n for n in list(only) + list(skip) if n not in JOINT_NAMES]
    if unknown:
        raise SystemExit(f"unknown joint(s): {', '.join(unknown)}; choose from {', '.join(JOINT_NAMES)}")
    chosen = [j for j in JOINTS if (not only or j[0] in only) and j[0] not in skip]
    if not chosen:
        raise SystemExit("no joint selected")
    return chosen


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", action="append", default=[], metavar="JOINT",
                    help=f"run only these joints ({', '.join(JOINT_NAMES)})")
    ap.add_argument("--skip", action="append", default=[], metavar="JOINT", help="skip these joints")
    ap.add_argument("--list", action="store_true", help="print the joints and exit")
    ap.add_argument("--keep", action="store_true", help="keep the temp directory (for debugging)")
    ap.add_argument("--json", default="", help="also write the results to this JSON file")
    a = ap.parse_args(argv)
    if a.list:
        print("\n".join(JOINT_NAMES))
        return 0
    chosen = select_joints(a.only, a.skip)
    tmp = Path(tempfile.mkdtemp(prefix="ak-e2e-joints-"))
    ctx = {}
    results = []
    try:
        ctx = build_ctx(tmp)
        for name, fn in chosen:
            results.append(run_joint(name, fn, ctx))
            print(format_results(results[-1:]).splitlines()[0], flush=True)
    finally:
        server = ctx.get("server")
        if server is not None:
            server.stop()
        if not a.keep:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print(f"kept: {tmp}")
    print()
    print(format_results(results))
    if a.json:
        Path(a.json).write_text(json.dumps({"joints": results, "failed": exit_code(results)},
                                           indent=2) + "\n", encoding="utf-8")
    return exit_code(results)


if __name__ == "__main__":
    raise SystemExit(main())
