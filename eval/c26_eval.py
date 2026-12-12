# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-26 WP5: the tools-zone eval gate (A/B/C arms, pre-registered non-inferiority).

The question this module answers: may the tools zone (``--mcp-auto``, C-26 WP1) become the
default? It does not answer it with an opinion. It runs the same frozen corpus of ten landed
slices under three arms and applies a pre-registered rule:

  A  native tools only, no MCP grants (the floor).
  B  native + every registered MCP server, whole-server grants (today's baseline).
  C  native + the tools zone auto-selecting tools (``--mcp-auto``).

Gate (fixed before any run, ``EPSILON`` below, never a CLI/env option):
  * paired bootstrap over HELDOUT entries only (tuning entries are reported, never gated):
    resample entries with replacement, compute pass-rate(C) - pass-rate(B) per resample,
    take the 95% lower bound. It must be >= -EPSILON.
  * total tokens C must be < B. Tokens are WP0 gateway numbers only; a run whose usage is
    ``unmeasured`` makes the token verdict ``unknown`` and the gate cannot pass on tokens.
    Cache reads are reported but not part of the "total" (the gateway's prompt count already
    includes them).

Usage::

  python -m eval.c26_eval --offline --entries c26-wp4,c26-wp0   # fake model, no quota
  python -m eval.c26_eval --offline --out /tmp/c26.json          # all 10 x 3, deterministic
  python -m eval.c26_eval --repo /path/to/agentkit --backend builtin --model NAME \
      --base-url URL --model-id ID --key-env VAR --gateway-db /path/gw.db \
      --briefs-dir /path/to/briefs --out /tmp/real.json

Offline, every corpus entry runs against a small synthetic stand-in project (a scripted fix
for the fake model). That proves the matrix plumbing, the record shape and the gate math; it
does NOT re-implement a slice and its pass/fail is not evidence about the tools zone. Real
runs use ``--repo``: for each entry the harness builds a checkout at the entry's ``base_ref``,
overlays the slice's acceptance test files from ``landed_ref`` (or HEAD), and dispatches a
real task against that repo. A local preflight proves the prepared copy fails its checks
before any quota is spent; entries without a usable ref (or whose base already passes) are
recorded as ``skipped``, never invented.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

# ------------------------------------------------------------------ pre-registered constants

#: Pre-registered non-inferiority margin. Fixed before the gate was written; not a flag.
EPSILON = 0.05
BOOTSTRAP_SEED = 20261210
BOOTSTRAP_RESAMPLES = 4000
LOWER_Q = 0.025
UPPER_Q = 0.975

CORPUS = Path(__file__).with_name("corpus_c26.json")
SPLITS = ("tuning", "heldout")
ARMS = ("A", "B", "C")
ARM_MCP = {"A": "none", "B": "whole-registry", "C": "auto"}

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FAKE_MCP = ROOT / "tests" / "fake_mcp_server.py"
PY = sys.executable
CHECK = "{py} -m pytest -q -p no:cacheprovider tests"
HDR = "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
UNMEASURED = "unmeasured"


class CorpusError(ValueError):
    """The frozen corpus is malformed (unknown split, duplicate id, missing checks...)."""


class Unavailable(RuntimeError):
    """A real run cannot be prepared for this entry (no base ref, ref missing in the repo...)."""


# ------------------------------------------------------------------ corpus


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def corpus_sha256(path=None) -> str:
    return _sha256_bytes(Path(path or CORPUS).read_bytes())


def _corpus_hash(corpus: dict, path=None) -> str:
    """The file's bytes when read from the frozen file, else a canonical hash of the dict."""
    if path is not None:
        return corpus_sha256(path)
    return _sha256_bytes(json.dumps(corpus, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def validate_corpus(data: dict) -> dict:
    """Reject a corpus that could silently change the question. Returns ``data``."""
    if not isinstance(data, dict):
        raise CorpusError("corpus must be a JSON object")
    if data.get("epsilon") is not None and data["epsilon"] != EPSILON:
        raise CorpusError(f"corpus pre-registers epsilon={data['epsilon']!r}, module has {EPSILON}")
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        raise CorpusError("corpus.entries must be a non-empty list")
    seen = set()
    for i, entry in enumerate(entries):
        where = f"entries[{i}]"
        if not isinstance(entry, dict):
            raise CorpusError(f"{where}: must be an object")
        eid = entry.get("id")
        if not isinstance(eid, str) or not eid.strip():
            raise CorpusError(f"{where}: missing id")
        if eid in seen:
            raise CorpusError(f"duplicate id {eid!r}")
        seen.add(eid)
        where = f"entry {eid!r}"
        if entry.get("split") not in SPLITS:
            raise CorpusError(f"{where}: unknown split {entry.get('split')!r} (want tuning|heldout)")
        brief = entry.get("brief_ref")
        if not isinstance(brief, str) or not brief.strip():
            raise CorpusError(f"{where}: missing brief_ref")
        goal = entry.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise CorpusError(f"{where}: missing goal")
        if "\n" in goal.strip():
            raise CorpusError(f"{where}: goal must be one line")
        checks = entry.get("checks")
        if not isinstance(checks, list) or not checks:
            raise CorpusError(f"{where}: checks must be a non-empty list")
        if any(not isinstance(c, str) or not c.strip() for c in checks):
            raise CorpusError(f"{where}: every item in checks must be a non-empty string")
        for key in ("base_ref", "landed_ref"):
            value = entry.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise CorpusError(f"{where}: {key} must be a non-empty string or null")
    return data


def load_corpus(path=None) -> dict:
    p = Path(path or CORPUS)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CorpusError(f"cannot read corpus {p}: {e}") from None
    return validate_corpus(data)


def entry_by_id(corpus: dict, eid: str) -> dict:
    for entry in corpus["entries"]:
        if entry["id"] == eid:
            return entry
    raise KeyError(eid)


# ------------------------------------------------------------------ arms (pure)


def arm_args(entry: dict, arm: str, registry=None, *, backend: str = "builtin",
             model: str = "fake") -> dict:
    """The task-create arguments for one (corpus entry, arm). Pure; runs nothing.

    The entry, backend and model are identical across arms; only the MCP fields change.
    ``registry`` is the set of registered MCP server names (needed by arm B and by nothing
    else; arm C's default scope is the whole registry at dispatch time).
    """
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r} (want A|B|C)")
    out = {"entry": entry["id"], "split": entry["split"], "arm": arm,
           "goal": entry["goal"], "checks": list(entry["checks"]),
           "backend": backend, "model": model,
           "mcp": [], "mcp_auto": False, "mcp_allow": [], "config": {},
           "allow_baseline_pass": False}
    if arm == "B":
        if registry is None:
            raise ValueError("arm B needs the MCP registry")
        out["mcp"] = sorted(str(x) for x in registry)
    elif arm == "C":
        out["mcp_auto"] = True
    return out


def create_command(args: dict, goal: str = "", checks=None, usage_token: str = "",
                   budget_minutes: float = 10) -> list:
    """Render arm task-create arguments as the CLI argument list (no side effects).

    A real run also passes ``--allow-baseline-pass``: at ``base_ref`` the slice's acceptance
    tests do not exist yet, so "baseline must fail" is meaningless there. The harness proves
    the baseline itself (``preflight_entry``): the prepared copy must fail its checks.
    """
    cmd = ["task", "create", goal or args["goal"]]
    for check in (checks if checks is not None else args["checks"]):
        cmd += ["--check", check]
    cmd += ["--backend", args["backend"], "--model", args["model"]]
    cmd += ["--budget-minutes", str(budget_minutes)]
    if args.get("allow_baseline_pass"):
        cmd += ["--allow-baseline-pass"]
    for name in args["mcp"]:
        cmd += ["--mcp", name]
    if args["mcp_auto"]:
        cmd += ["--mcp-auto"]
    for name in args["mcp_allow"]:
        cmd += ["--mcp-allow", name]
    if usage_token:
        cmd += ["--usage-token", usage_token]
    return cmd


# ------------------------------------------------------------------ gate math


def usage_tokens(usage) -> Optional[int]:
    """prompt+completion from a WP0 gateway dict; ``None`` unless it was measured."""
    if not isinstance(usage, dict) or usage.get("source") != "gateway":
        return None
    try:
        return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return None


def usage_cache(usage) -> Optional[int]:
    if not isinstance(usage, dict) or usage.get("source") != "gateway":
        return None
    try:
        return int(usage.get("cache_read_tokens") or 0)
    except (TypeError, ValueError):
        return None


def paired_bootstrap(c_pass: list, b_pass: list, *, seed: int = BOOTSTRAP_SEED,
                     resamples: int = BOOTSTRAP_RESAMPLES) -> dict:
    """Paired percentile bootstrap of pass-rate(C) - pass-rate(B) over entries.

    Entries are resampled with replacement (same indices for both arms), seeds are fixed and
    recorded. Returns the 95% lower/upper bounds and whether the lower bound clears -EPSILON.
    """
    if len(c_pass) != len(b_pass):
        raise ValueError("paired bootstrap needs one C and one B outcome per entry")
    n = len(c_pass)
    if n == 0:
        raise ValueError("paired bootstrap needs at least one entry")
    rnd = random.Random(seed)
    diffs = []
    for _ in range(resamples):
        idx = [rnd.randrange(n) for _ in range(n)]
        diffs.append(sum(c_pass[i] for i in idx) / n - sum(b_pass[i] for i in idx) / n)
    diffs.sort()
    lower = diffs[min(resamples - 1, int(LOWER_Q * resamples))]
    upper = diffs[min(resamples - 1, int(UPPER_Q * resamples))]
    point = statistics.mean(c_pass) - statistics.mean(b_pass)
    return {"n": n, "seed": seed, "resamples": resamples,
            "point": round(point, 6), "lower": round(lower, 6), "upper": round(upper, 6),
            "epsilon": EPSILON, "pass_rate_ok": lower >= -EPSILON, "degenerate": n < 2}


# ------------------------------------------------------------------ report + gate


def _arm_split(records: list, arm: str, split: str) -> dict:
    all_rows = [r for r in records if r["arm"] == arm and r["split"] == split]
    rows = [r for r in all_rows if not r.get("skipped")]   # a skipped run is not a result
    passed = sum(1 for r in rows if r["pass"])
    measured = [r for r in rows if usage_tokens(r.get("usage")) is not None]
    prompt = sum(int(r["usage"].get("prompt_tokens") or 0) for r in measured)
    completion = sum(int(r["usage"].get("completion_tokens") or 0) for r in measured)
    cache = sum(int(usage_cache(r["usage"]) or 0) for r in measured)
    return {"runs": len(rows), "skipped": len(all_rows) - len(rows), "pass": passed,
            "pass_rate": round(passed / len(rows), 6) if rows else None,
            "seconds": round(sum(float(r.get("seconds") or 0.0) for r in rows), 3),
            "rounds": round(statistics.mean([int(r.get("rounds") or 0) for r in rows]), 3) if rows else None,
            "tokens": {"measured": len(measured), "unmeasured": len(rows) - len(measured),
                       "prompt_tokens": prompt, "completion_tokens": completion,
                       "total_tokens": prompt + completion, "cache_read_tokens": cache}}


def _token_verdict(records: list, heldout_ids: list) -> dict:
    by = {(r["entry"], r["arm"]): r for r in records}
    skipped = [eid for eid in heldout_ids
               if any((by.get((eid, arm)) or {}).get("skipped") for arm in ("B", "C"))]
    missing = [eid for eid in heldout_ids
               if eid not in skipped and ((eid, "B") not in by or (eid, "C") not in by)]
    if skipped or missing:
        parts = []
        if missing:
            parts.append("missing runs: " + ", ".join(missing))
        if skipped:
            parts.append("skipped runs: " + ", ".join(skipped))
        return {"verdict": "unknown", "b": None, "c": None, "reason": "; ".join(parts)}
    unmeasured = []
    for eid in heldout_ids:
        for arm in ("B", "C"):
            if usage_tokens(by[(eid, arm)].get("usage")) is None:
                unmeasured.append(f"{eid} {arm}")
    if unmeasured:
        return {"verdict": "unknown", "b": None, "c": None,
                "reason": "unmeasured usage: " + ", ".join(unmeasured)}
    b_total = sum(usage_tokens(by[(eid, "B")]["usage"]) for eid in heldout_ids)
    c_total = sum(usage_tokens(by[(eid, "C")]["usage"]) for eid in heldout_ids)
    if c_total < b_total:
        return {"verdict": "ok", "b": b_total, "c": c_total,
                "reason": f"C total {c_total} < B total {b_total}"}
    return {"verdict": "fail", "b": b_total, "c": c_total,
            "reason": f"C total {c_total} >= B total {b_total}"}


def evaluate(records: list, corpus: dict, *, seed: int = BOOTSTRAP_SEED,
             resamples: int = BOOTSTRAP_RESAMPLES, corpus_path=None) -> dict:
    """Build the gate report from run records. Pure and deterministic for fixed inputs."""
    known = {entry["id"]: entry for entry in corpus["entries"]}
    seen = set()
    clean = []
    for r in records:
        if not isinstance(r, dict):
            raise ValueError("each record must be an object")
        eid = r.get("entry")
        if eid not in known:
            raise ValueError(f"record for unknown corpus entry {eid!r}")
        arm = r.get("arm")
        if arm not in ARMS:
            raise ValueError(f"record for {eid!r} has unknown arm {arm!r}")
        if (eid, arm) in seen:
            raise ValueError(f"duplicate record for {eid!r} arm {arm}")
        seen.add((eid, arm))
        if not isinstance(r.get("pass"), bool):
            raise ValueError(f"record {eid!r}/{arm} has no boolean pass")
        clean.append({**r, "split": known[eid]["split"]})   # corpus split is authoritative
    clean.sort(key=lambda r: (r["entry"], r["arm"]))

    heldout_ids = [e["id"] for e in corpus["entries"] if e["split"] == "heldout"]
    heldout_run_ids = [eid for eid in heldout_ids if any(r["entry"] == eid for r in clean)]
    tuning_ids = [e["id"] for e in corpus["entries"] if e["split"] == "tuning"]

    by = {(r["entry"], r["arm"]): r for r in clean}

    def usable(eid: str, arm: str) -> bool:
        rec = by.get((eid, arm))
        return rec is not None and not rec.get("skipped")

    pairs = [(eid, by[(eid, "B")], by[(eid, "C")]) for eid in heldout_ids
             if usable(eid, "B") and usable(eid, "C")]
    if pairs:
        boot = paired_bootstrap([1 if c["pass"] else 0 for _e, _b, c in pairs],
                                [1 if b["pass"] else 0 for _e, b, _c in pairs],
                                seed=seed, resamples=resamples)
        boot["heldout"] = [eid for eid, _b, _c in pairs]
        boot["missing"] = [eid for eid in heldout_ids if eid not in boot["heldout"]]
        boot["available"] = True
    else:
        boot = {"n": 0, "seed": seed, "resamples": resamples, "available": False,
                "reason": "no heldout entry has both B and C runs", "heldout": [],
                "missing": heldout_ids, "degenerate": True}

    tokens = _token_verdict(clean, heldout_ids)

    reasons, verdict = [], "unknown"
    if not pairs:
        reasons.append("pass-rate: no paired heldout runs")
    elif boot["pass_rate_ok"]:
        reasons.append(f"pass-rate: 95% lower bound {boot['lower']:.4f} >= -epsilon ({-EPSILON})")
    else:
        reasons.append(f"pass-rate: 95% lower bound {boot['lower']:.4f} < -epsilon ({-EPSILON})")
    reasons.append("tokens: " + tokens["reason"])
    if not pairs:
        verdict = "unknown"
    elif not boot["pass_rate_ok"] or tokens["verdict"] == "fail":
        verdict = "fail"
    elif tokens["verdict"] == "unknown":
        verdict = "unknown"
    else:
        verdict = "pass"

    return {
        "schema_version": "1.0",
        "corpus_sha256": _corpus_hash(corpus, corpus_path),
        "seed": seed, "resamples": resamples, "epsilon": EPSILON,
        "entries": {"tuning": tuning_ids, "heldout": heldout_ids,
                    "ran": sorted({r["entry"] for r in clean}),
                    "heldout_ran": heldout_run_ids},
        "runs": len(clean),
        "arms": {arm: {"mcp": ARM_MCP[arm],
                       "tuning": _arm_split(clean, arm, "tuning"),
                       "heldout": _arm_split(clean, arm, "heldout")} for arm in ARMS},
        "bootstrap": boot,
        "tokens": tokens,
        "gate": {"verdict": verdict, "reasons": reasons},
    }


def format_summary(report: dict) -> str:
    """One short human summary; numbers only, no recommendation."""
    ent = report["entries"]
    lines = [f"C-26 eval gate — corpus {report['corpus_sha256'][:12]}  "
             f"(heldout {len(ent['heldout'])}, tuning {len(ent['tuning'])}; "
             f"{report['runs']} runs, seed {report['seed']})", "",
             "| arm | mcp | tuning pass | heldout pass | heldout tokens | heldout cache | wall s |",
             "|---|---|---|---|---|---|---|"]
    for arm in ARMS:
        a = report["arms"][arm]
        t, h = a["tuning"], a["heldout"]
        tok = h["tokens"]
        token_txt = f"{tok['total_tokens']}" if tok["unmeasured"] == 0 else \
            f"{tok['total_tokens']} ({tok['unmeasured']} unmeasured)"
        tr = f"{t['pass']}/{t['runs']}" if t["runs"] else "-"
        hr = f"{h['pass']}/{h['runs']}" if h["runs"] else "-"
        if t.get("skipped"):
            tr += f" (+{t['skipped']} skipped)"
        if h.get("skipped"):
            hr += f" (+{h['skipped']} skipped)"
        lines.append(f"| {arm} | {a['mcp']} | {tr} | {hr} | {token_txt} | "
                     f"{tok['cache_read_tokens']} | {h['seconds']:.1f} |")
    boot = report["bootstrap"]
    if boot.get("available"):
        lines += ["", f"bootstrap: C-B = {boot['point']:+.4f}, 95% lower {boot['lower']:+.4f} "
                      f"(n={boot['n']}, epsilon {report['epsilon']})"
                      + (" [degenerate n<2]" if boot.get("degenerate") else "")]
    else:
        lines += ["", "bootstrap: unavailable — " + str(boot.get("reason"))]
    lines.append(f"tokens: {report['tokens']['verdict']} — {report['tokens']['reason']}")
    lines.append(f"gate: {report['gate']['verdict'].upper()}")
    for reason in report["gate"]["reasons"]:
        lines.append(f"  - {reason}")
    return "\n".join(lines)


# ------------------------------------------------------------------ offline fixtures and runner


def offline_files() -> dict:
    """A small stand-in project every offline corpus entry runs against (not the real slice)."""
    return {"calc.py": "def add(a, b):\n    return a - b\n",
            "tests/test_calc.py": HDR + "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            ".gitignore": "__pycache__/\n"}


def offline_steps() -> list:
    from eval import run as R

    return [{"call": "read", "args": {"spec": "calc.py"}},
            {"call": "edit", "args": {"path": "calc.py", "old": "a - b", "new": "a + b"}},
            {"call": "run", "args": {"command": R.sub(CHECK)}},
            {"call": "finish", "args": {"summary": "fixed; check passes"}}]


def _offline_config(url: str) -> str:
    argv = json.dumps([PY, str(FAKE_MCP)])
    return (f'[models.fake]\nbase_url = {json.dumps(url)}\nmodel = "fake"\n'
            f'key_env = "C26_FAKE_KEY"\n\n[sandbox]\nmode = "policy"\n\n[worker]\nbackoff_s = 0.05\n\n'
            f'[mcp_servers.svc]\ncommand = {argv}\nargs = ["--prefix", "svc", "--tools", "6"]\n')


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _record(entry: dict, arm: str, mode: str, pass_: bool, *, verdict=None, status=None,
            seconds=0.0, rounds=None, usage=None, tid=None, checks=None, error=None,
            skipped=None) -> dict:
    record = {"entry": entry["id"], "split": entry["split"], "arm": arm, "mode": mode,
              "backend": None, "model": None,
              "pass": bool(pass_), "verdict": verdict, "status": status,
              "checks": list(checks if checks is not None else entry["checks"]),
              "seconds": round(float(seconds), 3), "rounds": rounds,
              "usage": usage if isinstance(usage, dict) else
                       {"source": UNMEASURED, "reason": "no usage key in report.json"},
              "tid": tid}
    if error:
        record["error"] = str(error)[:500]
    if skipped:
        record["skipped"] = str(skipped)[:300]
    return record


def _wait_done(host, tid: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            host("task", "cancel", tid)
            return {}
        w = host("task", "wait", tid, "--timeout", str(max(1, min(60, int(remaining)))))
        data = w.get("data") or {}
        if data.get("done") or w.get("done"):
            return data
        if not w.get("ok", True):
            return {}


def _finish_record(root: Path, entry: dict, arm: str, mode: str, tid: str, backend: str,
                   model: str, seconds: float, checks) -> dict:
    task_dir = root / ".agentkit" / "tasks" / tid
    report = _read_json(task_dir / "report.json", {}) or {}
    task = _read_json(task_dir / "task.json", {}) or {}
    usage = report.get("usage")
    if not isinstance(usage, dict):
        usage = {"source": UNMEASURED,
                 "reason": "report.json has no usage key ([usage] disabled)"}
    rec = _record(entry, arm, mode, report.get("verdict") == "pass",
                  verdict=report.get("verdict"), status=report.get("status"),
                  seconds=seconds, rounds=task.get("rounds"), usage=usage, tid=tid, checks=checks)
    rec["backend"], rec["model"] = backend, model
    return rec


def run_offline_entry(entry: dict, arm: str, *, server, workdir, registry=("svc",),
                      budget_minutes: float = 5, timeout: float = 180) -> dict:
    """One corpus entry under one arm, fake model, synthetic stand-in project. No network."""
    from eval import run as R

    root = R.make_repo(Path(workdir) / f"{entry['id']}-{arm}", offline_files())
    cfg = root / ".agentkit" / "config.toml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text(_offline_config(server.url), encoding="utf-8")
    fake_key = "fk" + "-c26-offline"
    env = {**os.environ, "C26_FAKE_KEY": fake_key,
           "PYTHONPATH": os.pathsep.join(p for p in (str(ROOT), os.environ.get("PYTHONPATH")) if p)}
    host = R.Host(root, env)
    marker = f"[C26:{entry['id']}]"
    goal = f"{entry['goal']} {marker}"
    server.add(marker, offline_steps())
    args = arm_args(entry, arm, registry=sorted(registry), backend="builtin", model="fake")
    cmd = create_command(args, goal=goal, checks=[R.sub(CHECK)], budget_minutes=budget_minutes)
    t0 = time.monotonic()
    created = host(*cmd)
    if not created.get("ok"):
        return _record(entry, arm, "offline", False, error=created.get("error"),
                       seconds=time.monotonic() - t0, checks=[R.sub(CHECK)])
    tid = (created.get("data") or {}).get("id")
    _wait_done(host, tid, timeout)
    rec = _finish_record(root, entry, arm, "offline", tid, "builtin", "fake",
                         time.monotonic() - t0, [R.sub(CHECK)])
    rec["fixture"] = "offline-standin"
    return rec


# ------------------------------------------------------------------ real runs


def _git(repo, *args, check=True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if check and r.returncode != 0:
        raise Unavailable(f"git {' '.join(args[:2])} failed: "
                          f"{r.stderr.decode('utf-8', 'replace')[-300:]}")
    return r


def prepare_entry_repo(source_repo, entry: dict, dest) -> dict:
    """A fresh repo at the slice's pre-landing tree, with its acceptance tests overlaid.

    HEAD is ``base_ref``; the test files in ``entry.checks`` are copied from ``landed_ref``
    (or HEAD when no landed ref is recorded), so acceptance is the slice's real tests and the
    worker cannot weaken them without a ``tests_modified`` flag. The result is committed as
    one harness commit: that commit is what ``task create`` uses as the base.
    """
    from eval import run as R

    source = Path(source_repo)
    base = entry.get("base_ref")
    if not base:
        raise Unavailable(f"{entry['id']}: no base_ref (pre-slice checkout unknown)")
    base_commit = _git(source, "rev-parse", "--verify", f"{base}^{{commit}}").stdout.decode().strip()
    test_ref = entry.get("landed_ref") or "HEAD"
    tests_commit = _git(source, "rev-parse", "--verify", f"{test_ref}^{{commit}}").stdout.decode().strip()
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    archive = _git(source, "archive", base_commit).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True)
    for rel in entry["checks"]:
        shown = subprocess.run(["git", "-C", str(source), "show", f"{tests_commit}:{rel}"],
                               capture_output=True)
        if shown.returncode != 0:
            raise Unavailable(f"{entry['id']}: acceptance file {rel!r} missing at {tests_commit[:12]}")
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(shown.stdout)
    env = {**os.environ, **R.GIT_ENV}
    for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                 ["commit", "-qm", f"c26 eval base: {entry['id']}"]):
        subprocess.run(["git", "-C", str(dest), *args], check=True, capture_output=True, env=env)
    head = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"], capture_output=True,
                          check=True).stdout.decode().strip()
    return {"root": dest, "head": head, "source_base": base_commit, "tests_from": tests_commit}


def _real_config(backend: str, model: str, *, base_url="", model_id="", key_env="",
                 price_in=0.0, price_out=0.0, context=None, worker_config="",
                 gateway_db="", sandbox_mode="") -> str:
    text = (worker_config or "").rstrip()
    if backend == "builtin":
        if not base_url or not model_id:
            raise ValueError("real builtin runs need --base-url and --model-id")
        block = [f"[models.{model}]", f"base_url = {json.dumps(base_url)}",
                 f"model = {json.dumps(model_id)}"]
        if key_env:
            block.append(f"key_env = {json.dumps(key_env)}")
        if context:
            block.append(f"context = {int(context)}")
        block += [f"price_in = {float(price_in)}", f"price_out = {float(price_out)}"]
        text = "\n".join(block) + ("\n\n" + text if text else "")
    if "[sandbox]" not in text:
        text += f'\n\n[sandbox]\nmode = {json.dumps(sandbox_mode or "policy")}\n'
    if gateway_db:
        text += f'\n[usage]\nenabled = true\ngateway_db = {json.dumps(gateway_db)}\n'
    return text.strip() + "\n"


def _brief_goal(entry: dict, briefs_dir) -> tuple:
    base = entry["goal"]
    if not briefs_dir:
        return base, False
    path = Path(briefs_dir) / entry["brief_ref"]
    if not path.is_file():
        return base, False
    return f"{base}\n\n{path.read_text(encoding='utf-8')}", True


def preflight_entry(root, checks, *, timeout: float = 300) -> dict:
    """Prove the slice is not already done at the prepared base (local, no model, no quota).

    Runs the acceptance checks in the prepared checkout. A real gate needs the tests to fail
    before the worker starts; if they already pass, the corpus entry is mis-grounded and the
    run would measure nothing. Returns ``{"ok": bool, "results": [...]}``; ``ok`` false carries
    ``reason``.
    """
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        p for p in (str(Path(root).resolve()), os.environ.get("PYTHONPATH")) if p)}
    results = []
    for check in checks:
        argv = [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", check]
        try:
            r = subprocess.run(argv, cwd=str(root), capture_output=True, text=True,
                               env=env, timeout=timeout)
            code, out = r.returncode, (r.stdout + r.stderr)
        except subprocess.SubprocessError as e:
            code, out = None, str(e)
        results.append({"check": check, "exit": code, "tail": out[-300:]})
    if any(item["exit"] is None for item in results):
        return {"ok": False, "reason": "acceptance check did not run (timeout)", "results": results}
    if any(item["exit"] == 0 for item in results):
        return {"ok": False, "reason": "the slice already passes at base_ref", "results": results}
    return {"ok": True, "results": results}


def run_real_entry(entry: dict, arm: str, *, repo, workdir, backend: str, model: str,
                   config: str, budget_minutes: float = 10, timeout: float = 900,
                   briefs_dir=None, usage_prefix: str = "c26", preflight: bool = True) -> dict:
    """One corpus entry under one arm against a real backend/model. Network/quota used."""
    from eval import run as R

    dest = Path(workdir) / f"{entry['id']}-{arm}"
    try:
        prepared = prepare_entry_repo(repo, entry, dest)
    except Unavailable as e:
        return _record(entry, arm, "real", False, skipped=str(e), error=None,
                       checks=entry["checks"])
    root = prepared["root"]
    if preflight:
        proof = preflight_entry(root, entry["checks"], timeout=max(60.0, timeout / 3))
        if not proof["ok"]:
            return _record(entry, arm, "real", False, skipped=str(proof["reason"]),
                           checks=entry["checks"])
    (root / ".agentkit").mkdir(exist_ok=True)
    (root / ".agentkit" / "config.toml").write_text(config, encoding="utf-8")
    host = R.Host(root, {**os.environ, "PYTHONPATH": os.pathsep.join(
        p for p in (str(ROOT), os.environ.get("PYTHONPATH")) if p)})
    registry = sorted(_registry_for(config, root))
    args = arm_args(entry, arm, registry=registry, backend=backend, model=model)
    args["allow_baseline_pass"] = True
    goal, with_brief = _brief_goal(entry, briefs_dir)
    token = f"{usage_prefix}-{entry['id']}-{arm.lower()}" if usage_prefix else ""
    cmd = create_command(args, goal=goal, checks=entry["checks"], usage_token=token,
                         budget_minutes=budget_minutes)
    t0 = time.monotonic()
    created = host(*cmd)
    if not created.get("ok"):
        rec = _record(entry, arm, "real", False, error=created.get("error"),
                      seconds=time.monotonic() - t0)
        rec["backend"], rec["model"] = backend, model
        return rec
    tid = (created.get("data") or {}).get("id")
    _wait_done(host, tid, timeout)
    rec = _finish_record(root, entry, arm, "real", tid, backend, model,
                         time.monotonic() - t0, entry["checks"])
    rec["base_commit"] = prepared["head"]
    rec["brief"] = with_brief
    return rec


def _registry_for(config_text: str, root) -> list:
    """Registered MCP server names after the run config is written (arm B's whole set)."""
    import tempfile

    from agentkit.config import _read

    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
        f.write(config_text)
        path = f.name
    try:
        return sorted((_read(Path(path)) or {}).get("mcp_servers") or {})
    finally:
        os.unlink(path)


# ------------------------------------------------------------------ CLI


def _select_entries(corpus: dict, requested) -> list:
    if not requested:
        return list(corpus["entries"])
    wanted = [x.strip() for x in str(requested).split(",") if x.strip()]
    unknown = [x for x in wanted if not any(e["id"] == x for e in corpus["entries"])]
    if unknown:
        raise SystemExit(f"unknown corpus entry: {', '.join(unknown)}")
    return [entry_by_id(corpus, eid) for eid in wanted]


def _select_arms(text: str) -> list:
    arms = [x.strip().upper() for x in str(text or "").split(",") if x.strip()]
    if not arms or any(a not in ARMS for a in arms):
        raise SystemExit("--arms takes a comma list of A,B,C")
    return arms


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.c26_eval",
                                 description="C-26 WP5 tools-zone eval gate (A/B/C, epsilon fixed)")
    ap.add_argument("--offline", action="store_true", help="fake model, synthetic stand-in project")
    ap.add_argument("--entries", help="comma-separated corpus ids (default: all frozen entries)")
    ap.add_argument("--arms", default="A,B,C")
    ap.add_argument("--out", help="write the gate report JSON here")
    ap.add_argument("--seed", type=int, default=BOOTSTRAP_SEED, help="bootstrap seed (recorded)")
    ap.add_argument("--resamples", type=int, default=BOOTSTRAP_RESAMPLES)
    ap.add_argument("--workdir", help="where task repos are built (default: a temp dir)")
    ap.add_argument("--keep", action="store_true", help="keep --workdir even on success")
    ap.add_argument("--repo", help="real run: checkout with the corpus base refs")
    ap.add_argument("--briefs-dir", help="real run: directory holding brief-box-<id>.md")
    ap.add_argument("--backend", default="builtin")
    ap.add_argument("--model", help="worker model name (offline: fake)")
    ap.add_argument("--base-url", help="real builtin run: OpenAI-compatible endpoint")
    ap.add_argument("--model-id", help="real builtin run: model id at that endpoint")
    ap.add_argument("--key-env", default="")
    ap.add_argument("--price-in", type=float, default=0.0)
    ap.add_argument("--price-out", type=float, default=0.0)
    ap.add_argument("--context", type=int)
    ap.add_argument("--worker-config", default="", help="real run: extra TOML (external backends)")
    ap.add_argument("--gateway-db", default="", help="real run: WP0 gateway log (read-only)")
    ap.add_argument("--usage-prefix", default="c26",
                    help="real run: gateway token name prefix (token = PREFIX-ENTRY-ARM)")
    ap.add_argument("--sandbox-mode", default="", help="real run: default [sandbox] mode when absent")
    ap.add_argument("--budget-minutes", type=float, default=10)
    ap.add_argument("--timeout", type=float, default=900)
    ap.add_argument("--no-preflight", action="store_true",
                    help="real run: skip proving the prepared copy fails its checks at base")
    a = ap.parse_args(argv)

    corpus = load_corpus()
    entries = _select_entries(corpus, a.entries)
    arms = _select_arms(a.arms)
    work = Path(a.workdir) if a.workdir else Path(tempfile.mkdtemp(prefix="c26-eval-"))
    records = []
    try:
        if a.offline:
            from eval.fake_openai import FakeOpenAI

            with FakeOpenAI() as server:
                for entry in entries:
                    for arm in arms:
                        records.append(run_offline_entry(
                            entry, arm, server=server, workdir=work,
                            budget_minutes=a.budget_minutes, timeout=a.timeout))
        else:
            if not a.repo or not a.model:
                raise SystemExit("real runs need --repo and --model")
            config = _real_config(a.backend, a.model, base_url=a.base_url,
                                  model_id=a.model_id, key_env=a.key_env, price_in=a.price_in,
                                  price_out=a.price_out, context=a.context,
                                  worker_config=a.worker_config, gateway_db=a.gateway_db,
                                  sandbox_mode=a.sandbox_mode)
            for entry in entries:
                for arm in arms:
                    records.append(run_real_entry(
                        entry, arm, repo=a.repo, workdir=work, backend=a.backend,
                        model=a.model, config=config, budget_minutes=a.budget_minutes,
                        timeout=a.timeout, briefs_dir=a.briefs_dir,
                        usage_prefix=a.usage_prefix, preflight=not a.no_preflight))
        report = evaluate(records, corpus, seed=a.seed, resamples=a.resamples)
        print(format_summary(report))
        errors = [r for r in records if r.get("error")]
        if a.out:
            out = Path(a.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({**report, "records": records}, ensure_ascii=False,
                                      indent=1, sort_keys=True) + "\n", encoding="utf-8")
            print(f"report: {out}")
        return 1 if errors else 0
    finally:
        # An explicit --workdir belongs to the caller: only the implicit temp dir is removed.
        if not a.workdir:
            shutil.rmtree(work, ignore_errors=True)
        elif a.keep:
            print(f"workdir: {work}")


if __name__ == "__main__":
    raise SystemExit(main())
