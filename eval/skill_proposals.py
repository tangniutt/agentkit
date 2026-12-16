"""Offline miner for candidate skill auto-proposals.

Reads task briefs (eval corpus and/or task records), clusters them by shared
normalized tokens, and emits *candidates* for a human/curator to judge. It is
propose-only: it never writes into a skills directory, never creates a skill,
and never touches the curator's proposal state.

Usage::

    python eval/skill_proposals.py eval/corpus_real.json [--min-support 3]

The JSON is printed to stdout. Clustering is deliberately simple: each brief
becomes a set of distinctive lowercase tokens (boilerplate and stopwords
removed), and briefs are greedily grouped when they share at least two tokens
and at least half of the smaller set. A cluster becomes a candidate at
``min_support`` distinct briefs.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

MIN_SUPPORT = 3
MAX_TITLE_TOKENS = 5

# Words that describe the worker envelope or markup, not the task shape.
_BOILERPLATE = frozenset(
    """
    first edit within tool calls hard rules rule slice brief briefs goal
    must read mounted supervisor binding task tasks note notes context
    do not dont only run full test suite pytest check checks command
    acceptance allowed paths write writes written changes change new
    add adds update updates fix fixes create creates make makes implement
    implements refactor refactors use uses using keep keeps ensure
    please with without into from this that these those then than
    the and for are was were will can should would could have has had
    all any each every some more most other another such also just
    5 0 1 2 3 4 6 7 8 9
    """.split()
)

# Sentence/heading fragments that carry no shape (stripped before tokenizing).
_BOILERPLATE_PATTERNS = [
    re.compile(r"FIRST EDIT within \d+ tool calls\.?", re.I),
    re.compile(r"(HARD RULES|Constraints|Check|Goal|Context)\s*:?", re.I),
]

_STOPWORDS = frozenset(
    """
    a an and are as at be been being but by can could did do does for from
    had has have if in into is it its may might must no not of on or our
    should so than that the their them then there these they this those to
    under up use was we were what when where which while who will with would
    you your via per each any all some more most such other another only
    """.split()
)


def _normalize(text: str) -> set[str]:
    """Lowercase content tokens, dropping markup, paths, numbers, boilerplate."""
    for pat in _BOILERPLATE_PATTERNS:
        text = pat.sub(" ", text)
    text = text.lower()
    # Drop paths / file names / node ids / urls; they are not shapes.
    text = re.sub(r"\S*[/@][^\s]*", " ", text)
    text = re.sub(r"\S*\.\S*", " ", text)
    tokens = []
    for tok in re.findall(r"[a-z][a-z_\-]{2,}", text):
        tok = tok.strip("-_")
        if not tok or tok in _STOPWORDS or tok in _BOILERPLATE:
            continue
        tokens.append(tok)
    return set(tokens)


def _brief_of(entry: dict) -> str:
    for key in ("brief", "goal", "title", "prompt"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _id_of(entry: dict, index: int) -> str:
    for key in ("id", "task_id", "tid", "ref"):
        val = entry.get(key)
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val)
    return f"#{index}"


def _split_skills(existing_skills) -> list[set[str]]:
    out = []
    for name in existing_skills or []:
        parts = {p for p in re.split(r"[^a-z0-9]+", str(name).lower()) if p}
        if parts:
            out.append(parts)
    return out


def _cluster(token_sets: list[set[str]]) -> list[list[int]]:
    """Greedy single-link-ish clustering on token overlap."""
    clusters: list[tuple[set[str], list[int]]] = []
    for idx, tokens in enumerate(token_sets):
        if not tokens:
            clusters.append((set(), [idx]))
            continue
        best = None
        for ci, (core, members) in enumerate(clusters):
            shared = core & tokens
            if not shared:
                continue
            if len(shared) < 2:
                continue
            if len(shared) < 0.5 * min(len(core), len(tokens)):
                continue
            if best is None or len(shared) > best[0]:
                best = (len(shared), ci)
        if best is not None:
            ci = best[1]
            core, members = clusters[ci]
            clusters[ci] = (core & tokens, members + [idx])
        else:
            clusters.append((tokens, [idx]))
    return [members for _core, members in clusters]


def mine_proposals(
    entries: list[dict],
    min_support: int = MIN_SUPPORT,
    existing_skills: list[str] | None = None,
) -> list[dict]:
    """Return candidate skill proposals mined from *entries*, most supported first."""
    token_sets = [_normalize(_brief_of(e)) for e in entries]
    ids = [_id_of(e, i) for i, e in enumerate(entries)]
    skills = _split_skills(existing_skills)
    proposals = []
    for members in _cluster(token_sets):
        if len(members) < min_support:
            continue
        common = set.intersection(*(token_sets[m] for m in members))
        # Rank the common tokens by how often they occur inside the cluster.
        freq: dict[str, int] = {}
        for m in members:
            for tok in token_sets[m]:
                freq[tok] = freq.get(tok, 0) + 1
        title_tokens = sorted(
            common or token_sets[members[0]],
            key=lambda t: (-freq.get(t, 0), t),
        )[:MAX_TITLE_TOKENS]
        if not title_tokens:
            continue
        overlap = sorted(
            name
            for name, parts in zip(existing_skills or [], skills)
            if title_tokens and (parts & set(title_tokens))
        )
        proposals.append(
            {
                "title": " ".join(title_tokens),
                "tokens": sorted(common),
                "support": len(members),
                "example_brief_ids": [ids[m] for m in members],
                "existing_skill_overlap": overlap,
            }
        )
    proposals.sort(key=lambda p: (-p["support"], p["title"]))
    return proposals


def load_entries(path: Path) -> list[dict]:
    """Load entries from a corpus JSON ({"entries": [...]}) or JSONL records."""
    text = path.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            return list(data.get("entries") or data.get("records") or [])
        if isinstance(data, list):
            return data
    # JSONL fallback: one record per line.
    entries = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            entries.append(rec)
    return entries


def existing_skill_names() -> list[str]:
    """Skill directory names, read-only. Empty list when the zone is absent."""
    skills_dir = Path(__file__).resolve().parents[1] / "agentkit" / "skills"
    if not skills_dir.is_dir():
        return []
    return sorted(p.name for p in skills_dir.iterdir() if p.is_dir() and not p.name.startswith("."))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("paths", nargs="+", type=Path, help="corpus JSON / JSONL task records")
    ap.add_argument("--min-support", type=int, default=MIN_SUPPORT)
    ap.add_argument("--existing-skills", nargs="*", default=None,
                    help="override the skill names used for overlap reporting")
    args = ap.parse_args(argv)
    entries: list[dict] = []
    for path in args.paths:
        entries.extend(load_entries(path))
    skills = args.existing_skills if args.existing_skills is not None else existing_skill_names()
    proposals = mine_proposals(entries, min_support=args.min_support, existing_skills=skills)
    json.dump(
        {
            "propose_only": True,
            "entries_scanned": len(entries),
            "min_support": args.min_support,
            "candidates": proposals,
        },
        sys.stdout,
        indent=1,
    )
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
