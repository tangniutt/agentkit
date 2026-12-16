"""Corpus quality report: measures what the eval corpus actually contains.

Fails on pristine 0.3.33 (``eval/corpus_quality.py`` absent). Synthetic corpora only;
the real corpus is read, never written.
"""
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "eval" / "corpus_quality.py"

sys.path.insert(0, str(REPO / "eval"))
import corpus_quality as cq  # noqa: E402


def _entry(brief, verdict="pass", recorded="2026-12-01", check=None, ident=None):
    return {
        "id": ident or f"ec_{abs(hash(brief)):016x}",
        "brief": brief,
        "check": check or ["pytest tests/test_x.py -q"],
        "outcome": {"state": "landed", "verdict": verdict},
        "provenance": {"recorded": recorded},
    }


def _write(tmp_path, entries):
    p = tmp_path / "corpus.json"
    p.write_text(json.dumps({"schema_version": "2.0", "entries": entries}), encoding="utf-8")
    return p


def _run(tmp_path, entries):
    return cq.analyze(_write(tmp_path, entries))


def test_total_and_read_only(tmp_path):
    path = _write(tmp_path, [_entry("a" * 10, ident="e1"), _entry("b" * 10, ident="e2")])
    before = path.read_bytes()
    report = cq.analyze(path)
    assert report["total"] == 2
    assert before == path.read_bytes(), "report must not write the corpus"


def test_exact_duplicate_briefs(tmp_path):
    same = "Land v0.3.1: the release's acceptance tests must pass at the tag."
    report = _run(tmp_path, [_entry(same, ident="e1"), _entry(same, ident="e2"),
                             _entry("A genuinely different brief about anchors.", ident="e3")])
    assert report["duplicates"]["exact_pairs"] == 1
    assert report["duplicates"]["exact_pairs"] >= 1
    assert report["duplicates"]["duplicate_entries"] == 2


def test_near_duplicate_jaccard_threshold(tmp_path):
    a = "Fix the recall noise demotion by brief frequency in the packer today"
    b = "Fix the recall noise demotion by brief frequency in the packer tonight"
    # 10 shared tokens of 11 -> Jaccard 10/12 = 0.83, above the 0.8 threshold
    c = "Something completely unrelated about the codex backend and its timeouts"
    report = _run(tmp_path, [_entry(a, ident="e1"), _entry(b, ident="e2"),
                             _entry(c, ident="e3")])
    pairs = report["duplicates"]["near_pairs"]
    assert len(pairs) == 1
    assert {pairs[0]["a"], pairs[0]["b"]} == {"e1", "e2"}
    assert pairs[0]["jaccard"] >= 0.8


def test_dissimilar_briefs_not_near_duplicates(tmp_path):
    report = _run(tmp_path, [
        _entry("Anchor recall arm contributes nothing; diagnose and fix it now", ident="e1"),
        _entry("Land v0.3.2: the release's acceptance tests must pass at the tag.", ident="e2"),
    ])
    assert report["duplicates"]["near_pairs"] == []


def test_verdict_distribution(tmp_path):
    report = _run(tmp_path, [
        _entry("one brief about alpha testing", verdict="pass", ident="e1"),
        _entry("two brief about beta testing", verdict="pass", ident="e2"),
        _entry("three brief about gamma testing", verdict="needs_review", ident="e3"),
        _entry("four brief about delta testing", verdict=None, ident="e4"),
    ])
    assert report["verdicts"]["pass"] == 2
    assert report["verdicts"]["needs_review"] == 1
    assert report["verdicts"]["<missing>"] == 1


def test_brief_length_stats(tmp_path):
    briefs = ["x" * 10, "y" * 20, "z" * 30, "w" * 40]
    report = _run(tmp_path, [_entry(b, ident=f"e{i}") for i, b in enumerate(briefs)])
    lengths = report["brief_length"]
    assert lengths["min"] == 10
    assert lengths["max"] == 40
    assert lengths["mean"] == 25.0
    assert lengths["median"] == 25.0
    assert lengths["truncated_400"] == 0
    assert lengths["over_400_share"] == 0.0


def test_release_landing_and_check_phrasing_share(tmp_path):
    report = _run(tmp_path, [
        _entry("Land v0.3.1: the release's acceptance tests must pass at the tag.", ident="e1"),
        _entry("Land v0.3.2: shipped a memory floor for the packer zone.", ident="e2"),
        _entry("Slice: anchor recall arm contributes nothing — diagnose", ident="e3"),
        _entry("Three unrelated words here", ident="e4"),
    ])
    assert report["release_landing"]["count"] == 2
    assert report["release_landing"]["share"] == 0.5
    assert report["check_phrasing"]["count"] >= 1
    assert report["check_phrasing"]["share"] == report["check_phrasing"]["count"] / 4


def test_oldest_newest(tmp_path):
    report = _run(tmp_path, [
        _entry("brief one about something", recorded="2026-12-05", ident="e1"),
        _entry("brief two about something", recorded="2026-11-30", ident="e2"),
        _entry("brief three about something", recorded="2026-12-10", ident="e3"),
    ])
    assert report["oldest"] == {"id": "e2", "recorded": "2026-11-30"}
    assert report["newest"] == {"id": "e3", "recorded": "2026-12-10"}


def test_empty_corpus(tmp_path):
    report = _run(tmp_path, [])
    assert report["total"] == 0
    assert report["duplicates"]["exact_pairs"] == 0
    assert report["brief_length"]["min"] is None


def test_dedup_verdict_uses_10_percent_rule(tmp_path):
    dup = "Land v0.3.1: the release's acceptance tests must pass at the tag."
    low = _run(tmp_path, [_entry(dup, ident="e1"), _entry(dup, ident="e2")] + [
        _entry(f"unique brief number {i} about distinct work", ident=f"u{i}") for i in range(9)])
    assert low["duplicates"]["dedup_warranted"] is False
    high = _run(tmp_path, [_entry(dup, ident=f"d{i}") for i in range(5)] + [
        _entry(f"unique brief number {i} about distinct work", ident=f"u{i}") for i in range(5)])
    assert high["duplicates"]["dedup_share"] > 0.10
    assert high["duplicates"]["dedup_warranted"] is True


def test_cli_prints_json(tmp_path):
    path = _write(tmp_path, [_entry("a brief that is long enough to count", ident="e1")])
    r = subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["total"] == 1


def test_real_corpus_runs(tmp_path):
    real = REPO / "eval" / "corpus_real.json"
    if not real.exists():
        return
    before = real.read_bytes()
    report = cq.analyze(real)
    assert report["total"] > 0
    assert before == real.read_bytes()
