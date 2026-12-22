# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""SWE-bench Lite benchmark for AgentKit workers (40 instances x 3 trials).

This harness is the answer to the "fake-model harness cannot feel context value" review
finding. It runs real AgentKit tasks against public SWE-bench Lite instances and measures
tokens from the WP0 gateway ledger, never from self-report.

What it deliberately does NOT do:
  * no gold patch, test patch, hints, FAIL_TO_PASS/PASS_TO_PASS names or repo/base commit
    are put into the worker goal. The worker sees only ``problem_statement``.
  * no fake model. ``--dry-run`` only prints the frozen selection and writes no quota-using
    records; a real run requires explicit model/gateway options.
  * no self-declared success. Worker verdict is recorded as context; resolved/unresolved
    comes from the official SWE-bench evaluator over each trial's predictions.jsonl.

Usage::

  # offline selection audit (no network, no model, no quota)
  python -m eval.swebench_lite_bench --instances SWE-bench_Lite_test.jsonl --out /tmp/sl.json

  # real run (spends quota)
  python -m eval.swebench_lite_bench --real --instances SWE-bench_Lite_test.jsonl \
    --repos-dir /var/cache/swebench-repos --work-dir /var/tmp/ak-swelite \
    --backend builtin --model gw --base-url http://127.0.0.1:3000/v1 \
    --model-id MODEL_ID --key-env GW_KEY --gateway-db /var/lib/new-api/one-api.db \
    --evaluate --run-id ak-swelite-001 --out /tmp/sl-real.json

  # bare-model arm: the same instance, checkout and budget, but no AgentKit loop at all --
  # one gateway chat completion that is asked for a unified diff. Patch files, records and
  # compute accounting are identical, so the two arms are comparable (GW_URL/GW_KEY env)
  python -m eval.swebench_lite_bench --real ... --arm bare --out bare.json

  # benchmark arms (upgrade queue item 1): same selection, same compute per run, tagged by arm;
  # resolved still only from the official evaluator (the independent oracle)
  python -m eval.swebench_lite_bench --real ... --arm baseline --arm-token-budget 400000 --out a.json
  python -m eval.swebench_lite_bench --real ... --arm routed --arm-token-budget 400000 \
    --arm-config $'[routing]\nenabled = true' --out b.json
  python -m eval.swebench_lite_bench compare a.json b.json --out arms.json

  # no-prose blind ablation (queue item 6c): prose zones at 0, arm label hashed in the records;
  # the name lives only in the key file and compare reveals it
  python -m eval.swebench_lite_bench --real ... --arm noprose --arm-preset no-prose \
    --arm-token-budget 400000 --blind --blind-key keys/noprose.json --out c.json
  python -m eval.swebench_lite_bench compare a.json c.json --keys keys/noprose.json --out arms.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable

DATASET = "princeton-nlp/SWE-bench_Lite"
INSTANCE_COUNT = 40
TRIALS = 3
MIN_INSTANCES = 30
MAX_INSTANCES = 50
PILOT_MIN_INSTANCES = 1
PILOT_MAX_TRIALS = 3
SELECTION_SEED = 20261220
UNMEASURED = "unmeasured"

# Never allow these fields to become part of a worker goal. Even hints_text can name the
# fix; FAIL_TO_PASS/PASS_TO_PASS can point the worker straight at the hidden acceptance.
FORBIDDEN_GOAL_FIELDS = (
    "patch", "test_patch", "hints_text", "FAIL_TO_PASS", "PASS_TO_PASS",
    "version", "environment_setup_commit", "created_at", "repo", "base_commit",
    "instance_id",
)
REQUIRED_FIELDS = ("instance_id", "repo", "base_commit", "problem_statement")

INFRA_MARKERS = (
    "429", "quota", "rate limit", "ratelimit", "timeout", "timed out",
    "network", "connection", "401", "403", "auth", "sandbox unavailable",
)


class BenchError(ValueError):
    """The benchmark inputs cannot support a trustworthy run."""


class InfraError(BenchError):
    """The harness's own infrastructure failed (repo cache, checkout, evaluator host).

    A trial that dies on one of these is an *infra* failure, never a worker failure: the
    worker never saw the task, so the run says nothing about its capability.
    """


class TokenReconciliationError(BenchError):
    """Metering claims to have measured runs but the ledger adds up to nothing.

    Raised loudly instead of reporting ``0`` tokens: a zero here means the metering is broken
    (wrong usage token, wrong gateway DB, ledger not flushed), not that the runs were free.
    """


# Only the official SWE-bench evaluator may set ``resolved``. A worker verdict, a pilot or a
# missing evaluation leaves it unmeasured.
RESOLVED_BY = "swebench-evaluator"


# Arm names are labels in report/predictions paths: short, filesystem-safe.
ARM_RE = r"^[a-z][a-z0-9_-]{0,31}$"

# Run strategies selected by --arm. "agentkit" is the existing behaviour (a real AgentKit task);
# "bare" is the no-harness control: one gateway chat completion asked for a patch.
ARM_STRATEGIES = ("agentkit", "bare")
DEFAULT_STRATEGY = "agentkit"


# ------------------------------------------------------------------ corpus / selection


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_instances(path) -> list:
    """Load SWE-bench Lite rows from JSON, JSONL or a dict with a ``test`` split."""
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as e:
        raise BenchError(f"cannot read instances {p}: {e}") from None
    try:
        data = json.loads(raw)
    except ValueError:
        rows = []
        for line in raw.splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError as e:
                    raise BenchError(f"bad JSONL line in {p}: {e}") from None
        data = rows
    if isinstance(data, dict):
        rows = data.get("test") or data.get("instances")
        if rows is None and "instance_id" in data:
            rows = [data]  # a one-row JSONL file parses as a single object, not a wrapper
    else:
        rows = data
    if not isinstance(rows, list) or not rows:
        raise BenchError("instances must be a non-empty JSON/JSONL list or a dict with test|instances")
    out = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise BenchError(f"instances[{i}] must be an object")
        missing = [k for k in REQUIRED_FIELDS if not str(row.get(k) or "").strip()]
        if missing:
            raise BenchError(f"instances[{i}] missing required fields: {', '.join(missing)}")
        out.append(dict(row))
    return out


def instances_sha256(path) -> str:
    return _sha256_bytes(Path(path).read_bytes())


def select_instances(instances: list, count: int = INSTANCE_COUNT, seed: int = SELECTION_SEED,
                     *, pilot: bool = False) -> list:
    """Deterministic, content-addressed selection. No hand-picking after seeing results."""
    lo = PILOT_MIN_INSTANCES if pilot else MIN_INSTANCES
    if not lo <= count <= MAX_INSTANCES:
        raise BenchError(f"count must be {lo}-{MAX_INSTANCES}, got {count}")
    ids = [str(r["instance_id"]) for r in instances]
    if len(set(ids)) != len(ids):
        raise BenchError("duplicate instance_id in dataset")
    if len(instances) < count:
        raise BenchError(f"dataset has {len(instances)} rows, need {count}")
    keyed = sorted(instances, key=lambda r: (_sha256_bytes(f"{seed}:{r['instance_id']}".encode()),
                                             str(r["instance_id"])))
    return [dict(r) for r in keyed[:count]]


def goal(instance: dict) -> str:
    """The only text the worker sees from the benchmark row."""
    return str(instance["problem_statement"]).strip()


def goal_is_clean(instance: dict, text: str) -> bool:
    """True when no forbidden dataset field leaked into the worker goal."""
    body = text or ""
    for field in FORBIDDEN_GOAL_FIELDS:
        value = instance.get(field)
        if value in (None, "", [], {}):
            continue
        if isinstance(value, (list, dict)):
            value = json.dumps(value, sort_keys=True, ensure_ascii=False)
        if str(value).strip() and str(value).strip() in body:
            return False
    return True


def predictions(instance: dict, trial: int, patch: str, model_label: str) -> dict:
    """One SWE-bench prediction. No test/gold fields are copied into it."""
    return {"instance_id": str(instance["instance_id"]),
            "model_name_or_path": model_label,
            "model_patch": patch}


# ------------------------------------------------------------------ token accounting


def usage_tokens(usage) -> Optional[int]:
    """prompt+completion from a gateway record; None unless it was actually measured."""
    if not isinstance(usage, dict) or usage.get("source") != "gateway":
        return None
    try:
        return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return None


def usage_prompt(usage) -> Optional[int]:
    if not isinstance(usage, dict) or usage.get("source") != "gateway":
        return None
    try:
        return int(usage.get("prompt_tokens") or 0)
    except (TypeError, ValueError):
        return None


def usage_completion(usage) -> Optional[int]:
    if not isinstance(usage, dict) or usage.get("source") != "gateway":
        return None
    try:
        return int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return None


def reconcile_tokens(records: list) -> None:
    """Fail loudly when gateway-sourced metering adds up to zero.

    A record whose usage claims ``source == "gateway"`` but carries 0 prompt + completion
    tokens, or a set of measured runs whose total is 0, means the metering pipe is broken.
    Reporting that as ``0`` would let a broken ledger look like a cheap run.
    """
    zero = []
    measured = 0
    total = 0
    for r in records:
        t = usage_tokens(r.get("usage"))
        if t is None:
            continue
        measured += 1
        total += t
        if t <= 0:
            zero.append(f"{r.get('instance')}#t{r.get('trial')}")
    if zero:
        raise TokenReconciliationError(
            f"token reconciliation failed: {len(zero)} gateway-metered run(s) report 0 tokens "
            f"({', '.join(zero[:5])}{'...' if len(zero) > 5 else ''}); check --usage-prefix, "
            "--gateway-db and that the gateway ledger was flushed. Refusing to report 0.")
    if measured and total <= 0:
        raise TokenReconciliationError(
            f"token reconciliation failed: measured_runs={measured} but tokens=0; refusing to report 0")


# ------------------------------------------------------------------ gateway ledger lookup
#
# The bench passes ``--usage-token swelite-<instance>-t<trial>``, but that is only the name AgentKit
# records on the task: the gateway writes the name OF THE API KEY IT SERVED into
# ``logs.token_name``. A bench run reuses one key, so the name the bench asked for matches zero
# rows even when every request went through the gateway and was billed -- reconcile reported 0 for
# runs that were fully metered. The lookup therefore walks from most to least specific and says
# which one matched, so a weaker attribution is visible instead of silent:
#
#   1. ``token`` + ``model``           the key itself is named per trial (best)
#   2. ``token`` (any model)           the model id changed under one token name
#   3. ``model`` + the trial window    the only facts the bench really has: weaker attribution,
#                                      recorded as ``attribution="window+model"``
#
# A trial's window is its own wall-clock start/end, so a fallback can never pick up another
# trial's rows (trials of one instance are minutes apart, and this never crosses instances).

LOOKUP_ATTRIBUTIONS = ("token+model", "token", "window+model")


def _open_ledger(db_path):
    """Open the gateway SQLite read-only (URI ``mode=ro``), or return (None, reason)."""
    import sqlite3

    path = Path(str(db_path or "").strip()).expanduser()
    if not str(db_path or "").strip():
        return None, "no gateway database given (--gateway-db)"
    if not path.is_file():
        return None, f"gateway database not found: {path}"
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        con.execute("PRAGMA query_only = ON")
        columns = {row[1] for row in con.execute("PRAGMA table_info(logs)").fetchall()}
    except Exception as e:  # sqlite3.Error and anything the URI cannot express
        return None, f"gateway database unreadable: {e}"[:200]
    if "prompt_tokens" not in columns or "created_at" not in columns:
        con.close()
        return None, "gateway database has no logs(prompt_tokens, created_at) table"
    return con, ""


def _ledger_sum(con, where: str, params: tuple) -> dict:
    row = con.execute(
        "SELECT COUNT(*), COALESCE(SUM(prompt_tokens), 0), "
        "COALESCE(SUM(completion_tokens), 0) FROM logs WHERE " + where, params).fetchone()
    return {"requests": int(row[0] or 0), "prompt_tokens": int(row[1] or 0),
            "completion_tokens": int(row[2] or 0)}


def gateway_usage(db_path, *, token_name: str = "", models=(), start_epoch, end_epoch) -> dict:
    """Sum one trial's gateway rows, most specific attribution first. Never raises, never writes."""
    try:
        start, end = int(start_epoch), int(end_epoch)
    except (TypeError, ValueError):
        return {"source": UNMEASURED, "reason": "trial time window is unknown"}
    if end < start:
        return {"source": UNMEASURED, "reason": "trial time window is invalid"}
    names = []
    for name in (models if isinstance(models, (list, tuple)) else [models]):
        text = str(name or "").strip()
        if text and text not in names:
            names.append(text)
    token = str(token_name or "").strip()
    con, why = _open_ledger(db_path)
    if con is None:
        return {"source": UNMEASURED, "reason": why}
    attempts = []
    try:
        if token:
            for model in names:
                attempts.append(("token+model",
                                 "token_name = ? AND model_name = ? AND created_at BETWEEN ? AND ?",
                                 (token, model, start, end)))
            attempts.append(("token", "token_name = ? AND created_at BETWEEN ? AND ?",
                             (token, start, end)))
        for model in names:
            attempts.append(("window+model", "model_name = ? AND created_at BETWEEN ? AND ?",
                             (model, start, end)))
        seen = {}
        for attribution, where, params in attempts:
            got = _ledger_sum(con, where, params)
            seen[attribution] = got["requests"]
            if got["requests"]:
                return {"source": "gateway", "prompt_tokens": got["prompt_tokens"],
                        "completion_tokens": got["completion_tokens"],
                        "requests": got["requests"], "attribution": attribution,
                        "token": token, "model": names[0] if names else "",
                        "window": {"start": start, "end": end}}
    except Exception as e:  # sqlite3.Error, a missing column, a locked file
        return {"source": UNMEASURED, "reason": f"gateway ledger query failed: {e}"[:200]}
    finally:
        try:
            con.close()
        except Exception:
            pass
    return {"source": UNMEASURED,
            "reason": "no gateway rows for this trial's token name, model or window",
            "attempts": seen}


def reconcile_usage(usage, *, gateway_db: str = "", token_name: str = "", models=(),
                    start_epoch=None, end_epoch=None) -> dict:
    """The trial's usage, re-read from the ledger when the report's own number is unusable.

    A report can legitimately carry ``unmeasured`` (accounting off) or a gateway figure of 0 (the
    name mismatch above). Both cases fall through to the ledger instead of being reported as 0 or
    thrown away; when the ledger cannot answer either, the original reason is kept and extended so
    the report says what was tried.
    """
    measured = usage_tokens(usage)
    if measured is not None and measured > 0:
        return usage
    if not gateway_db or start_epoch is None:
        return usage if isinstance(usage, dict) else {"source": UNMEASURED, "reason": "no usage"}
    found = gateway_usage(gateway_db, token_name=token_name, models=models,
                          start_epoch=start_epoch, end_epoch=end_epoch)
    if found.get("source") == "gateway" and (usage_tokens(found) or 0) > 0:
        if isinstance(usage, dict) and usage.get("reason"):
            found["report_reason"] = str(usage["reason"])[:200]
        return found
    base = dict(usage) if isinstance(usage, dict) else {"source": UNMEASURED,
                                                       "reason": "report.json has no usage key"}
    if found.get("reason"):
        base["reason"] = (f"{base.get('reason') or ''}; ledger fallback: {found['reason']}").strip("; ")[:300]
    return base


def official_resolved(rec: dict):
    """``resolved`` only when the official evaluator set it; otherwise None (unmeasured)."""
    value = rec.get("resolved")
    if not isinstance(value, bool):
        return None
    if rec.get("resolved_by") != RESOLVED_BY:
        raise BenchError(
            f"record {rec.get('instance')}#t{rec.get('trial')} carries resolved={value} without "
            f"resolved_by={RESOLVED_BY!r}; only the official SWE-bench evaluator may resolve a run "
            "(worker verdicts are context, never a substitute)")
    return value


def summarize(records: list, *, expected_instances: int, expected_trials: int = TRIALS,
              pilot: bool = False, arm_token_budget: Optional[int] = None) -> dict:
    """Aggregate runs without ever treating unmeasured tokens or resolution as zero."""
    reconcile_tokens(records)
    per_instance = {}
    for rec in records:
        iid = str(rec.get("instance") or "")
        per_instance.setdefault(iid, []).append(rec)
    token_values = [usage_tokens(r.get("usage")) for r in records]
    measured = [t for t in token_values if t is not None]
    prompts = [usage_prompt(r.get("usage")) for r in records]
    completions = [usage_completion(r.get("usage")) for r in records]
    measured_prompts = [v for v in prompts if v is not None]
    measured_completions = [v for v in completions if v is not None]
    resolved_values = [v for v in (official_resolved(r) for r in records) if v is not None]
    expected_runs = expected_instances * expected_trials
    # An instance the harness could not run is pair excluded: paired arms drop it, so it is
    # neither a worker failure nor an unresolved run and must not block "complete".
    pair_excluded = [r for r in records if r.get("pair_excluded")]
    pair_ids = sorted({str(r.get("instance") or "") for r in pair_excluded})
    effective_runs = max(0, expected_runs - len(pair_excluded))
    reportable_runs = len(records) - len(pair_excluded)
    reasons = []
    for r in records:
        if r.get("pair_excluded"):
            continue
        if usage_tokens(r.get("usage")) is None:
            reasons.append({"instance": r.get("instance"), "trial": r.get("trial"),
                            "reason": (r.get("usage") or {}).get("reason", "unmeasured")})
    out = {
        "runs": len(records),
        "expected_runs": expected_runs,
        "instances": len(per_instance),
        "trials": expected_trials,
        "evaluated": len(resolved_values),
        "resolved": sum(resolved_values) if resolved_values else UNMEASURED,
        "resolve_rate": round(sum(resolved_values) / len(resolved_values), 4) if resolved_values else None,
        "tokens": {
            "measured_runs": len(measured),
            "unmeasured_runs": len(records) - len(measured),
            "prompt_tokens": sum(measured_prompts),
            "completion_tokens": sum(measured_completions),
            "total": sum(measured),
            "mean_per_measured_run": round(sum(measured) / len(measured), 2) if measured else None,
        },
        "infra_excluded_runs": sum(1 for r in records if r.get("infra")),
        "infra_by_kind": _infra_by_kind(records),
        "pair_excluded_runs": len(pair_excluded),
        "pair_excluded_instances": pair_ids,
        "unmeasured_reasons": reasons,
        "status": ("incomplete" if pilot else
                   ("complete" if reportable_runs == effective_runs
                    and len(resolved_values) == effective_runs
                    and len(measured) == effective_runs else "incomplete")),
        **({"pilot": True, "reason": "pilot"} if pilot else {}),
    }
    if arm_token_budget is not None:
        # Compute matching: a measured run above the shared per-run cap breaks the comparison;
        # an unmeasured run cannot prove it stayed inside, so it is counted separately.
        over = [f"{r.get('instance')}#t{r.get('trial')}" for r in records
                if (usage_tokens(r.get("usage")) or 0) > arm_token_budget]
        out["compute"] = {"token_budget_per_run": int(arm_token_budget),
                          "over_budget_runs": over,
                          "unverified_runs": reportable_runs - len(measured),
                          "matched": not over and len(measured) == len(records)}
    return out


def _infra_by_kind(records: list) -> dict:
    out = {}
    for r in records:
        if r.get("infra"):
            kind = str(r.get("infra_kind") or "other")
            out[kind] = out.get(kind, 0) + 1
    return out


# ------------------------------------------------------------------ real workers


def _is_infra(reason: str) -> bool:
    text = str(reason or "").lower()
    return any(m in text for m in INFRA_MARKERS)


# A blip is worth exactly one more attempt: a rate limit (429), an overloaded host (503) or
# the network dying under us. Retrying anything else (a broken checkout, a worker that failed
# the acceptance gate) would only spend quota twice on the same known answer.
RETRYABLE_MARKERS = (
    "429", "503", "rate limit", "ratelimit", "too many requests", "service unavailable",
    "connection", "network", "unreachable", "reset by peer", "temporary failure",
)

# An instance the harness could not run for its own reasons is dropped from the paired
# comparison. It is not a worker failure and it is not an "unresolved" instance either.
PAIR_EXCLUDED = "pair_excluded"


def is_retryable_infra(rec: dict) -> bool:
    """True when this failed trial is a transient infra blip worth one retry."""
    if not isinstance(rec, dict) or not rec.get("infra"):
        return False
    if str(rec.get("infra_kind") or "") == "repo_cache":
        return False  # a bad checkout stays bad; a retry only burns time and quota
    text = " ".join(str(rec.get(k) or "") for k in ("error", "reason", "infra_kind")).lower()
    return any(m in text for m in RETRYABLE_MARKERS)


def mark_pair_excluded(rec: dict, why: str = "") -> dict:
    """Drop this instance from the paired arms: infra broke it, no worker verdict applies."""
    reason = why or rec.get("error") or rec.get("infra_kind") or "infra failure"
    rec["pair_excluded"] = True
    rec["pair_excluded_reason"] = str(reason)[:300]
    rec["resolution"] = PAIR_EXCLUDED
    # A run the harness could not perform must never carry a verdict, not even one that
    # happened to be written before the failure.
    rec.pop("resolved", None)
    rec.pop("resolved_by", None)
    rec["worker_pass"] = False
    return rec


def run_with_retry(attempt, *, retries: int = 1, delay: float = 2.0, sleep=None) -> dict:
    """Run one trial, retrying a transient infra failure once.

    ``attempt()`` returns the trial record. If that record is an infra failure of the
    retryable kind (429/503/network) the trial is run again, at most ``retries`` times. A
    record that is *still* infra-failing is marked ``pair_excluded`` rather than left as an
    unresolved failure, so paired arms drop the instance instead of scoring it.
    """
    if sleep is None:
        sleep = time.sleep
    rec = attempt() or {}
    attempts = 1
    while attempts <= retries and is_retryable_infra(rec):
        if delay:
            sleep(delay)
        rec = attempt() or {}
        attempts += 1
    rec["attempts"] = attempts
    if rec.get("infra"):
        mark_pair_excluded(rec)
    return rec


def real_config(backend: str, model: str, *, base_url="", model_id="", key_env="",
                worker_config="", gateway_db="", sandbox_mode="policy",
                context=None, price_in=0.0, price_out=0.0, arm_config="") -> str:
    """The per-task config. Token metering is enabled only when a gateway DB is supplied."""
    text = (worker_config or "").rstrip()
    if arm_config:
        text = (text + "\n\n" if text else "") + arm_config.strip()
    if backend == "builtin":
        if not base_url or not model_id:
            raise BenchError("real builtin runs need --base-url and --model-id")
        block = [f"[models.{model}]", f"base_url = {json.dumps(base_url)}",
                 f"model = {json.dumps(model_id)}"]
        if key_env:
            block.append(f"key_env = {json.dumps(key_env)}")
        if context:
            block.append(f"context = {int(context)}")
        block += [f"price_in = {float(price_in)}", f"price_out = {float(price_out)}"]
        text = "\n".join(block) + ("\n\n" + text if text else "")
    if "[sandbox]" not in text:
        text += f'\n\n[sandbox]\nmode = {json.dumps(sandbox_mode)}\n'
    if gateway_db:
        text += f'\n[usage]\nenabled = true\ngateway_db = {json.dumps(gateway_db)}\n'
    return text.strip() + "\n"


def _git(args: list, cwd: Path, *, timeout=300) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          timeout=timeout, check=False)


def repo_source(repo: str) -> str:
    source = str(repo)
    if not source.startswith(("http://", "https://", "/", ".")):
        source = f"https://github.com/{source}.git"
    return source


def repo_cache(repos_dir, repo: str) -> Path:
    """One mirror per *repository* (not per instance): 40 instances share a handful of repos."""
    return Path(repos_dir) / (re_slug(str(repo)) + ".git")


def _commit_present(cache: Path, sha: str) -> bool:
    r = subprocess.run(["git", "--git-dir", str(cache), "cat-file", "-e", f"{sha}^{{commit}}"],
                       capture_output=True, text=True, timeout=120, check=False)
    return r.returncode == 0


def prefetch_repos(instances: list, repos_dir, *, clone=True, timeout=1800) -> dict:
    """Pre-clone every repo mirror and verify every base commit exists in it.

    Runs before any worker is started, so a clone or base-commit problem is found up front
    and charged to infrastructure instead of to a worker (pilot: 2 of 5 instances died on
    clone/checkout). Returns ``{"repos": {repo: {...}}, "instances": {iid: {...}}, "ok": bool}``.
    """
    repos_dir = Path(repos_dir)
    repos_dir.mkdir(parents=True, exist_ok=True)
    repos = {}
    for repo in sorted({str(r["repo"]) for r in instances}):
        cache = repo_cache(repos_dir, repo)
        entry = {"cache": str(cache), "ok": False, "error": None, "cloned": False}
        if not cache.exists() and clone:
            try:
                r = subprocess.run(["git", "clone", "--mirror", "--quiet", repo_source(repo), str(cache)],
                                   capture_output=True, text=True, timeout=timeout, check=False)
            except (OSError, subprocess.TimeoutExpired) as e:
                r = None
                entry["error"] = f"clone failed: {e}"[:500]
            if r is not None and r.returncode:
                entry["error"] = f"clone failed: {r.stderr[-300:]}"
                shutil.rmtree(cache, ignore_errors=True)
            elif r is not None:
                entry["cloned"] = True
        if cache.exists() and not entry["error"]:
            entry["ok"] = True
        elif not entry["error"]:
            entry["error"] = "repo cache missing"
        repos[repo] = entry
    per_instance = {}
    for inst in instances:
        iid, repo, sha = str(inst["instance_id"]), str(inst["repo"]), str(inst["base_commit"])
        entry = repos[repo]
        if not entry["ok"]:
            per_instance[iid] = {"ok": False, "error": entry["error"]}
        elif not _commit_present(Path(entry["cache"]), sha):
            per_instance[iid] = {"ok": False, "error": f"base commit {sha[:12]} not in cache"}
        else:
            per_instance[iid] = {"ok": True, "error": None}
    return {"ok": all(v["ok"] for v in per_instance.values()), "repos": repos,
            "instances": per_instance}


def prepare_repo(instance: dict, *, repos_dir: Path, workdir: Path, trial: int) -> Path:
    """Check out the SWE-bench base commit from the pre-fetched cache.

    Never clones from the network here: a missing cache, a failed local clone or a checkout
    that does not land exactly on ``base_commit`` is an :class:`InfraError`.
    """
    cache = repo_cache(repos_dir, str(instance["repo"]))
    if not cache.exists():
        raise InfraError(f"repo cache missing for {instance['repo']} (run --prefetch first)")
    slug = re_slug(str(instance["instance_id"]))
    dest = Path(workdir) / f"{slug}-t{trial}"
    if dest.exists():
        shutil.rmtree(dest)
    r = subprocess.run(["git", "clone", "--quiet", "--no-checkout", str(cache), str(dest)],
                       capture_output=True, text=True, timeout=600)
    if r.returncode:
        raise InfraError(f"local clone from cache failed: {r.stderr[-300:]}")
    base = str(instance["base_commit"])
    r = _git(["checkout", "--quiet", "--detach", base], dest)
    if r.returncode:
        raise InfraError(f"base checkout failed: {r.stderr[-300:]}")
    head = _git(["rev-parse", "HEAD"], dest)
    if head.returncode or head.stdout.strip() != base:
        raise InfraError(f"checkout verification failed: HEAD={head.stdout.strip()[:12]} "
                         f"expected {base[:12]}")
    dirty = _git(["status", "--porcelain"], dest)
    if dirty.returncode or dirty.stdout.strip():
        raise InfraError("checkout verification failed: working tree not clean at base commit")
    return dest


def re_slug(value: str) -> str:
    out = []
    for ch in value:
        out.append(ch if ch.isalnum() or ch in "-_." else "_")
    return "".join(out)[:120]


class Host:
    """Runs AgentKit exactly as a supervising AI would, parsing JSON stdout."""

    def __init__(self, root: Path, env: dict):
        self.root, self.env = root, env

    def __call__(self, *args) -> dict:
        argv = [PY, "-m", "agentkit", *map(str, args)]
        r = subprocess.run(argv, cwd=str(self.root), capture_output=True, text=True,
                           env=self.env, timeout=900)
        try:
            return json.loads(r.stdout)
        except ValueError:
            return {"ok": False, "error": {"what": (r.stdout[-300:] + "\n" + r.stderr[-300:]).strip()}}


def _wait_done(host: Host, tid: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            host("task", "cancel", tid)
            return {}
        wait = host("task", "wait", tid, "--timeout", str(max(1, min(60, int(remaining)))))
        data = wait.get("data") or {}
        if data.get("done") or wait.get("done"):
            return data
        if not wait.get("ok", True):
            return {}


# ------------------------------------------------------------------ patch extraction
#
# A worker never edits the checkout the bench cloned: AgentKit dispatches every task into its own
# git worktree, ``<root>/.agentkit/worktrees/<task-id>/`` on branch ``agentkit/<task-id>``. Diffing
# ``<root>`` therefore sees a clean tree and wrote a 0-byte patch for every trial of a real run
# (the pilot's "patch extraction empty" bug), while the worker's changes sat in the worktree the
# whole time. The patch is taken from the task worktree first and only then from the main
# checkout, and AgentKit's own admin directory (config, logs, tasks, other worktrees) is never part
# of a prediction.

WORKTREE_DIR = Path(".agentkit") / "worktrees"
AGENTKIT_PATHSPEC = ":(exclude).agentkit"


def _is_agentkit_path(path: str) -> bool:
    """True for anything under an ``.agentkit/`` directory, at the root or nested."""
    parts = [p for p in str(path or "").replace("\\", "/").split("/") if p]
    return ".agentkit" in parts


def strip_agentkit_sections(patch: str) -> str:
    """Drop every ``diff --git`` section that touches AgentKit's own admin directory.

    The pathspec already excludes ``.agentkit`` on the root, but a nested ``.agentkit`` (or a
    rename across it) would still leak into a prediction, so the sections are filtered by path as
    well. A patch without ``diff --git`` headers is returned untouched.
    """
    text = str(patch or "")
    if "diff --git " not in text:
        return text
    sections, current = [], None
    for line in text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current is not None:
                sections.append(current)
            current = [line]
        elif current is not None:
            current.append(line)
    if current is not None:
        sections.append(current)
    kept = []
    for sec in sections:
        paths = []
        m = re.match(r"diff --git a/(\S+) b/(\S+)", sec[0])
        if m:
            paths = [m.group(1), m.group(2)]
        for line in sec[1:]:
            if line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
                paths.append(line.split(" ", 1)[1].strip())
        if any(_is_agentkit_path(p) for p in paths):
            continue
        kept.append("".join(sec))
    return "".join(kept)


def patch_trees(root: Path, task_id: str = "") -> list:
    """Where a trial's edits can be, most specific first: task worktree, other worktrees, root.

    ``task_id`` is the id the dispatched task reported; its worktree wins. The remaining worktree
    directories are a fallback for a caller that did not keep the id, and the main checkout is the
    last resort (content can end up there when a worker or a person edits in place).
    """
    root = Path(root)
    base = root / WORKTREE_DIR
    trees = []
    if task_id:
        first = base / str(task_id)
        if first.is_dir():
            trees.append(first)
    if base.is_dir():
        try:
            for d in sorted(base.iterdir()):
                if d.is_dir() and d not in trees:
                    trees.append(d)
        except OSError:
            pass
    trees.append(root)
    return trees


def _diff_one_tree(tree: Path, base_commit: str) -> str:
    """``git diff base`` of one tree, untracked files included, ``.agentkit/`` excluded."""
    add = _git(["add", "-A", "--", ".", AGENTKIT_PATHSPEC], tree)
    if add.returncode == 0:
        d = _git(["diff", "--cached", "--binary", str(base_commit), "--", ".",
                  AGENTKIT_PATHSPEC], tree, timeout=600)
    else:
        # A locked or unwritable index still yields the tracked changes (untracked files are
        # then missing from the patch, which is honest: nothing was staged for them).
        d = _git(["diff", "--binary", str(base_commit), "--", ".", AGENTKIT_PATHSPEC],
                 tree, timeout=600)
    if d.returncode:
        raise BenchError(f"git diff failed in {tree}: {d.stderr[-300:]}")
    return strip_agentkit_sections(d.stdout)


def worker_patch(root: Path, base_commit: str, task_id: str = "") -> dict:
    """The trial's unified diff, taken from the task worktree and only then from the checkout.

    Returns ``{"patch": str, "source": "worktree"|"checkout"|None, "tree": path|None}`` so a
    report can say where the patch came from instead of silently carrying an empty one.
    """
    for tree in patch_trees(root, task_id):
        patch = _diff_one_tree(tree, base_commit)
        if patch.strip():
            kind = "worktree" if tree != Path(root) else "checkout"
            return {"patch": patch, "source": kind, "tree": str(tree)}
    return {"patch": "", "source": None, "tree": None}


def _worker_patch(root: Path, base_commit: str, task_id: str = "") -> str:
    """The patch text alone (see :func:`worker_patch` for the provenance)."""
    return worker_patch(root, base_commit, task_id)["patch"]


def run_real_one(instance: dict, trial: int, *, workdir: Path, repos_dir: Path, home: Path,
                 backend: str, model: str, base_url: str, model_id: str, key_env: str,
                 worker_config: str, gateway_db: str, usage_prefix: str,
                 budget_minutes: float, timeout: float, sandbox_mode: str,
                 context=None, price_in=0.0, price_out=0.0, arm: str = "",
                 arm_token_budget: Optional[int] = None, arm_config: str = "") -> dict:
    """One real trial. Spends quota; all failures are recorded, never silently skipped."""
    rec = {"instance": str(instance["instance_id"]), "repo": str(instance["repo"]),
           "trial": int(trial), "mode": "real", "backend": backend, "model": model,
           "verdict": None, "worker_pass": False, "infra": False,
           "usage": {"source": UNMEASURED, "reason": "run did not reach a metered report"},
           "patch_file": None, "patch_bytes": 0, "error": None}
    if arm:
        rec["arm"] = arm
    try:
        root = prepare_repo(instance, repos_dir=repos_dir, workdir=workdir, trial=trial)
        cfg = real_config(backend, model, base_url=base_url, model_id=model_id,
                          key_env=key_env, worker_config=worker_config,
                          gateway_db=gateway_db, sandbox_mode=sandbox_mode,
                          context=context, price_in=price_in, price_out=price_out,
                          arm_config=arm_config)
        (root / ".agentkit").mkdir(exist_ok=True)
        (root / ".agentkit" / "config.toml").write_text(cfg, encoding="utf-8")
        trial_home = Path(home) / f"t{trial}"
        trial_home.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["AGENTKIT_HOME"] = str(trial_home)
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT), env.get("PYTHONPATH")) if p)
        host = Host(root, env)
        token = f"{usage_prefix}-{re_slug(str(instance['instance_id']))}-t{trial}" if usage_prefix else ""
        check = shlex.join([PY, "-c", "0"])
        cmd = ["task", "create", goal(instance), "--check", check,
               "--backend", backend, "--model", model,
               "--budget-minutes", str(budget_minutes), "--allow-baseline-pass"]
        if token:
            cmd += ["--usage-token", token]
        if arm_token_budget:
            cmd += ["--budget-tokens", str(int(arm_token_budget))]
        started = time.monotonic()
        wall_start = int(time.time())
        created = host(*cmd)
        if not created.get("ok"):
            why = (created.get("error") or {}).get("what") or str(created.get("error"))
            rec["error"] = str(why)[:500]
            rec["infra"] = _is_infra(why)
            return rec
        tid = str((created.get("data") or {}).get("id") or "")
        if not tid:
            rec["error"] = "task create returned no id"
            return rec
        _wait_done(host, tid, timeout)
        report_path = root / ".agentkit" / "tasks" / tid / "report.json"
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
        task_path = root / ".agentkit" / "tasks" / tid / "task.json"
        task = json.loads(task_path.read_text(encoding="utf-8")) if task_path.exists() else {}
        usage = report.get("usage")
        rec["usage"] = usage if isinstance(usage, dict) else {
            "source": UNMEASURED, "reason": "report.json has no usage key"}
        rec["verdict"] = report.get("verdict")
        rec["worker_pass"] = bool(report.get("verdict") == "pass")
        rec["status"] = report.get("status")
        rec["reason"] = report.get("why") or task.get("reason")
        rec["rounds"] = task.get("rounds")
        rec["seconds"] = round(time.monotonic() - started, 2)
        rec["infra"] = _is_infra(rec.get("reason"))
        rec["usage"] = reconcile_usage(
            rec["usage"], gateway_db=gateway_db, token_name=token,
            models=[model_id, model], start_epoch=wall_start, end_epoch=int(time.time()))
        found = worker_patch(root, str(instance["base_commit"]), task_id=tid)
        rec["patch_source"] = found["source"]
        rec["patch_tree"] = found["tree"]
        rec["patch_empty_reason"] = (None if found["patch"].strip() else
                                     "the worker worktree and the checkout are both clean at "
                                     "the base commit; nothing was edited")
        patch_dir = Path(workdir) / "patches"
        patch_dir.mkdir(parents=True, exist_ok=True)
        p = patch_dir / f"{re_slug(str(instance['instance_id']))}-t{trial}.patch"
        p.write_text(found["patch"], encoding="utf-8")
        rec["patch_file"] = str(p)
        rec["patch_bytes"] = len(found["patch"].encode("utf-8"))
        return rec
    except InfraError as e:
        rec["error"] = str(e)[:500]
        rec["infra"] = True
        rec["infra_kind"] = "repo_cache"
        return rec
    except subprocess.TimeoutExpired as e:
        rec["error"] = f"timeout: {e}"
        rec["infra"] = True
        rec["infra_kind"] = "timeout"
        return rec
    except Exception as e:
        rec["error"] = str(e)[:500]
        rec["infra"] = _is_infra(str(e))
        return rec


# ------------------------------------------------------------------ bare-model arm

# The bare arm is the control condition of the benchmark: the *same* instance, the same clean
# checkout of the base commit and the same per-run budget, but none of AgentKit -- no pack, no
# tools, no verification loop. The model gets one turn to produce a patch. If a bare model
# matches the AgentKit arm, the harness added nothing; that is exactly what the arm is for.

BARE_INSTRUCTIONS = (
    "You are given a software defect report for a repository that is checked out at the exact\n"
    "commit where the defect was reported. Fix the defect by editing the repository.\n\n"
    "Answer with ONE unified diff that can be applied with `git apply` from the repository root\n"
    "(the output of `git diff`). Wrap it in a single ```diff fenced block and put nothing but\n"
    "the diff inside that block. Do not explain the change and do not ask questions.\n"
    "If you cannot produce a patch, answer with the single word: IMPOSSIBLE\n"
)

DIFF_START_MARKERS = ("diff --git ", "--- a/", "Index: ")


def bare_prompt(instance: dict) -> str:
    """The bare arm's whole prompt: instructions plus the problem statement, nothing else.

    Built from :func:`goal` on purpose, so the bare arm sees exactly the same text as the
    AgentKit arm and no gold patch, test patch, hints or commit hints can leak in.
    """
    return BARE_INSTRUCTIONS + "\nProblem statement:\n\"\"\"\n" + goal(instance) + "\n\"\"\"\n"


def _clean_diff(text: str) -> str:
    body = str(text or "").replace("\r\n", "\n").strip("\n")
    return (body + "\n") if body.strip() else ""


def _cut_fence(lines: list) -> list:
    out = []
    for line in lines:
        if line.strip().startswith("```"):
            break
        out.append(line)
    return out


DIFF_LINE_PREFIXES = (
    "diff --git ", "diff --cc ", "diff --combined ", "index ", "--- ", "+++ ", "@@",
    "\\ No newline", "old mode ", "new mode ", "new file mode ", "deleted file mode ",
    "similarity index ", "dissimilarity index ", "rename from ", "rename to ",
    "copy from ", "copy to ", "Binary files ", "GIT binary patch", "literal ", "delta ",
)


def _cut_prose(lines: list) -> list:
    """Unfenced answers trail off into prose; a diff line starts with ' ', '+', '-', '@' or
    one of the git headers, so the first line that does neither ends the patch."""
    out = []
    for line in lines:
        if not line.strip():
            out.append(line)
        elif line[0] in " +-@" or line.startswith(DIFF_LINE_PREFIXES):
            out.append(line)
        else:
            break
    return out


def extract_diff(text) -> str:
    """Pull the unified diff out of a model answer, whatever wrapping it used.

    Tried in order: a ```diff/```patch fenced block, any fenced block that holds a diff, an
    unfenced ``diff --git`` run, and finally a bare ``---``/``+++`` pair. Returns ``""`` when
    the answer contains no diff at all (the caller records that as an empty prediction, never
    as a pass).
    """
    body = str(text or "").replace("\r\n", "\n")
    if not body.strip():
        return ""
    for m in re.finditer(r"```[ \t]*([A-Za-z0-9_+.-]*)[ \t]*\n(.*?)```", body, re.S):
        lang, inner = m.group(1).lower(), m.group(2)
        if lang in ("diff", "patch") or "diff --git " in inner:
            cleaned = _clean_diff(inner)
            if cleaned:
                return cleaned
    lines = body.split("\n")
    for i, line in enumerate(lines):
        if line.startswith("diff --git "):
            return _clean_diff("\n".join(_cut_prose(_cut_fence(lines[i:]))))
    for i, line in enumerate(lines):
        if line.startswith("--- a/") or line.startswith("--- "):
            if any(x.startswith("+++ ") for x in lines[i + 1:i + 3]):
                return _clean_diff("\n".join(_cut_prose(_cut_fence(lines[i:]))))
    return ""


def gateway_url(env=None) -> str:
    """The gateway base URL for the bare arm: ``--base-url`` style value from env GW_URL."""
    source = os.environ if env is None else env
    return str(source.get("GW_URL") or "").strip()


def chat_completions_url(base: str) -> str:
    """``GW_URL`` may be a host, a ``/v1`` root or the full endpoint; accept all three."""
    root = str(base or "").strip().rstrip("/")
    if not root:
        return ""
    if root.endswith("/chat/completions"):
        return root
    return root + "/chat/completions"


def http_post_json(url: str, key: str, payload: dict, timeout: float) -> dict:
    """One JSON POST. Kept separate so tests can stub the network here or at urlopen."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - explicit gw URL
        raw = resp.read().decode("utf-8", "replace")
    try:
        out = json.loads(raw)
    except ValueError as e:
        raise BenchError(f"gateway returned non-JSON: {e}: {raw[:200]}") from None
    if not isinstance(out, dict):
        raise BenchError("gateway returned a non-object JSON body")
    return out


def bare_completion(prompt: str, *, url: str, key: str = "", model: str, timeout: float = 900,
                   temperature: float = 0.0, max_tokens: Optional[int] = None) -> dict:
    """One chat completion. Usage stays ``gateway``-sourced so token accounting is real."""
    if not url:
        raise BenchError("bare arm needs the gateway URL (env GW_URL or --base-url)")
    if not str(model or "").strip():
        raise BenchError("bare arm needs a model id (--model-id or --model)")
    payload = {"model": str(model), "temperature": float(temperature),
               "messages": [{"role": "user", "content": prompt}]}
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    resp = http_post_json(url, key, payload, timeout)
    try:
        content = resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise BenchError(f"gateway response has no choices[0].message.content: {e}") from None
    usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
    if "prompt_tokens" in usage or "completion_tokens" in usage:
        try:
            measured = {"source": "gateway",
                        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                        "completion_tokens": int(usage.get("completion_tokens") or 0)}
        except (TypeError, ValueError):
            measured = {"source": UNMEASURED, "reason": "gateway usage was not numeric"}
    else:
        measured = {"source": UNMEASURED, "reason": "gateway response carried no usage"}
    return {"content": str(content or ""), "usage": measured}


def run_bare_one(instance: dict, trial: int, *, workdir: Path, repos_dir: Path,
                 model: str, model_id: str = "", base_url: str = "", gateway_key: str = "",
                 budget_minutes: float = 30.0, timeout: float = 1800, sandbox_mode: str = "",
                 arm: str = "", arm_token_budget=None, gateway_db: str = "",
                 temperature: float = 0.0) -> dict:
    """One bare-arm trial: same checkout, same budget, single shot, patch file like the other arm.

    Nothing here may declare success: ``resolved`` stays unset until the official evaluator runs.
    """
    rec = {"instance": str(instance["instance_id"]), "repo": str(instance["repo"]),
           "trial": int(trial), "mode": "real", "backend": "bare",
           "model": str(model_id or model), "strategy": "bare",
           "verdict": None, "worker_pass": False, "infra": False,
           "usage": {"source": UNMEASURED, "reason": "run did not reach a metered reply"},
           "patch_file": None, "patch_bytes": 0, "error": None}
    if arm:
        rec["arm"] = arm
    started = time.monotonic()
    wall_start = int(time.time())
    try:
        root = prepare_repo(instance, repos_dir=repos_dir, workdir=workdir, trial=trial)
        url = chat_completions_url(base_url or gateway_url())
        if not url:
            raise BenchError("bare arm needs the gateway URL: set GW_URL (or --base-url)")
        # Same per-run wall clock as the AgentKit arm, so the two stay compute matched.
        cap = int(arm_token_budget) if arm_token_budget else None
        wait = max(1.0, min(float(timeout), float(budget_minutes) * 60))
        reply = bare_completion(bare_prompt(instance), url=url,
                                key=gateway_key or os.environ.get("GW_KEY", ""),
                                model=(model_id or model), timeout=wait,
                                temperature=temperature,
                                max_tokens=cap)
        # A gateway reply without usage is metered from the ledger by window + model, the same
        # fallback the AgentKit arm uses: one attribution rule for both arms.
        rec["usage"] = reconcile_usage(
            reply["usage"], gateway_db=gateway_db, models=[model_id or model],
            start_epoch=wall_start, end_epoch=int(time.time()))
        rec["rounds"] = 1
        rec["seconds"] = round(time.monotonic() - started, 2)
        diff = extract_diff(reply["content"])
        if not diff:
            rec["error"] = "model answer contained no unified diff"
            rec["status"] = "no_patch"
        else:
            rec["status"] = "done"
        # Written in exactly the format the agentkit arm writes: patches/<instance>-t<trial>.patch
        patch_dir = Path(workdir) / "patches"
        patch_dir.mkdir(parents=True, exist_ok=True)
        p = patch_dir / f"{re_slug(str(instance['instance_id']))}-t{trial}.patch"
        p.write_text(diff, encoding="utf-8")
        rec["patch_file"] = str(p)
        rec["patch_bytes"] = len(diff.encode("utf-8"))
        rec["patch_source"] = "model_answer"  # nothing was applied to the checkout
        rec["answer_bytes"] = len(str(reply["content"]).encode("utf-8"))
        return rec
    except InfraError as e:
        rec["error"] = str(e)[:500]
        rec["infra"] = True
        rec["infra_kind"] = "repo_cache"
        return rec
    except urllib.error.HTTPError as e:
        rec["error"] = f"gateway HTTP {e.code}: {str(e.reason)[:200]}"
        rec["infra"] = True
        rec["infra_kind"] = "gateway"
        return rec
    except urllib.error.URLError as e:
        rec["error"] = f"gateway unreachable: {e.reason}"[:500]
        rec["infra"] = True
        rec["infra_kind"] = "gateway"
        return rec
    except TimeoutError as e:
        rec["error"] = f"timeout: {e}"[:500]
        rec["infra"] = True
        rec["infra_kind"] = "timeout"
        return rec
    except Exception as e:
        why = str(e) or e.__class__.__name__
        rec["error"] = why[:500]
        rec["infra"] = _is_infra(why)
        if rec["infra"]:
            rec["infra_kind"] = "gateway"
        return rec


def resolve_arm(value, *, token_budget=None, arm_config: str = "", arm_preset: str = "") -> dict:
    """Split ``--arm`` into the run strategy and the (optional) compute-matched arm label.

    ``--arm`` now names both things, because they are almost always the same thing:

    * ``--arm`` absent or ``agentkit`` -> the existing AgentKit arm, unchanged **and unlabelled**
      unless a token budget / arm config is also given.
    * ``--arm bare`` -> the bare-model control, unlabelled.
    * ``--arm <label>`` (any other name, e.g. ``baseline``, ``noprose``) -> the AgentKit arm
      tagged as that benchmark arm, exactly as before.
    * ``--arm bare --arm-token-budget N`` -> bare strategy *and* an arm labelled ``bare``, which
      is what ``compare`` needs to line it up against another compute-matched arm.
    """
    name = str(value or "").strip()
    strategy = name if name in ARM_STRATEGIES else DEFAULT_STRATEGY
    labelled = (token_budget is not None or bool((arm_config or "").strip())
                or bool((arm_preset or "").strip()))
    label = name if (name and (name not in ARM_STRATEGIES or labelled)) else ""
    return {"strategy": strategy, "label": label}


# ------------------------------------------------------------------ official evaluation


def parse_results(path) -> dict:
    """Read SWE-bench ``logs/evaluation/<run_id>/results.json`` into {instance_id: resolved}."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise BenchError(f"cannot read evaluation results {path}: {e}") from None
    out = {}
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        entries = list(data.values()) + [data]
    else:
        raise BenchError("evaluation results must be a JSON object or list")
    for item in entries:
        if not isinstance(item, dict):
            continue
        iid = item.get("instance_id")
        if isinstance(iid, str) and isinstance(item.get("resolved"), bool):
            out[iid] = item["resolved"]
            continue
        for key, value in item.items():
            if isinstance(value, dict) and isinstance(value.get("resolved"), bool):
                out[str(key)] = value["resolved"]
    return out


def docker_available(timeout: float = 30) -> tuple:
    """(ok, why). The official evaluator needs a working Docker daemon."""
    exe = shutil.which("docker")
    if not exe:
        return False, "docker CLI not found"
    try:
        r = subprocess.run([exe, "info", "--format", "{{.ServerVersion}}"], capture_output=True,
                           text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"docker info failed: {e}"[:300]
    if r.returncode:
        return False, f"docker daemon unavailable: {(r.stderr or r.stdout)[-200:].strip()}"
    return True, ""


def apply_evaluation(records: list, trial: int, ev: dict) -> None:
    """Annotate one trial's records with the official evaluator's verdicts, and only those."""
    resolved = ev.get("resolved") or {} if ev.get("ok") else {}
    for rec in records:
        if rec.get("trial") != trial or rec.get("pair_excluded"):
            continue
        if rec.get("instance") in resolved:
            rec["resolved"] = bool(resolved[rec["instance"]])
            rec["resolved_by"] = RESOLVED_BY
        else:
            rec.pop("resolved", None)
            rec.pop("resolved_by", None)
            rec["resolution"] = UNMEASURED


# ``make_test_spec`` (swebench/harness/test_spec.py) reads the two test-name fields with
# ``json.loads(instance["PASS_TO_PASS"])``: a HuggingFace row (the fields are JSON strings) is fine,
# a local JSON/JSONL file that the loader already decoded to a list raises
# ``TypeError: the JSON object must be str, bytes or bytearray, not list`` from inside
# make_test_spec. That traceback hit the bare arm the first time it produced non-empty patches
# (the AgentKit arm was emptied by the patch bug, so it had nothing to evaluate). Handing the
# evaluator a locally normalised copy fixes it without asking anyone to re-export the dataset.
EVAL_SPEC_FIELDS = ("PASS_TO_PASS", "FAIL_TO_PASS")


def evaluator_dataset(dataset: str, eval_dir: Path) -> tuple:
    """``(dataset argument, split)`` for the evaluator, normalised when it points at a file.

    A HuggingFace id is passed through untouched. A local file is rewritten once, with both
    test-name fields back in the JSON-string form the harness's ``make_test_spec`` expects and a
    ``split`` column added, into ``<eval_dir>/dataset-normalized.json``.
    """
    raw = str(dataset or "").strip()
    if not raw:
        raise BenchError("--dataset is empty; use a HuggingFace id such as " + DATASET)
    p = Path(raw)
    if not p.is_file():
        if raw.endswith((".json", ".jsonl")) or "/" in raw and raw.startswith("."):
            raise BenchError(f"--dataset points at a missing file: {p}")
        return raw, "test"
    rows = load_instances(p)
    normalised = []
    for row in rows:
        row = dict(row)
        for field in EVAL_SPEC_FIELDS:
            value = row.get(field)
            if isinstance(value, (list, dict)):
                row[field] = json.dumps(value)
            elif value is None:
                row[field] = "[]"
        row.setdefault("split", "test")
        if not row.get("image"):
            iid=str(row.get("instance_id","")).replace("__","_1776_")
            row["image"]=f"swebench/sweb.eval.x86_64.{iid}:latest"
        normalised.append(row)
    eval_dir.mkdir(parents=True, exist_ok=True)
    out = eval_dir / "dataset-normalized.json"
    out.write_text(json.dumps(normalised, ensure_ascii=False), encoding="utf-8")
    return str(out), "test"


def evaluator_hint(output: str) -> str:
    """A plain-language cause for the two evaluator failures this harness has actually caused."""
    text = str(output or "")
    lowered = text.lower()
    if "make_test_spec" in lowered and "json object must be str" in lowered:
        return ("the evaluator's make_test_spec got a decoded PASS_TO_PASS/FAIL_TO_PASS list; "
                "run with --dataset <hf-id> or a dataset file the harness can normalise")
    if "make_test_spec" in lowered:
        return ("make_test_spec rejected the dataset row: the instance must carry repo, "
                "base_commit, version, environment_setup_commit and the test-name fields")
    return ""


def evaluate_trial(predictions_path: Path, *, run_id: str, eval_dir: Path, dataset: str,
                   max_workers: int, cache_level: str, timeout: float) -> dict:
    """Run the official SWE-bench evaluator. Requires the MIT-licensed swebench CLI + Docker."""
    eval_dir.mkdir(parents=True, exist_ok=True)
    dataset_arg, split = evaluator_dataset(dataset, eval_dir)
    executable = shutil.which("swebench")
    if executable:
        cmd = [executable, "eval", dataset_arg, "-p", str(predictions_path),
               "--run-id", run_id, "-j", str(max_workers), "--split", split]
    else:
        # The legacy module form still exists in SWE-bench and uses underscores.
        cmd = [PY, "-m", "swebench.harness.run_evaluation", "--dataset_name", dataset_arg,
               "--predictions_path", str(predictions_path), "--run_id", run_id,
               "--max_workers", str(max_workers), "--split", split]
        if cache_level:
            cmd += ["--cache_level", cache_level]
    try:
        r = subprocess.run(cmd, cwd=str(eval_dir), capture_output=True, text=True,
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e)[:500], "run_id": run_id}
    result_path = eval_dir / "logs" / "evaluation" / run_id / "results.json"
    if r.returncode or not result_path.exists():
        out = (r.stdout[-300:] + "\n" + r.stderr[-300:]).strip()
        hint = evaluator_hint(r.stdout + "\n" + r.stderr)
        return {"ok": False, "error": out, "run_id": run_id, "results_path": str(result_path),
                **({"hint": hint} if hint else {})}
    try:
        resolved = parse_results(result_path)
    except BenchError as e:
        return {"ok": False, "error": str(e), "run_id": run_id}
    return {"ok": True, "run_id": run_id, "results_path": str(result_path), "resolved": resolved}


# ------------------------------------------------------------------ arms (compute matched)


def arm_block(name: str, *, token_budget: Optional[int], minutes: float, timeout: float,
              arm_config: str = "") -> dict:
    """The arm declaration a report carries. Every arm of one comparison must declare the same
    compute; the oracle is always the official evaluator, never the AgentKit acceptance gate."""
    import re as _re
    if not _re.match(ARM_RE, name or ""):
        raise BenchError(f"--arm must match {ARM_RE}, got {name!r}")
    if not token_budget or token_budget <= 0:
        raise BenchError("--arm needs --arm-token-budget N > 0: arms are compared at equal compute")
    if minutes <= 0:
        raise BenchError("--arm needs --budget-minutes > 0: arms are compared at equal compute")
    return {"name": name,
            "compute": {"token_budget_per_run": int(token_budget),
                        "minutes_per_run": float(minutes), "timeout_s": float(timeout)},
            "oracle": RESOLVED_BY,
            "config_sha256": _sha256_bytes((arm_config or "").strip().encode("utf-8"))}


# Upgrade queue item 6c: arm presets. "no-prose" strips the prose-only pack zones (free-text
# docs / decisions / procedures) to zero budget. Code, must items (kept whole at any budget),
# memory, resume state and tools are untouched, so the arm isolates the value of prose context.
ARM_PRESETS = {
    "no-prose": "[pack]\ndocs_tokens = 0\ndecisions_tokens = 0\nprocedures_tokens = 0",
}
BLIND_KEY_SCHEMA = "arm-blind-key/v1"


def preset_config(preset: str, arm_config: str = "") -> str:
    """The arm's TOML: a named preset or the free --arm-config text, never both (two [pack]
    tables would not merge)."""
    if not preset:
        return arm_config
    if preset not in ARM_PRESETS:
        raise BenchError(f"--arm-preset must be one of {sorted(ARM_PRESETS)}, got {preset!r}")
    if (arm_config or "").strip():
        raise BenchError("--arm-preset and --arm-config are exclusive")
    return ARM_PRESETS[preset]


def blind_id(name: str, salt: str) -> str:
    return "b" + hashlib.sha256(f"{salt}:{name}".encode("utf-8")).hexdigest()[:12]


def blind_arm(arm: dict, *, preset: str = "", salt: Optional[str] = None) -> tuple:
    """(blinded arm block, key). Per-run records only ever see the blinded id; the key (name,
    salt, config hash, preset) is written to a separate file and only compare reveals it."""
    salt = salt or os.urandom(16).hex()
    bid = blind_id(arm["name"], salt)
    blinded = {"name": bid, "compute": dict(arm["compute"]), "oracle": arm["oracle"], "blinded": True}
    key = {"schema": BLIND_KEY_SCHEMA, "blind_id": bid, "name": arm["name"], "salt": salt,
           "config_sha256": arm.get("config_sha256"), "preset": preset or None}
    return blinded, key


def _reveal_map(keys: list) -> dict:
    out = {}
    for k in keys or []:
        if not isinstance(k, dict) or k.get("schema") != BLIND_KEY_SCHEMA:
            raise BenchError("not an arm blind key file")
        if blind_id(str(k.get("name")), str(k.get("salt"))) != k.get("blind_id"):
            raise BenchError(f"blind key for {k.get('blind_id')!r} does not hash to its id")
        out[k["blind_id"]] = k
    return out


def compare_arms(reports: list, keys: Optional[list] = None) -> dict:
    """Compare arm reports. Refuses (BenchError) anything that is not a like-for-like run:
    different selection, trials or compute. Resolution is read only through official_resolved,
    so a worker verdict or a self-acceptance pass can never count for an arm. Blinded arms stay
    blinded unless their key files are given; the reveal happens after the rows are computed."""
    if len(reports) < 2:
        raise BenchError("compare needs at least two arm reports")
    arms = []
    for i, rep in enumerate(reports):
        arm = rep.get("arm") if isinstance(rep, dict) else None
        if not isinstance(arm, dict) or not arm.get("name"):
            raise BenchError(f"report[{i}] has no arm block; run it with --arm")
        if arm.get("oracle") != RESOLVED_BY:
            raise BenchError(f"arm {arm.get('name')!r} oracle is {arm.get('oracle')!r}; "
                             f"only {RESOLVED_BY!r} may resolve a run")
        arms.append(arm)
    names = [a["name"] for a in arms]
    if len(set(names)) != len(names):
        raise BenchError(f"duplicate arm names: {names}")
    first = reports[0]
    key = lambda r: (r.get("instances_sha256"), r.get("selection_seed"), r.get("trials"),
                     [x.get("instance_id") for x in r.get("selected") or []])
    for rep, arm in zip(reports[1:], arms[1:]):
        if key(rep) != key(first):
            raise BenchError(f"arm {arm['name']!r} ran a different selection/trials than {names[0]!r}")
        if arm.get("compute") != arms[0].get("compute"):
            raise BenchError(f"arm {arm['name']!r} compute {arm.get('compute')} != "
                             f"{names[0]!r} compute {arms[0].get('compute')}; not compute matched")
    rows, reasons = {}, []
    for rep, arm in zip(reports, arms):
        records = rep.get("records") or []
        summary = summarize(records, expected_instances=len(rep.get("selected") or []),
                            expected_trials=int(rep.get("trials") or TRIALS),
                            pilot=bool(rep.get("pilot")),
                            arm_token_budget=arm["compute"]["token_budget_per_run"])
        rows[arm["name"]] = {k: summary[k] for k in ("runs", "evaluated", "resolved", "resolve_rate",
                                                     "tokens", "compute", "status",
                                                     "infra_excluded_runs")}
        if summary["status"] != "complete":
            reasons.append(f"{arm['name']}: status {summary['status']}")
        if not summary["compute"]["matched"]:
            reasons.append(f"{arm['name']}: compute not verified within the shared budget")
    out = {"arms": rows, "compute": arms[0]["compute"], "oracle": RESOLVED_BY,
           "status": "comparable" if not reasons else "incomplete", "reasons": reasons}
    blinded = [a["name"] for a in arms if a.get("blinded")]
    if blinded:
        reveal = _reveal_map(keys)
        unknown = sorted(set(reveal) - set(blinded))
        if unknown:
            raise BenchError(f"blind keys match no arm in these reports: {unknown}")
        out["arms"] = {(reveal[n]["name"] if n in reveal else n): ({**r, "blind_id": n} if n in reveal else r)
                       for n, r in rows.items()}
        if len(out["arms"]) != len(rows):
            raise BenchError("revealed arm names collide")
        out["revealed"] = {n: {"name": reveal[n]["name"], "preset": reveal[n].get("preset"),
                               "config_sha256": reveal[n].get("config_sha256")} for n in blinded if n in reveal}
        out["still_blinded"] = [n for n in blinded if n not in reveal]
    return out


def compare_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="swebench_lite_bench compare",
                                 description="compare compute-matched arm reports")
    ap.add_argument("reports", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--keys", nargs="*", default=[], help="blind key files to reveal arm names")
    a = ap.parse_args(argv)
    reports = []
    for path in a.reports:
        try:
            reports.append(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, ValueError) as e:
            raise BenchError(f"cannot read arm report {path}: {e}") from None
    keys = []
    for path in a.keys:
        try:
            keys.append(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, ValueError) as e:
            raise BenchError(f"cannot read blind key {path}: {e}") from None
    out = compare_arms(reports, keys)
    write_json(a.out, out)
    print(f"arms {', '.join(out['arms'])}: status={out['status']}; report {a.out}")
    return 0


# ------------------------------------------------------------------ report / CLI


def iter_blocks(items: list, size) -> list:
    """Split the selection into processing blocks. No (or zero) size means one block."""
    rows = list(items)
    n = int(size or 0)
    if n <= 0 or not rows:
        return [rows]
    return [rows[i:i + n] for i in range(0, len(rows), n)]


def write_checkpoint(path, report: dict, *, records: list, trial: int, block: int,
                     blocks_total: int, complete: bool = False):
    """Rewrite the report after a finished block, so a killed run loses at most one block."""
    if not path:
        return None
    snapshot = {k: v for k, v in report.items() if k not in ("records", "summary")}
    snapshot["records"] = list(records)
    snapshot["checkpoint"] = {"trial": int(trial), "block": int(block),
                              "blocks_total": int(blocks_total),
                              "records": len(records), "complete": bool(complete)}
    write_json(path, snapshot)
    return Path(path)


def read_checkpoint(path) -> dict:
    """Read a checkpoint back into ``{"report": {...}, "records": [...], "next": {...}}``.

    A checkpoint is written after every finished block so a killed run loses at most one block;
    this is the read side, and it is deliberately strict: a snapshot whose record count disagrees
    with its own ``checkpoint.records`` (a torn write) is refused rather than resumed from
    half-written state. ``next`` is what a resume has to start from: the trial and block after the
    last finished one. Returns ``{"report": {}, "records": [], "next": None}`` when there is no
    checkpoint yet, so a fresh run and a resumed run take the same code path.
    """
    if not path:
        return {"report": {}, "records": [], "next": None, "exists": False}
    p = Path(path)
    if not p.is_file():
        return {"report": {}, "records": [], "next": None, "exists": False}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise BenchError(f"checkpoint {p} is unreadable: {e}") from None
    if not isinstance(data, dict):
        raise BenchError(f"checkpoint {p} is not a JSON object")
    point = data.get("checkpoint")
    records = data.get("records")
    if not isinstance(point, dict) or not isinstance(records, list):
        raise BenchError(f"checkpoint {p} has no checkpoint/records block")
    try:
        counted = int(point.get("records"))
        trial = int(point.get("trial"))
        block = int(point.get("block"))
        blocks_total = int(point.get("blocks_total"))
    except (TypeError, ValueError):
        raise BenchError(f"checkpoint {p} has a malformed checkpoint block") from None
    if counted != len(records):
        raise BenchError(f"checkpoint {p} is torn: {len(records)} records but the header says {counted}")
    report = {k: v for k, v in data.items() if k not in ("records", "checkpoint")}
    nxt = None if point.get("complete") else {"trial": trial, "block": block + 1,
                                                "blocks_total": blocks_total}
    return {"report": report, "records": records, "next": nxt, "exists": True,
            "complete": bool(point.get("complete"))}


def write_json(path, data: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                 encoding="utf-8")


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["compare"]:
        return compare_main(args[1:])
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--instances", required=True, help="SWE-bench Lite JSON/JSONL (test split)")
    ap.add_argument("--out", required=True, help="report JSON path")
    ap.add_argument("--count", type=int, default=INSTANCE_COUNT,
                    help=f"instances, {MIN_INSTANCES}-{MAX_INSTANCES} (default {INSTANCE_COUNT})")
    ap.add_argument("--seed", type=int, default=SELECTION_SEED)
    ap.add_argument("--pilot", action="store_true",
                    help="pipeline validation only: allow count 1-50 and trials 1-3; "
                         "never reported as the real benchmark")
    ap.add_argument("--trials", type=int, default=TRIALS,
                    help=f"trials per instance (default {TRIALS}; with --pilot 1-{PILOT_MAX_TRIALS})")
    ap.add_argument("--real", action="store_true", help="spend quota: run real AgentKit workers")
    ap.add_argument("--work-dir", default=str(Path(tempfile.gettempdir()) / "ak-swelite"))
    ap.add_argument("--repos-dir", help="cache of cloned SWE-bench repos (default WORKDIR/repos)")
    ap.add_argument("--home", help="manager AGENTKIT_HOME (default WORKDIR/home)")
    ap.add_argument("--backend", default="builtin")
    ap.add_argument("--model", default="swelite")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--model-id", default="")
    ap.add_argument("--key-env", default="")
    ap.add_argument("--worker-config", default="", help="extra TOML for external backends")
    ap.add_argument("--gateway-db", default="", help="WP0 gateway SQLite, opened read-only by AgentKit")
    ap.add_argument("--usage-prefix", default="swelite")
    ap.add_argument("--budget-minutes", type=float, default=30)
    ap.add_argument("--timeout", type=float, default=1800)
    ap.add_argument("--sandbox-mode", default="policy")
    ap.add_argument("--context", type=int)
    ap.add_argument("--price-in", type=float, default=0.0)
    ap.add_argument("--price-out", type=float, default=0.0)
    ap.add_argument("--evaluate", action="store_true", help="run official SWE-bench evaluator")
    ap.add_argument("--dataset", default=DATASET)
    ap.add_argument("--run-id", default="ak-swelite")
    ap.add_argument("--max-workers", type=int, default=4)
    ap.add_argument("--cache-level", default="")
    ap.add_argument("--block-size", type=int, default=0, metavar="N",
                    help="process instances in blocks of N and write a checkpoint after each "
                         "block (default 0: one block, no checkpoint)")
    ap.add_argument("--checkpoint", default="",
                    help="checkpoint JSON rewritten after every block "
                         "(default OUT.checkpoint.json when --block-size is set)")
    ap.add_argument("--eval-timeout", type=float, default=7200)
    ap.add_argument("--model-label", default="agentkit")
    ap.add_argument("--prefetch", action="store_true",
                    help="pre-clone repo mirrors and verify base commits, then stop (no model, no quota)")
    ap.add_argument("--arm", default=None, metavar="{agentkit,bare}",
                    help="run strategy: 'agentkit' (default, a real AgentKit task) or 'bare' "
                         "(same instance/budget, one gateway chat completion). Any other value "
                         "tags this run as one benchmark arm and requires --arm-token-budget")
    ap.add_argument("--arm-token-budget", type=int, default=None,
                    help="per-run token cap shared by every arm (compute matching)")
    ap.add_argument("--arm-config", default="", help="extra TOML that defines this arm")
    ap.add_argument("--arm-preset", default="", help=f"named arm config: {', '.join(sorted(ARM_PRESETS))}")
    ap.add_argument("--blind", action="store_true",
                    help="records carry a hashed arm id; the name goes only to --blind-key")
    ap.add_argument("--blind-key", default="", help="where --blind writes the arm's reveal key")
    a = ap.parse_args(args)
    if a.block_size < 0:
        raise BenchError(f"--block-size must be >= 0, got {a.block_size}")
    if a.block_size and not a.checkpoint:
        a.checkpoint = str(Path(a.out).with_suffix(".checkpoint.json"))

    strategy = DEFAULT_STRATEGY
    if a.arm is None:
        # --arm absent: the untouched AgentKit path. Arm-only options still need --arm.
        if a.arm_token_budget is not None or a.arm_config or a.arm_preset or a.blind or a.blind_key:
            raise BenchError("--arm-token-budget/--arm-config/--arm-preset/--blind need --arm")
        a.arm = ""
    else:
        chosen = resolve_arm(a.arm, token_budget=a.arm_token_budget,
                             arm_config=a.arm_config, arm_preset=a.arm_preset)
        strategy, a.arm = chosen["strategy"], chosen["label"]
    arm = None
    if a.arm:
        a.arm_config = preset_config(a.arm_preset, a.arm_config)
        arm = arm_block(a.arm, token_budget=a.arm_token_budget, minutes=a.budget_minutes,
                        timeout=a.timeout, arm_config=a.arm_config)
        if a.blind:
            if not a.blind_key or Path(a.blind_key).resolve() == Path(a.out).resolve():
                raise BenchError("--blind needs --blind-key PATH, separate from --out")
            arm, key = blind_arm(arm, preset=a.arm_preset)
            write_json(a.blind_key, key)
        elif a.blind_key:
            raise BenchError("--blind-key needs --blind")
    instances = load_instances(a.instances)
    if a.pilot:
        if not PILOT_MIN_INSTANCES <= a.count <= MAX_INSTANCES:
            raise BenchError(f"pilot count must be {PILOT_MIN_INSTANCES}-{MAX_INSTANCES}, got {a.count}")
        if not 1 <= a.trials <= PILOT_MAX_TRIALS:
            raise BenchError(f"pilot trials must be 1-{PILOT_MAX_TRIALS}, got {a.trials}")
    else:
        if a.trials != TRIALS:
            raise BenchError(f"trials are fixed at {TRIALS} without --pilot, got {a.trials}")
    trials = a.trials
    selected = select_instances(instances, count=a.count, seed=a.seed, pilot=a.pilot)
    work = Path(a.work_dir)
    if arm:
        # One arm's checkouts, patches and predictions never overwrite another arm's.
        work = work / f"arm-{arm['name']}"
    work.mkdir(parents=True, exist_ok=True)
    mode = ("pilot-" if a.pilot else "") + ("real" if a.real else "dry-run")
    report = {
        "dataset": a.dataset, "instances_file": str(Path(a.instances).resolve()),
        "instances_sha256": instances_sha256(a.instances), "selection_seed": a.seed,
        "count": len(selected), "trials": trials, "mode": mode, "strategy": strategy,
        "selected": [{"instance_id": r["instance_id"], "repo": r["repo"],
                      "base_commit": r["base_commit"]} for r in selected],
        "records": [], "evaluations": [], "summary": None,
    }
    if a.pilot:
        report["pilot"] = True
    if arm:
        report["arm"] = arm
    arm_budget = arm["compute"]["token_budget_per_run"] if arm else None
    if a.prefetch:
        pre = prefetch_repos(selected, Path(a.repos_dir or (Path(a.work_dir) / "repos")))
        report["prefetch"] = pre
        report["summary"] = summarize([], expected_instances=len(selected),
                                      expected_trials=trials, pilot=a.pilot)
        write_json(a.out, report)
        bad = [k for k, v in pre["instances"].items() if not v["ok"]]
        print(f"prefetch: {len(pre['repos'])} repos, {len(selected) - len(bad)}/{len(selected)} "
              f"instances ready; report {a.out}")
        return 0 if not bad else 3
    if not a.real:
        report["summary"] = summarize([], expected_instances=len(selected),
                                      expected_trials=trials, pilot=a.pilot,
                                      arm_token_budget=arm_budget)
        write_json(a.out, report)
        print(f"dry-run: selected {len(selected)} instances x {trials} trials; "
              f"no model, no quota; report {a.out}")
        return 0

    if not a.gateway_db:
        raise BenchError("real runs require --gateway-db; token measurement is mandatory")
    if strategy == "bare" and not chat_completions_url(gateway_url()):
        raise BenchError("--arm bare needs the gateway URL in GW_URL (the key goes in GW_KEY); "
                         "without it the arm cannot be metered or compared")
    repos_dir = Path(a.repos_dir or (Path(a.work_dir) / "repos"))
    home = Path(a.home or (work / "home"))
    repos_dir.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    pre = prefetch_repos(selected, repos_dir)
    report["prefetch"] = pre
    docker_ok, docker_why = (docker_available() if a.evaluate else (False, "--evaluate not set"))
    report["evaluator_host"] = {"docker": docker_ok, "why": docker_why}
    records = []
    blocks = iter_blocks(selected, a.block_size)
    for trial in range(1, trials + 1):
        preds = []
        for bi, block in enumerate(blocks, start=1):
            for instance in block:
                ready = pre["instances"].get(str(instance["instance_id"])) or {}
                if not ready.get("ok"):
                    # Never start a worker (or spend quota) on a checkout we already know is bad.
                    rec = {"instance": str(instance["instance_id"]), "repo": str(instance["repo"]),
                           "trial": int(trial), "mode": "real", "backend": a.backend, "model": a.model,
                           "verdict": None, "worker_pass": False, "infra": True,
                           "infra_kind": "repo_cache",
                           "usage": {"source": UNMEASURED, "reason": "infra: repo cache not ready"},
                           "patch_file": None, "patch_bytes": 0,
                           "error": str(ready.get("error") or "prefetch did not cover this instance")}
                    if arm:
                        rec["arm"] = arm["name"]
                    records.append(mark_pair_excluded(rec))
                    preds.append(predictions(instance, trial, "", a.model_label))
                    continue
                def _attempt():
                    if strategy == "bare":
                        # Bare control arm: same checkout, same per-run budget, no AgentKit loop.
                        return run_bare_one(
                            instance, trial, workdir=work, repos_dir=repos_dir,
                            model=a.model, model_id=a.model_id, base_url=a.base_url,
                            gateway_key=os.environ.get("GW_KEY", ""),
                            budget_minutes=a.budget_minutes, timeout=a.timeout,
                            sandbox_mode=a.sandbox_mode, gateway_db=a.gateway_db,
                            **({"arm": arm["name"], "arm_token_budget": arm_budget} if arm else {}))
                    else:
                        return run_real_one(
                            instance, trial, workdir=work, repos_dir=repos_dir, home=home,
                            backend=a.backend, model=a.model, base_url=a.base_url, model_id=a.model_id,
                            key_env=a.key_env, worker_config=a.worker_config, gateway_db=a.gateway_db,
                            usage_prefix=(f"{a.usage_prefix}-{arm['name']}" if arm and a.usage_prefix
                                          else a.usage_prefix),
                            budget_minutes=a.budget_minutes,
                            timeout=a.timeout, sandbox_mode=a.sandbox_mode, context=a.context,
                            price_in=a.price_in, price_out=a.price_out,
                            **({"arm": arm["name"], "arm_token_budget": arm_budget,
                                "arm_config": a.arm_config} if arm else {}))
                rec = run_with_retry(_attempt)
                records.append(rec)
                patch = Path(rec["patch_file"]).read_text(encoding="utf-8") if rec.get("patch_file") else ""
                preds.append(predictions(instance, trial, patch, a.model_label))
            pred_path = work / f"predictions-t{trial}.jsonl"
            pred_path.write_text("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in preds),
                                 encoding="utf-8")
            report[f"predictions_t{trial}"] = str(pred_path)
            if a.evaluate and docker_ok:
                ev = evaluate_trial(pred_path, run_id=(f"{a.run_id}-{arm['name']}-t{trial}" if arm
                                                       else f"{a.run_id}-t{trial}"), eval_dir=work,
                                    dataset=a.dataset, max_workers=a.max_workers,
                                    cache_level=a.cache_level, timeout=a.eval_timeout)
            else:
                ev = {"ok": False, "run_id": f"{a.run_id}-t{trial}", "skipped": docker_why}
            report["evaluations"].append(ev)
            apply_evaluation(records, trial, ev)
            if a.checkpoint:
                # A killed run loses at most one block: the finished ones are already saved.
                write_checkpoint(a.checkpoint, report, records=records, trial=trial,
                                 block=bi, blocks_total=len(blocks))
    report["records"] = records
    try:
        report["summary"] = summarize(records, expected_instances=len(selected),
                                      expected_trials=trials, pilot=a.pilot,
                                      arm_token_budget=arm_budget)
    except TokenReconciliationError as e:
        report["summary"] = {"status": "invalid", "error": str(e)}
        write_json(a.out, report)
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    write_json(a.out, report)
    print(f"real run: {len(records)} trials recorded; "
          f"tokens={report['summary']['tokens']['total']} "
          f"(measured_runs={report['summary']['tokens']['measured_runs']}); "
          f"status={report['summary']['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
