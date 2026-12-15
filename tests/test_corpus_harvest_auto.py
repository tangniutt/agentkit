# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Auto-harvest: acceptance feeds the real-task corpus through the one promote() seam.

An accepted/promoted task must land in ``eval/corpus_real.json`` as exactly one ``tuning``
entry (content-hash id), re-accepting must add nothing, the harvester must stay read-only over
the task store, and a harvest failure must be recorded and visible without blocking acceptance.
The manual ``--harvest`` CLI keeps working through the same merge code.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from agentkit import provenance
from eval import agate as A

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- fixtures


def _task_store(tmp_path, n=1):
    """An accepted, verified task record (the shape the harvester accepts)."""
    store = tmp_path / ".agentkit" / "tasks"
    for i in range(n):
        td = store / f"t{i}"
        td.mkdir(parents=True)
        (td / "task.json").write_text(json.dumps({
            "id": f"t{i}", "goal": "fix thing\nsecond line", "checks": ["tests/test_x.py"],
            "base": "abc123", "verdict": "pass", "rounds": 7, "status": "done", "accepted": True,
        }), encoding="utf-8")
        (td / "report.json").write_text(json.dumps({
            "verdict": "pass", "changed": ["M a.py"],
            "usage": {"source": "gateway", "prompt_tokens": 100, "completion_tokens": 50},
        }), encoding="utf-8")
    return tmp_path


def _corpus_file(root, entries=None):
    p = root / "eval" / "corpus_real.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"schema_version": "2.0", "epsilon": A.EPSILON,
                             "entries": list(entries or [])}), encoding="utf-8")
    return p


def _entries(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))["entries"]


def _events(root):
    logs = root / ".agentkit" / "logs"
    if not logs.is_dir():
        return ""
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(logs.glob("*.jsonl")))


# ---------------------------------------------------------------- the seam


def test_accepted_task_produces_exactly_one_tuning_entry(tmp_path):
    root = _task_store(tmp_path)
    corpus = _corpus_file(root)
    before = A._tree_snapshot(root / ".agentkit" / "tasks")

    provenance.promote(root, "t0")

    assert A._tree_snapshot(root / ".agentkit" / "tasks") == before, \
        "auto-harvest must stay read-only over the task store"
    entries = _entries(corpus)
    assert len(entries) == 1, entries
    entry = entries[0]
    assert entry["split"] == "tuning"  # never heldout without a recorded split decision
    assert entry["id"] == A.content_id(entry)
    assert entry["provenance"]["refs"] == ["t0"]
    assert "corpus_harvest" in _events(root), "the harvest must be visible in the event log"


def test_reaccept_and_reharvest_add_nothing(tmp_path):
    root = _task_store(tmp_path)
    corpus = _corpus_file(root)

    provenance.promote(root, "t0")
    provenance.promote(root, "t0")          # idempotent promote + re-harvest
    assert A.auto_harvest(root)["added"] == 0                # same merge path, same content id
    assert A.main(["--harvest", "--repo", str(root), "--corpus", str(corpus)]) == 0

    assert len(_entries(corpus)) == 1


def test_new_entries_are_never_heldout(tmp_path):
    root = _task_store(tmp_path)
    corpus = _corpus_file(root)
    incoming = A.harvest_task_store(root)["entries"]
    assert incoming and all(e["split"] == "tuning" for e in incoming)

    # even a caller that asks for heldout gets tuning: a split is a recorded decision
    for e in incoming:
        e["split"] = "heldout"
    A.merge_corpus(corpus, incoming)
    assert [e["split"] for e in _entries(corpus)] == ["tuning"]


# ---------------------------------------------------------------- read-only / failure


def test_harvest_that_writes_the_task_store_fails(tmp_path):
    root = _task_store(tmp_path)
    _corpus_file(root)
    real = A._task_to_entry

    def writing(task, report, **kw):
        (root / ".agentkit" / "tasks" / task["id"] / "harvested.json").write_text("{}")
        return real(task, report, **kw)

    A._task_to_entry = writing
    try:
        with pytest.raises(A.CorpusError, match="changed the task store"):
            A.auto_harvest(root)
        # and through the acceptance seam: no raise, but recorded and visible
        provenance.promote(root, "t0")
    finally:
        A._task_to_entry = real
    assert "corpus_harvest" in _events(root)
    assert "changed the task store" in _events(root)


def test_acceptance_survives_harvest_failure_and_it_is_recorded(tmp_path):
    root = _task_store(tmp_path)
    corpus = _corpus_file(root)
    real = A.auto_harvest
    A.auto_harvest = lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom-harvest"))
    try:
        assert provenance.promote(root, "t0") == []  # no provenance records: still returns
    finally:
        A.auto_harvest = real
    assert _entries(corpus) == []                 # nothing written, acceptance not rolled back
    text = _events(root)
    assert "corpus_harvest" in text and "ok" in text
    assert "boom-harvest" in text


def test_bare_number_tokens_never_enter_the_corpus(tmp_path):
    root = _task_store(tmp_path)
    corpus = _corpus_file(root)
    incoming = A.harvest_task_store(root)["entries"]
    incoming[0]["outcome"]["tokens"] = 123        # an estimate written as a measurement
    before = corpus.read_bytes()
    with pytest.raises(A.CorpusError, match="bare number"):
        A.merge_corpus(corpus, incoming)
    assert corpus.read_bytes() == before


# ---------------------------------------------------------------- one merge seam


def test_manual_cli_uses_the_same_merge_seam(tmp_path, monkeypatch):
    root = _task_store(tmp_path)
    corpus = _corpus_file(root)
    calls = []
    real = A.merge_corpus

    def spy(path, incoming, **kw):
        calls.append(str(path))
        return real(path, incoming, **kw)

    monkeypatch.setattr(A, "merge_corpus", spy)
    A.auto_harvest(root)
    assert A.main(["--harvest", "--repo", str(root), "--corpus", str(corpus), "--out", str(corpus)]) == 0
    assert len(calls) == 2, calls


def _functions_assigning_tuning(paths):
    """Every function in the repo whose body assigns a new entry's split to tuning."""
    found = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        lines = path.read_text(encoding="utf-8").splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = "\n".join(lines[node.lineno - 1:node.end_lineno or node.lineno])
            if '"split"] = "tuning"' in body or "'split'] = 'tuning'" in body:
                found.append(f"{path.relative_to(ROOT)}:{node.name}")
    return found


def test_no_second_merge_implementation_outside_the_seam():
    paths = sorted((ROOT / "agentkit").rglob("*.py")) + sorted((ROOT / "eval").rglob("*.py"))
    found = _functions_assigning_tuning(paths)
    assert found == ["eval/agate.py:merge_corpus"], (
        "exactly one merge implementation (eval.agate.merge_corpus) may assign the split; "
        f"others found: {found}")
