"""Corpus quality report for the eval corpus.

Measures what the corpus actually contains so a dedup/backfill decision is evidence-based
rather than guessed: totals, exact and near-duplicate briefs, verdict distribution, brief
length stats, the share of release-landing and check-phrasing briefs, and the date range.

Read-only over the corpus. JSON out, so the numbers can be recorded and diffed.

    python eval/corpus_quality.py [eval/corpus_real.json]
"""
import json
import re
import sys
from pathlib import Path

NEAR_DUP_THRESHOLD = 0.8
BRIEF_TRUNCATE = 400
DEDUP_SHARE_THRESHOLD = 0.10

_LANDING_RE = re.compile(r"^\s*land\s+v?\d+\.\d+", re.I)
_CHECK_RE = re.compile(
    r"acceptance tests? must pass|must pass at the tag|the test files? each release|"
    r"pytest\s+\S+",
    re.I,
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> set:
    return set(_TOKEN_RE.findall(text.lower()))


def jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def _brief(entry: dict) -> str:
    value = entry.get("brief")
    return value if isinstance(value, str) else ""


def _verdict(entry: dict):
    outcome = entry.get("outcome") or {}
    return outcome.get("verdict")


def analyze(path) -> dict:
    """Read ``path`` and return the quality report. The file is never written."""
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data.get("entries") or []
    total = len(entries)

    # --- duplicates -------------------------------------------------------
    by_brief = {}
    for idx, entry in enumerate(entries):
        by_brief.setdefault(_brief(entry), []).append(idx)

    exact_groups = [g for g in by_brief.values() if len(g) > 1]
    exact_pairs = sum(len(g) * (len(g) - 1) // 2 for g in exact_groups)

    token_sets = [_tokens(_brief(e)) for e in entries]
    near_pairs = []
    for i in range(total):
        for j in range(i + 1, total):
            if _brief(entries[i]) == _brief(entries[j]):
                continue  # exact pairs are counted separately
            score = jaccard(token_sets[i], token_sets[j])
            if score >= NEAR_DUP_THRESHOLD:
                near_pairs.append({
                    "a": entries[i].get("id"),
                    "b": entries[j].get("id"),
                    "jaccard": round(score, 4),
                })

    # Redundant copies: union-find over exact + near pairs, each cluster loses one keeper.
    parent = list(range(total))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for group in exact_groups:
        for other in group[1:]:
            union(group[0], other)
    ids = {e.get("id"): i for i, e in enumerate(entries)}
    for pair in near_pairs:
        a, b = ids.get(pair["a"]), ids.get(pair["b"])
        if a is not None and b is not None:
            union(a, b)

    clusters = {}
    for i in range(total):
        clusters.setdefault(find(i), []).append(i)
    duplicate_entries = sum(len(c) for c in clusters.values() if len(c) > 1)
    redundant_entries = sum(len(c) - 1 for c in clusters.values() if len(c) > 1)
    dedup_share = (redundant_entries / total) if total else 0.0

    # --- verdicts ---------------------------------------------------------
    verdicts = {}
    for entry in entries:
        key = _verdict(entry) or "<missing>"
        verdicts[key] = verdicts.get(key, 0) + 1

    # --- brief lengths ----------------------------------------------------
    lengths = sorted(len(_brief(e)) for e in entries)
    if lengths:
        n = len(lengths)
        length_stats = {
            "min": lengths[0],
            "max": lengths[-1],
            "mean": round(sum(lengths) / n, 2),
            "median": round((lengths[(n - 1) // 2] + lengths[n // 2]) / 2, 2),
            "truncated_400": sum(1 for v in lengths if v >= BRIEF_TRUNCATE),
            "over_400_share": round(sum(1 for v in lengths if v >= BRIEF_TRUNCATE) / n, 4),
        }
    else:
        length_stats = {"min": None, "max": None, "mean": None, "median": None,
                        "truncated_400": 0, "over_400_share": 0.0}

    # --- phrasing shares --------------------------------------------------
    landing = sum(1 for e in entries if _LANDING_RE.match(_brief(e)))
    check = sum(1 for e in entries if _CHECK_RE.search(_brief(e)))

    # --- date range -------------------------------------------------------
    dated = []
    for entry in entries:
        recorded = (entry.get("provenance") or {}).get("recorded")
        if isinstance(recorded, str) and recorded:
            dated.append((recorded, entry.get("id")))
    dated.sort()
    oldest = {"id": dated[0][1], "recorded": dated[0][0]} if dated else None
    newest = {"id": dated[-1][1], "recorded": dated[-1][0]} if dated else None

    return {
        "corpus": str(path),
        "total": total,
        "duplicates": {
            "exact_pairs": exact_pairs,
            "exact_groups": len(exact_groups),
            "near_pairs": near_pairs,
            "duplicate_entries": duplicate_entries,
            "redundant_entries": redundant_entries,
            "dedup_share": round(dedup_share, 4),
            "dedup_warranted": dedup_share > DEDUP_SHARE_THRESHOLD,
            "near_threshold": NEAR_DUP_THRESHOLD,
        },
        "verdicts": verdicts,
        "brief_length": length_stats,
        "release_landing": {
            "count": landing,
            "share": round(landing / total, 4) if total else 0.0,
        },
        "check_phrasing": {
            "count": check,
            "share": round(check / total, 4) if total else 0.0,
        },
        "oldest": oldest,
        "newest": newest,
    }


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    path = Path(argv[0]) if argv else Path(__file__).resolve().parent / "corpus_real.json"
    try:
        report = analyze(path)
    except (OSError, ValueError) as exc:
        print(f"corpus_quality: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
