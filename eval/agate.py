# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural step 5: a corpus of REAL tasks and a paired on/off gate.

The question this module answers is not "did the feature look good in reasoning?" but "with the
feature on and the feature off, on the same real tasks, is the pass rate not worse by more than
the pre-registered epsilon, and are measured tokens lower?" -- the owner's rule that feature
decisions are settled by paired measurement.

Three pieces, and the boundaries between them are the point:

* A **corpus entry** is one real task: ``{id, split, brief, baseline_ref, check, landed_ref,
  outcome, provenance}``. ``outcome`` carries what the task record actually recorded --
  state, verdict, diff stats, rounds and tokens. A token number is either measured (read from
  the gateway ledger) or explicitly ``unmeasured``; an estimate is a schema error, not a
  fallback. ``provenance`` names where the entry came from (a git release or a task store) and
  the exact ref. The id is a hash of the entry's content, so the same task harvested twice is
  one entry.
* The **harvester** only reads. It walks ``.agentkit/tasks/*/`` and ``.agentkit/retrospectives/``,
  builds entries, and proves it changed nothing: it snapshots every file it touched and raises
  if a byte moved. Private goal text goes through the existing redaction rules.
* The **gate** is a pure function over run records plus a dry-run planner. It reuses C-26 WP5's
  frozen ``EPSILON``, bootstrap seed and split rule by importing them -- this module does not
  get to re-register its own threshold. Only held-out entries enter the pass-rate bootstrap;
  tuning entries are reported as per-entry deltas and never gated. Dry run is the default and
  spends nothing; a real model A/B needs ``--real`` plus explicit backend/model/feature configs.

Usage::

  python -m eval.agate --seed --repo . --out eval/corpus_real.json   # freeze the seed
  python -m eval.agate --harvest --repo . --out /tmp/harvest.json    # read-only over task stores
  # acceptance-time: provenance.promote() -> auto_harvest() -> merge_corpus() (same merge seam)
  python -m eval.agate --dry                                         # plan + report, no model
  python -m eval.agate --records run.json --corpus eval/corpus_real.json --out gate.json
  python -m eval.agate --real --repo . --backend builtin --model NAME --base-url URL \\
      --model-id ID --key-env VAR --feature-on on.toml --feature-off off.toml --out gate.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

from .c26_eval import (BOOTSTRAP_RESAMPLES, BOOTSTRAP_SEED, EPSILON,
                       paired_bootstrap, usage_tokens)
from agentkit.redact import redact_text

CORPUS = Path(__file__).with_name("corpus_real.json")
SPLITS = ("tuning", "heldout")
ARMS = ("off", "on")
OUTCOME_STATES = ("landed", "accepted", "rejected", "unverified")
VERDICTS = ("pass", "fail", "needs_review", "invalid", "unverified")
PROVENANCE_SOURCES = ("git-history", "task-store")
UNMEASURED = "unmeasured"
BRIEF_MAX = 400

# Pre-registered split rule for the history seed, fixed before any gate is run: the structural
# series (v0.3.4 onward) is held out; everything earlier is tuning. Recorded in the corpus file
# and pinned by tests/test_eval_corpus.py.
HOLDOUT_FROM = (0, 3, 4)

PY = sys.executable
ROOT = Path(__file__).resolve().parent.parent


class CorpusError(ValueError):
    """A corpus entry could silently change the question (missing check/provenance, estimate...)."""


# ------------------------------------------------------------------ content addressing


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def content_id(entry: dict) -> str:
    """The entry's id is its content: brief, refs, checks, outcome state/verdict.

    Measurements are deliberately NOT part of the id -- the same task measured later is the
    same task, and a re-harvest of the same store must produce the same ids. ``split`` is an
    index decision, not task content, so it is not hashed either.
    """
    outcome = entry.get("outcome") or {}
    blob = {"brief": " ".join(str(entry.get("brief") or "").split()),
            "baseline_ref": entry.get("baseline_ref"),
            "landed_ref": entry.get("landed_ref"),
            "check": list(entry.get("check") or []),
            "state": outcome.get("state"), "verdict": outcome.get("verdict")}
    return "ec_" + hashlib.sha256(_canonical(blob).encode("utf-8")).hexdigest()[:16]


def corpus_sha256(path=None) -> str:
    return hashlib.sha256(Path(path or CORPUS).read_bytes()).hexdigest()


# ------------------------------------------------------------------ schema


def _one_line(text, where: str) -> str:
    value = " ".join(str(text or "").split())
    if not value:
        raise CorpusError(f"{where}: must not be empty")
    if len(value) > BRIEF_MAX:
        raise CorpusError(f"{where}: longer than {BRIEF_MAX} characters (freeze the brief, not the log)")
    return value


def _check_measurement(value, where: str, field: str) -> None:
    """A number must say where it came from; an estimate is not a measurement.

    Accepted shapes: ``{"source": "gateway", ...integers...}`` (read from the ledger) or
    ``{"source": "unmeasured", "reason": "..."}`` (carries no numbers at all). A bare number, a
    float, or any other source is rejected -- the same rule as ``usage.py`` and C-26 WP0.
    """
    if value is None:
        return
    if isinstance(value, bool) or isinstance(value, (int, float)):
        raise CorpusError(f"{where}: {field} is a bare number; say where it was measured "
                          "(gateway) or mark it unmeasured")
    if not isinstance(value, dict):
        raise CorpusError(f"{where}: {field} must be an object")
    source = value.get("source")
    if source == UNMEASURED:
        if not str(value.get("reason") or "").strip():
            raise CorpusError(f"{where}: unmeasured {field} needs a reason")
        numbers = [k for k in ("tokens", "prompt", "completion", "prompt_tokens", "completion_tokens")
                   if k in value]
        if numbers:
            raise CorpusError(f"{where}: unmeasured {field} carries numbers ({numbers[0]}); "
                              "unmeasured means none")
        return
    if source not in ("gateway",):
        raise CorpusError(f"{where}: {field} source {source!r} is not a measurement "
                          "(never estimated)")
    for key in ("tokens", "prompt", "completion", "prompt_tokens", "completion_tokens"):
        if key in value:
            n = value[key]
            if isinstance(n, bool) or not isinstance(n, int) or n < 0:
                raise CorpusError(f"{where}: {field}.{key} must be a non-negative integer")


def _check_provenance(prov, where: str) -> None:
    if not isinstance(prov, dict):
        raise CorpusError(f"{where}: missing provenance")
    if prov.get("source") not in PROVENANCE_SOURCES:
        raise CorpusError(f"{where}: provenance.source must be one of {PROVENANCE_SOURCES}")
    refs = prov.get("refs")
    ref = prov.get("ref")
    if refs is not None:
        if not isinstance(refs, list) or not refs or any(not isinstance(r, str) or not r.strip() for r in refs):
            raise CorpusError(f"{where}: provenance.refs must be a non-empty list of refs")
    elif not isinstance(ref, str) or not ref.strip():
        raise CorpusError(f"{where}: missing provenance ref (where this task came from)")
    if not isinstance(prov.get("recorded"), str) or not prov["recorded"].strip():
        raise CorpusError(f"{where}: provenance.recorded is required")


def validate_corpus(data: dict) -> dict:
    """Reject anything that could silently turn the corpus into a wish list. Returns ``data``."""
    if not isinstance(data, dict):
        raise CorpusError("corpus must be a JSON object")
    if data.get("epsilon") is not None and data["epsilon"] != EPSILON:
        raise CorpusError(f"corpus pre-registers epsilon={data['epsilon']!r}, WP5 has {EPSILON}")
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
        entry["brief"] = _one_line(entry.get("brief"), f"{where}: brief")
        base = entry.get("baseline_ref")
        if not isinstance(base, str) or not base.strip():
            raise CorpusError(f"{where}: missing baseline_ref (the pre-slice tree)")
        landed = entry.get("landed_ref")
        if landed is not None and (not isinstance(landed, str) or not landed.strip()):
            raise CorpusError(f"{where}: landed_ref must be a non-empty string or null")
        checks = entry.get("check")
        if not isinstance(checks, list) or not checks:
            raise CorpusError(f"{where}: missing check (the acceptance test of the real task)")
        if any(not isinstance(c, str) or not c.strip() for c in checks):
            raise CorpusError(f"{where}: every item in check must be a non-empty string")
        outcome = entry.get("outcome")
        if not isinstance(outcome, dict):
            raise CorpusError(f"{where}: missing outcome")
        if outcome.get("state") not in OUTCOME_STATES:
            raise CorpusError(f"{where}: outcome.state must be one of {OUTCOME_STATES}")
        if outcome.get("verdict") not in VERDICTS:
            raise CorpusError(f"{where}: outcome.verdict must be one of {VERDICTS}")
        diff = outcome.get("diff")
        if diff is not None:
            if not isinstance(diff, dict) or isinstance(diff.get("files"), bool) \
                    or not isinstance(diff.get("files"), int) or diff["files"] < 0:
                raise CorpusError(f"{where}: outcome.diff must be {{'files': n}} or null")
        rounds = outcome.get("rounds")
        if rounds is not None and (isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 0):
            raise CorpusError(f"{where}: outcome.rounds must be a non-negative integer or null")
        _check_measurement(outcome.get("tokens"), where, "outcome.tokens")
        for key in outcome:
            if "estimate" in str(key).lower():
                raise CorpusError(f"{where}: outcome.{key} is an estimate; estimates are not outcomes")
        _check_provenance(entry.get("provenance"), where)
        if eid != content_id(entry):
            raise CorpusError(f"{where}: id is not the content hash (got {content_id(entry)!r})")
    return data


def load_corpus(path=None) -> dict:
    p = Path(path or CORPUS)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CorpusError(f"cannot read corpus {p}: {e}") from None
    return validate_corpus(data)


# ------------------------------------------------------------------ harvester (read-only)


def _tree_snapshot(root: Path) -> dict:
    snap = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = str(path.relative_to(root))
            snap[rel] = (path.stat().st_mtime_ns,
                         hashlib.sha256(path.read_bytes()).hexdigest())
    return snap


def _measured_total(measured) -> Optional[int]:
    if not isinstance(measured, dict) or measured.get("source") != "gateway":
        return None
    return measured.get("tokens")


def _measure_tokens(usage) -> dict:
    """A task record's usage, as a measurement or as unmeasured -- never as a number."""
    if not isinstance(usage, dict) or usage.get("source") != "gateway":
        reason = str((usage or {}).get("reason") if isinstance(usage, dict) else "") or "no gateway usage recorded"
        return {"source": UNMEASURED, "reason": reason[:200]}
    out = {"source": "gateway"}
    for key in ("prompt_tokens", "completion_tokens", "prompt", "completion", "cache_read_tokens"):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            out[key] = value
    prompt = out.get("prompt_tokens", out.get("prompt"))
    completion = out.get("completion_tokens", out.get("completion"))
    if prompt is not None and completion is not None:
        out["tokens"] = prompt + completion
    return out


def _checks_passed(report: dict) -> bool:
    """True when the report records at least one check and every recorded check passed."""
    checks = (report or {}).get("checks")
    return bool(checks) and all(isinstance(c, dict) and c.get("result") == "pass"
                                and c.get("exit", 0) == 0 for c in checks)


def _task_to_entry(task: dict, report: dict, *, split: str = "tuning",
                   verified_elsewhere: bool = False) -> Optional[dict]:
    goal = task.get("goal_summary_en") or task.get("goal_original") or task.get("goal") or ""
    brief = _one_line(redact_text(" ".join(str(goal).splitlines()[:1]))[:BRIEF_MAX], "task brief")
    checks = task.get("checks")
    base = task.get("base")
    verdict = task.get("verdict") or (report or {}).get("verdict")
    if not checks or not base or verdict not in VERDICTS:
        return None
    if task.get("status") != "done" or verdict != "pass":
        # Backfill only: a needs_review record is a verified acceptance when its own report says
        # every check passed. The verdict is kept as recorded, never upgraded to pass.
        if not (verified_elsewhere and verdict == "needs_review" and _checks_passed(report)):
            return None  # a task without a verified acceptance has no reusable outcome
    changed = (report or {}).get("changed")
    diff = {"files": len(changed)} if isinstance(changed, list) else None
    rounds = task.get("rounds")
    if isinstance(rounds, bool) or not isinstance(rounds, int):
        rounds = None
    usage = (report or {}).get("usage")
    outcome = {"state": "accepted" if task.get("accepted") else "landed",
               "verdict": verdict, "diff": diff, "rounds": rounds,
               "tokens": _measure_tokens(usage)}
    entry = {"split": split, "brief": brief, "baseline_ref": str(base),
             "landed_ref": None, "check": [str(c) for c in checks], "outcome": outcome,
             "provenance": {"source": "task-store", "refs": [task["id"]],
                            "recorded": time.strftime("%Y-%m-%d"),
                            "note": f"harvested from .agentkit/tasks/{task['id']}/"}}
    entry["id"] = content_id(entry)
    return entry


def harvest_task_store(root, *, backfill: bool = False) -> dict:
    """Read every task record under ``root`` and return corpus entries. Never writes.

    Only a task whose acceptance actually verified with a check and a base commit is an entry: a
    rejected or broken task has no reusable outcome to offer the gate. The rest are reported with
    a reason, never dropped silently. The store is snapshotted before and after the read and a
    change raises -- the harvester has no business writing.

    ``backfill=True`` is the historical-corpus mode: it also admits a ``needs_review`` record
    whose own report shows every check passing (the honest landing shape -- the verifier flags
    any task that wrote its own acceptance test). The verdict stays ``needs_review``; nothing is
    upgraded to ``pass``. The acceptance-time call keeps the strict gate.
    """
    root = Path(root)
    store = root / ".agentkit" / "tasks"  # only what is read: logs/worktrees are not ours to police
    before = _tree_snapshot(store) if store.exists() else {}
    entries: dict[str, dict] = {}
    read = skipped = 0
    skip_reasons: dict[str, int] = {}

    def skip(reason: str) -> None:
        nonlocal skipped
        skipped += 1
        skip_reasons[reason] = skip_reasons.get(reason, 0) + 1

    for td in sorted(store.iterdir()) if store.exists() else []:
        task_file = td / "task.json"
        if not task_file.is_file():
            continue
        read += 1
        try:
            task = json.loads(task_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            skip("unreadable task.json")
            continue
        report = {}
        rp = td / "report.json"
        if rp.is_file():
            try:
                report = json.loads(rp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                report = {}
        if backfill and task.get("rejected"):
            skip("task was rejected")
            continue
        if not backfill and report.get("suspicious"):
            skip("suspicious run")
            continue
        entry = _task_to_entry(task, report, verified_elsewhere=backfill)
        if entry is None:
            verdict = task.get("verdict") or report.get("verdict")
            if task.get("status") != "done":
                reason = f"not terminal-done (status {task.get('status') or 'unknown'})"
            elif verdict == "needs_review":
                reason = "needs_review without a passing check in its report"
            else:
                reason = "no verified acceptance recorded (done + pass/check/base)"
            skip(reason)
            continue
        if backfill and report.get("suspicious"):
            entry["provenance"]["suspicious"] = report["suspicious"][:4]
        known = entries.get(entry["id"])
        if known is None:
            entries[entry["id"]] = entry
        else:  # the same task content recorded twice: one entry, both refs, still no write
            known["provenance"]["refs"] = sorted(set(known["provenance"]["refs"]) | {task["id"]})
            if _measured_total(entry["outcome"]["tokens"]) is not None:
                known["outcome"]["tokens"] = entry["outcome"]["tokens"]
    after = _tree_snapshot(store) if store.exists() else {}
    if before != after:
        moved = sorted(set(before) ^ set(after) | {k for k in before.keys() & after.keys()
                                                   if before[k] != after[k]})
        raise CorpusError(f"harvester changed the task store: {moved[:3]}")
    return {"entries": sorted(entries.values(), key=lambda e: e["id"]),
            "read": read, "skipped": skipped, "skip_reasons": skip_reasons,
            "read_only": True}


def backfill_task_store(root) -> dict:
    """One-shot historical backfill: the same reader over the task store, wider terminal gate.

    Why the corpus stayed at its seed: the acceptance-time harvest only runs from
    ``decide(accept=True)`` (``provenance.promote``), and the manager lands most slices by
    merging the branch, not by accepting the task -- and every landed record that wrote its own
    acceptance test is ``needs_review``, which the strict gate refuses. Backfill reads the same
    records through ``harvest_task_store(backfill=True)`` and merges them through the one
    ``merge_corpus`` seam, so shape, tuning split and content-hash idempotency are unchanged.
    """
    return harvest_task_store(root, backfill=True)


def merge_corpus(path, incoming, *, extra: Optional[dict] = None,
                 read_from=None, write: bool = True) -> dict:
    """The ONE merge seam: existing entries kept, new ones enter ``tuning`` idempotently.

    A new task is never held out without a recorded split decision, so the split is assigned
    here and nowhere else -- whatever a caller passed on an incoming entry is overwritten. The
    merged corpus is validated *before* the file is touched, so a bad entry (say an estimate
    recorded as a measurement) leaves the corpus exactly as it was. Both the manual
    ``--harvest`` CLI and the acceptance-time auto-harvest call this; there is no second copy.
    ``read_from`` reads a different file than the one written (``--corpus`` in, ``--out``
    out); ``write=False`` merges and validates in memory only.
    """
    path = Path(path)
    src = Path(read_from) if read_from else path
    existing: dict = {}
    if src.is_file():
        existing = json.loads(src.read_text(encoding="utf-8"))
    merged = {e["id"]: e for e in existing.get("entries") or []}
    added = 0
    for entry in incoming:
        if entry["id"] in merged:
            continue  # content id: the same task harvested twice is one entry
        entry["split"] = "tuning"
        merged[entry["id"]] = entry
        added += 1
    data = {**existing, **(extra or {}), "schema_version": "2.0", "epsilon": EPSILON,
            "entries": sorted(merged.values(), key=lambda e: e["id"])}
    data.setdefault("frozen", time.strftime("%Y-%m-%d"))
    data.setdefault("split_rule", "seed split is fixed; harvested tasks enter tuning until a "
                                 "held-out decision is recorded")
    if data["entries"]:
        data = validate_corpus(data)
    if write and (added or (not path.is_file() and data["entries"])):
        _write(path, data)
    return {"added": added, "total": len(data["entries"]), "corpus": str(path)}


def auto_harvest(root, corpus_path=None) -> dict:
    """Acceptance-time harvest: read the task store, merge into the repo's corpus. Never writes
    the store (the harvester raises if a byte moves); writes only the corpus file.

    The corpus is the repo's own ``eval/corpus_real.json`` under ``root`` -- not this module's
    frozen file -- so a task store and the corpus it feeds always travel together.
    """
    root = Path(root)
    corpus = Path(corpus_path) if corpus_path else root / "eval" / "corpus_real.json"
    got = harvest_task_store(root)
    merged = merge_corpus(corpus, got["entries"],
                          extra={"harvested": time.strftime("%Y-%m-%d")})
    return {**merged, "read": got["read"], "skipped": got["skipped"],
            "read_only": got["read_only"]}


def record_harvest_event(root, *, ok: bool, **fields) -> None:
    """A harvest outcome is always recorded, success or failure: never silent."""
    try:
        from agentkit.events import EventLog

        EventLog(Path(root), "corpus-harvest", "eval").emit("corpus_harvest", ok=ok, **fields)
    except Exception:  # noqa: BLE001 -- logging must never break an acceptance
        pass


# ------------------------------------------------------------------ history seed


def _git(repo, *args, check=True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if check and r.returncode != 0:
        raise CorpusError(f"git {' '.join(args[:2])} failed: {r.stderr.decode('utf-8', 'replace')[-300:]}")
    return r


def _version(tag: str) -> Optional[tuple]:
    m = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag.strip())
    return tuple(int(x) for x in m.groups()) if m else None


def split_for_version(version: tuple) -> str:
    """The pre-registered split rule: the structural series is held out, earlier is tuning."""
    return "heldout" if version >= HOLDOUT_FROM else "tuning"


def _release_brief(repo, tag: str) -> str:
    """The release's own summary line from CHANGELOG.md at that tag; fallback names the commit."""
    shown = _git(repo, "show", f"{tag}:CHANGELOG.md", check=False)
    if shown.returncode != 0:
        return f"Land {tag}: the release's acceptance tests must pass at the tag."
    text = shown.stdout.decode("utf-8", "replace")
    version = tag.lstrip("v")
    m = re.search(rf"^##\s+{re.escape(version)}\b.*?$(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    body = m.group(1) if m else ""
    bullets, prose = [], []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ">")) or re.fullmatch(r"Released? \d{4}-\d{2}-\d{2}\.?", line):
            continue
        if line.startswith(("-", "*")):
            bullets.append(" ".join(line.lstrip("-* ").split()))
        else:
            prose.append(" ".join(line.split()))
    for candidate in prose + bullets:
        if len(candidate) >= 15:
            return redact_text(candidate)[:280]
    return f"Land {tag}: the release's acceptance tests must pass at the tag."


def _verify_entry(repo, entry: dict, *, timeout: float = 600) -> dict:
    """Prove the acceptance holds at landed_ref: run only the entry's new tests, there.

    Uses a detached worktree at the landed tag with the repository on PYTHONPATH. Returns the
    outcome fields; a test that cannot run is ``unverified``, never ``pass``.
    """
    landed = entry["landed_ref"]
    with tempfile.TemporaryDirectory(prefix="agate-verify-") as tmp:
        wt = Path(tmp) / "tree"
        add = _git(repo, "worktree", "add", "-q", "--detach", str(wt), landed, check=False)
        if add.returncode != 0:
            return {"state": "unverified", "verdict": "unverified",
                    "reason": "cannot prepare a checkout at landed_ref"}
        try:
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(
                p for p in (str(wt), os.environ.get("PYTHONPATH")) if p)}
            results = []
            for check in entry["check"]:
                try:
                    r = subprocess.run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", check],
                                       cwd=str(wt), capture_output=True, text=True, env=env,
                                       timeout=timeout)
                    results.append({"check": check, "exit": r.returncode})
                except subprocess.SubprocessError:
                    results.append({"check": check, "exit": None})
            failed = [r for r in results if r["exit"] != 0]
            if failed:
                return {"state": "unverified", "verdict": "unverified",
                        "reason": "acceptance did not pass at landed_ref", "runs": results}
            return {"state": "landed", "verdict": "pass", "verified_at": landed, "runs": results}
        finally:
            _git(repo, "worktree", "remove", "--force", str(wt), check=False)


def seed_from_history(repo, *, verify: bool = True, max_tag: Optional[str] = None) -> dict:
    """Derive corpus entries from this repo's release history. Reads git; never invents a task.

    A release is a real landed slice: its baseline_ref is the previous tag's tree, its check is
    the set of test files the release ADDED, and the outcome is the release landing (verified at
    the tag when ``verify`` is on). Releases that added no test file offer no acceptance test
    and are skipped -- fabricating a check for them would be the one thing this corpus must not
    do. Entries carry no rounds/tokens because git history did not record them: unmeasured.

    When ``max_tag`` is given, tags newer than ``max_tag`` (by semantic version) are ignored so
    a frozen corpus remains reproducible after subsequent releases are tagged.
    """
    repo = Path(repo)
    limit = _version(max_tag) if max_tag else None
    if max_tag and limit is None:
        raise CorpusError(f"invalid max_tag version: {max_tag!r}")
    tags = [t for t in _git(repo, "tag", "--list", "v*").stdout.decode().split()
            if _version(t) and (limit is None or _version(t) <= limit)]
    tags.sort(key=_version)
    entries, skipped, verified = [], [], {}
    for prev, tag in zip(tags, tags[1:]):
        added = _git(repo, "diff", "--name-only", "--diff-filter=A", f"{prev}..{tag}",
                     "--", "tests/*.py").stdout.decode().split()
        checks = sorted(p for p in added
                        if p.endswith(".py") and Path(p).name not in ("conftest.py",)
                        and not Path(p).name.startswith("fake_") and Path(p).name != "pack_seed.py")
        if not checks:
            skipped.append({"tag": tag, "reason": "release added no acceptance test file"})
            continue
        version = _version(tag)
        entry = {
            "split": split_for_version(version),
            "brief": _release_brief(repo, tag),
            "baseline_ref": _git(repo, "rev-parse", f"{prev}^{{commit}}").stdout.decode().strip(),
            "landed_ref": _git(repo, "rev-parse", f"{tag}^{{commit}}").stdout.decode().strip(),
            "check": checks,
            "outcome": {"state": "landed", "verdict": "pass", "diff": None, "rounds": None,
                        "tokens": {"source": UNMEASURED,
                                   "reason": "git history records no gateway usage for release slices"}},
            "provenance": {"source": "git-history", "ref": tag,
                           "recorded": time.strftime("%Y-%m-%d"),
                           "note": f"release {tag} on top of {prev}; check = test files the release added"},
        }
        if verify:
            outcome = _verify_entry(repo, entry)
            verified[tag] = outcome
            entry["outcome"] = {**entry["outcome"], **outcome}
        entry["id"] = content_id(entry)
        entries.append(entry)
    return {"schema_version": "2.0",
            "frozen": time.strftime("%Y-%m-%d"),
            "epsilon": EPSILON,
            "split_rule": f"heldout = releases at or after v{'.'.join(map(str, HOLDOUT_FROM))}; "
                          "tuning = earlier releases (fixed before any gate run)",
            "note": "Real landed releases of this repository; check = the test files each release "
                    "added. Rounds/tokens are unmeasured because git history did not record them. "
                    "New entries accumulate from task stores (agentkit/eval agate --harvest); the "
                    "count is whatever is real.",
            "entries": entries,
            "skipped": skipped,
            "verified": verified}


# ------------------------------------------------------------------ gate


def plan_pair(entry: dict, feature: str, *, on_config: str = "", off_config: str = "") -> dict:
    """One corpus entry, two arms. Pure: no repo, no model, no quota."""
    return {"entry": entry["id"], "split": entry["split"], "feature": feature,
            "baseline_ref": entry["baseline_ref"], "landed_ref": entry["landed_ref"],
            "check": list(entry["check"]), "goal": entry["brief"],
            "arms": {"off": {"feature": feature, "config": off_config},
                     "on": {"feature": feature, "config": on_config}}}


def _usage_total(usage) -> Optional[int]:
    """Measured prompt+completion via the WP5 reader; ``None`` when anything is unmeasured."""
    if not isinstance(usage, dict) or usage.get("source") != "gateway":
        return None
    total = usage_tokens(usage)
    return total


def evaluate(records: list, corpus: dict, *, feature: str = "", mode: str = "records",
             seed: int = BOOTSTRAP_SEED, resamples: int = BOOTSTRAP_RESAMPLES) -> dict:
    """Paired on/off report over the corpus. Pure and deterministic for fixed inputs.

    Gate rule is WP5's, unchanged: paired bootstrap of pass-rate(on) - pass-rate(off) over
    HELD-OUT entries only, 95% lower bound >= -EPSILON; and total measured tokens must be lower
    with the feature on. A pair with any unmeasured usage makes the token verdict ``unknown``,
    which cannot pass. Unpaired or skipped records are reported, never counted.
    """
    by_entry = {e["id"]: e for e in corpus["entries"]}
    index: dict = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        eid, arm = rec.get("entry"), rec.get("arm")
        if eid not in by_entry or arm not in ARMS:
            continue
        index.setdefault(eid, {})[arm] = rec
    rows, pairs = [], []
    for eid, e in by_entry.items():
        recs = index.get(eid, {})
        off, on = recs.get("off"), recs.get("on")
        usable = bool(off and on and not off.get("skipped") and not on.get("skipped")
                      and isinstance(off.get("pass"), bool) and isinstance(on.get("pass"), bool))
        row = {"entry": eid, "split": e["split"], "pair_usable": usable}
        if off:
            row["off"] = {"pass": off.get("pass"), "skipped": off.get("skipped")}
        if on:
            row["on"] = {"pass": on.get("pass"), "skipped": on.get("skipped")}
        if usable:
            row["delta"] = int(bool(on.get("pass"))) - int(bool(off.get("pass")))
            off_tok, on_tok = _usage_total(off.get("usage")), _usage_total(on.get("usage"))
            row["tokens"] = {"off": off_tok, "on": on_tok,
                             "delta": (on_tok - off_tok) if off_tok is not None and on_tok is not None
                             else None}
            if e["split"] == "heldout":
                pairs.append((eid, off, on))
        else:
            row["delta"] = None
        rows.append(row)
    report = {"corpus_sha256": _corpus_digest(corpus),
              "epsilon": EPSILON, "seed": seed, "resamples": resamples, "feature": feature,
              "mode": mode, "entries": rows,
              "counts": {"corpus": len(corpus["entries"]),
                         "heldout": sum(1 for e in corpus["entries"] if e["split"] == "heldout"),
                         "tuning": sum(1 for e in corpus["entries"] if e["split"] == "tuning"),
                         "paired": len(rows) and sum(1 for r in rows if r["pair_usable"]),
                         "heldout_paired": len(pairs)}}
    if not records:
        report["bootstrap"] = None
        report["gate"] = {"verdict": "dry", "reasons": [
            "dry run: no worker was dispatched, no measurement exists, no quota spent"]}
        return report
    if not pairs:
        report["bootstrap"] = None
        report["gate"] = {"verdict": "unknown",
                          "reasons": ["no usable held-out pair (both arms, not skipped)"]}
        return report
    boot = paired_bootstrap([int(bool(on.get("pass"))) for _e, _o, on in pairs],
                            [int(bool(off.get("pass"))) for _e, off, _on in pairs],
                            seed=seed, resamples=resamples)
    report["bootstrap"] = boot
    unmeasured = [eid for eid, off, on in pairs
                  if _usage_total(off.get("usage")) is None or _usage_total(on.get("usage")) is None]
    off_total = sum(_usage_total(off.get("usage")) or 0 for _e, off, _on in pairs
                    if _usage_total(off.get("usage")) is not None)
    on_total = sum(_usage_total(on.get("usage")) or 0 for _e, _o, on in pairs
                   if _usage_total(on.get("usage")) is not None)
    token = {"off": off_total, "on": on_total,
             "measured": not unmeasured, "unmeasured_entries": unmeasured, "better": None}
    reasons = []
    if boot["pass_rate_ok"]:
        reasons.append(f"pass-rate: 95% lower bound {boot['lower']:.4f} >= -epsilon ({-EPSILON})")
    else:
        reasons.append(f"pass-rate: 95% lower bound {boot['lower']:.4f} < -epsilon ({-EPSILON})")
    if unmeasured:
        reasons.append(f"tokens: unknown -- unmeasured usage on {len(unmeasured)} held-out pair(s)")
    elif on_total < off_total:
        token["better"] = True
        reasons.append(f"tokens: {on_total} < {off_total} (measured)")
    else:
        token["better"] = False
        reasons.append(f"tokens: {on_total} >= {off_total} (measured)")
    report["tokens"] = token
    passed = bool(boot["pass_rate_ok"]) and token["better"] is True
    report["gate"] = {"verdict": "pass" if passed else "fail", "reasons": reasons}
    return report


def _corpus_digest(corpus: dict) -> str:
    """The frozen file's hash when the corpus is that file, else a canonical hash of the dict."""
    try:
        frozen = json.loads(CORPUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        frozen = None
    if frozen is not None and frozen.get("entries") == corpus.get("entries"):
        return corpus_sha256()
    return hashlib.sha256(_canonical(corpus).encode("utf-8")).hexdigest()


def format_summary(report: dict) -> str:
    lines = [f"eval gate — corpus {str(report.get('corpus_sha256', ''))[:12]}  "
             f"mode {report.get('mode')}  feature {report.get('feature') or '(none)'}"]
    counts = report.get("counts") or {}
    lines.append(f"entries: {counts.get('corpus')} (heldout {counts.get('heldout')}, "
                 f"tuning {counts.get('tuning')}); paired {counts.get('paired')} "
                 f"(heldout {counts.get('heldout_paired')})")
    for row in report.get("entries") or []:
        delta = row.get("delta")
        mark = "=" if delta == 0 else ("+" if delta else "-") if isinstance(delta, int) else "?"
        lines.append(f"  {mark} {row['entry']} [{row['split']}] "
                     f"off={row.get('off', {}).get('pass')} on={row.get('on', {}).get('pass')}")
    boot = report.get("bootstrap")
    if boot:
        lines.append(f"bootstrap: on-off = {boot['point']:+.4f}, 95% lower {boot['lower']:+.4f} "
                     f"(epsilon {report['epsilon']})")
    gate = report.get("gate") or {}
    lines.append(f"gate: {str(gate.get('verdict', 'unknown')).upper()}")
    lines.extend(f"  {r}" for r in gate.get("reasons") or [])
    return "\n".join(lines)


# ------------------------------------------------------------------ real runs (explicit)

REAL_ARGS = ("backend", "model", "feature_on", "feature_off")


def _require_real_args(a) -> None:
    missing = [n for n in REAL_ARGS if not str(getattr(a, n.replace("-", "_"), "") or "").strip()]
    if missing:
        raise SystemExit("--real needs explicit " + ", ".join("--" + m.replace("_", "-") for m in missing)
                         + " (a real A/B spends quota; it is a manager decision, never a default)")


def _config_text(a, feature_cfg: str) -> str:
    from .c26_eval import _real_config
    base = Path(feature_cfg).read_text(encoding="utf-8") if feature_cfg else ""
    return _real_config(a.backend, a.model, base_url=a.base_url, model_id=a.model_id,
                        key_env=a.key_env, worker_config=base)


def run_real_pair(entry: dict, *, repo, workdir, backend: str, model: str,
                  on_config: str, off_config: str, feature: str, budget_minutes: float = 10,
                  timeout: float = 900) -> list:
    """Dispatch the same entry twice (feature off, then on). Explicit ``--real`` only."""
    from . import c26_eval as C
    from . import run as R
    shim = {"id": entry["id"], "split": entry["split"], "goal": entry["brief"],
            "checks": entry["check"], "base_ref": entry["baseline_ref"],
            "landed_ref": entry["landed_ref"]}
    records = []
    for arm, cfg_text in (("off", off_config), ("on", on_config)):
        dest = Path(workdir) / f"{entry['id']}-{arm}"
        try:
            prepared = C.prepare_entry_repo(repo, shim, dest)
        except C.Unavailable as e:
            records.append({"entry": entry["id"], "arm": arm, "skipped": str(e)[:300],
                            "pass": None,
                            "usage": {"source": UNMEASURED, "reason": "skipped"}})
            continue
        root = prepared["root"]
        (root / ".agentkit").mkdir(exist_ok=True)
        (root / ".agentkit" / "config.toml").write_text(cfg_text, encoding="utf-8")
        host = R.Host(root, {**os.environ, "PYTHONPATH": os.pathsep.join(
            p for p in (str(ROOT), os.environ.get("PYTHONPATH")) if p)})
        args = C.arm_args(shim, "A", backend=backend, model=model)
        args["allow_baseline_pass"] = True  # the acceptance file is overlaid, so see preflight
        cmd = C.create_command(args, goal=entry["brief"], checks=entry["check"],
                               usage_token=f"agate-{entry['id']}-{arm}",
                               budget_minutes=budget_minutes)
        t0 = time.monotonic()
        created = host(*cmd)
        if not created.get("ok"):
            records.append({"entry": entry["id"], "arm": arm, "pass": False,
                            "error": str(created.get("error"))[:300],
                            "usage": {"source": UNMEASURED, "reason": "task create failed"}})
            continue
        tid = (created.get("data") or {}).get("id")
        C._wait_done(host, tid, timeout)
        rec = C._finish_record(root, shim, arm, "real", tid, backend, model,
                               time.monotonic() - t0, entry["check"])
        rec["arm"] = arm  # the on/off arm, never WP5's A/B/C
        rec["feature"] = {"name": feature, "arm": arm}
        records.append(rec)
    return records


# ------------------------------------------------------------------ CLI


def _write(path, data) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="real-task eval corpus and paired on/off gate")
    ap.add_argument("--corpus", default=str(CORPUS), help="frozen corpus file")
    ap.add_argument("--repo", default=str(ROOT), help="repository to read (seed/harvest/real)")
    ap.add_argument("--seed", action="store_true", help="derive entries from release history")
    ap.add_argument("--up-to", default=None, help="seed only through this release tag (inclusive)")
    ap.add_argument("--no-verify", action="store_true", help="seed without running the tests at the tag")
    ap.add_argument("--harvest", action="store_true", help="read task stores into corpus entries")
    ap.add_argument("--backfill", action="store_true",
                    help="harvest historical terminal tasks in place (also needs_review with all "
                         "checks passing); idempotent, entries always tuning")
    ap.add_argument("--out", help="write the JSON report/corpus here")
    ap.add_argument("--dry", action="store_true", help="plan every pair; no worker, no quota (default)")
    ap.add_argument("--records", help="run records JSON from a previous real run")
    ap.add_argument("--feature", default="", help="feature name (recorded; on/off are the arms)")
    ap.add_argument("--real", action="store_true", help="run the A/B with a real model (spends quota)")
    ap.add_argument("--backend", default="", help="real run: worker backend")
    ap.add_argument("--model", default="", help="real run: model name in .agentkit/config.toml")
    ap.add_argument("--base-url", default="", help="real builtin run: OpenAI-compatible base URL")
    ap.add_argument("--model-id", default="", help="real builtin run: provider model id")
    ap.add_argument("--key-env", default="", help="real builtin run: env var holding the key")
    ap.add_argument("--feature-on", default="", help="real run: TOML snippet for the feature ON arm")
    ap.add_argument("--feature-off", default="", help="real run: TOML snippet for the feature OFF arm")
    ap.add_argument("--budget-minutes", type=float, default=10)
    ap.add_argument("--timeout", type=float, default=900)
    ap.add_argument("--seed-bootstrap", type=int, default=BOOTSTRAP_SEED)
    a = ap.parse_args(argv)

    if a.seed:
        data = seed_from_history(a.repo, verify=not a.no_verify, max_tag=a.up_to)
        out = a.out or str(CORPUS)
        data = validate_corpus(data)
        _write(out, data)
        tuning = sum(1 for e in data["entries"] if e["split"] == "tuning")
        heldout = len(data["entries"]) - tuning
        print(f"corpus seed: {len(data['entries'])} real entries (tuning {tuning}, heldout {heldout}); "
              f"skipped {len(data['skipped'])} releases with no added test; wrote {out}")
        return 0

    if a.harvest or a.backfill:
        got = harvest_task_store(a.repo, backfill=a.backfill)
        extra = {"harvested": time.strftime("%Y-%m-%d")} if a.backfill else {}
        target = a.out or a.corpus
        # Backfill defaults to writing in place; harvest needs --out (read-only over the corpus).
        write = bool(a.out) or a.backfill
        merged = merge_corpus(target, got["entries"], read_from=a.corpus, write=write, extra=extra)
        label = "backfill" if a.backfill else "harvest"
        print(f"{label}: {len(got['entries'])} real entries read from {got['read']} task records "
              f"({got['skipped']} skipped, read-only); {merged['added']} new; corpus now "
              f"{merged['total']} entries; wrote {target if write else '(stdout only)'}")
        return 0

    corpus = load_corpus(a.corpus)
    if a.records:
        records = json.loads(Path(a.records).read_text(encoding="utf-8"))
        records = records.get("records", records) if isinstance(records, dict) else records
        report = evaluate(records, corpus, feature=a.feature, mode="records",
                          seed=a.seed_bootstrap)
    elif a.real:
        _require_real_args(a)
        records = []
        for entry in corpus["entries"]:
            records += run_real_pair(entry, repo=a.repo, workdir=tempfile.mkdtemp(prefix="agate-"),
                                     backend=a.backend, model=a.model,
                                     on_config=_config_text(a, a.feature_on),
                                     off_config=_config_text(a, a.feature_off),
                                     feature=a.feature, budget_minutes=a.budget_minutes,
                                     timeout=a.timeout)
        report = evaluate(records, corpus, feature=a.feature, mode="real", seed=a.seed_bootstrap)
        report["records"] = records
    else:
        pairs = [plan_pair(e, a.feature) for e in corpus["entries"]]
        report = evaluate([], corpus, feature=a.feature, mode="dry", seed=a.seed_bootstrap)
        report["plan"] = pairs
        report["measurements"] = "none"
    if a.out:
        _write(a.out, report)
    print(format_summary(report))
    return 0 if report["gate"]["verdict"] in ("dry", "pass") else 1


if __name__ == "__main__":
    sys.exit(main())
