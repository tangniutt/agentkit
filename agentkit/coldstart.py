# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 addendum 2: cold-start memory proposals mined from git history.

``agentkit memory curate --from-git`` reads the repository's history with plain git commands and
writes a PROPOSAL file through the curator channel (``.agentkit/curator/proposals/``). It never writes
memory entries: the manager reviews the file and applies it with ``memory curate --apply FILE``.

Everything here is deterministic counting - no model call. Each proposed entry states its evidence
(counts and sample commit ids) so the reviewer can check it in seconds. Candidates:

- commit-message conventions (type prefixes, sign-off, merge style)
- files that change together (co-change pairs: "when A changes, B changes too")
- the most frequently changed files (hotspots) and the files most touched by fixes/reverts
- the project's test command, from its build files
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from itertools import combinations
from pathlib import Path

from .core import AKError, Ctx

_CONV_RE = re.compile(r"^([a-z][a-z0-9-]{1,15})(\([^)]{1,40}\))?!?:\s")
_FIX_RE = re.compile(r"\b(fix|fixes|fixed|bug|regression|hotfix|revert|broke|broken)\b|修复|回滚", re.I)
_NOISE = ("CHANGELOG", "package-lock.json", "yarn.lock", "poetry.lock", "uv.lock", "Cargo.lock", "go.sum")
MAX_FILES_PER_COMMIT = 30      # larger commits (mass renames, vendoring) say nothing about co-change


def _git(root: Path, *args) -> str:
    try:
        p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60,
                           encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as e:
        raise AKError("git history unreadable", str(e)[:200], "git log -1", code="AK-MEMORY")
    if p.returncode != 0:
        raise AKError("git history unreadable", (p.stderr or p.stdout).strip()[:200] or "git failed",
                      "git log -1", code="AK-TASK-NOGIT")
    return p.stdout


def read_history(root: Path, limit: int = 500) -> list:
    """[{sha, subject, body, merge, files[]}] newest first."""
    sep, end = "\x1f", "\x1e"
    out = _git(root, "log", f"-n{int(limit)}", "--no-color",
               f"--format={end}%h{sep}%p{sep}%s{sep}%b{sep}", "--name-only")
    commits = []
    for chunk in out.split(end):
        if not chunk.strip():
            continue
        parts = chunk.split(sep)
        if len(parts) < 5:
            continue
        sha, parents, subject, body, rest = parts[0].strip(), parts[1].split(), parts[2], parts[3], parts[4]
        files = [f.strip() for f in rest.splitlines() if f.strip()]
        commits.append({"sha": sha, "subject": subject.strip(), "body": body, "merge": len(parents) > 1,
                        "files": files})
    return commits


def _samples(shas: list, n: int = 3) -> str:
    return ", ".join(shas[:n])


def _conventions(commits: list) -> list:
    out = []
    plain = [c for c in commits if not c["merge"]]
    if len(plain) >= 5:
        types = Counter()
        shas: dict = {}
        for c in plain:
            m = _CONV_RE.match(c["subject"])
            if m:
                types[m.group(1)] += 1
                shas.setdefault(m.group(1), []).append(c["sha"])
        n = sum(types.values())
        if n >= 3 and n / len(plain) >= 0.3:
            top = ", ".join(f"{t} ({k})" for t, k in types.most_common(6))
            first = types.most_common(1)[0][0]
            out.append({
                "id": "git-commit-prefixes", "category": "conventions",
                "title": "Commit subjects use 'type: summary' prefixes",
                "body": f"{n} of {len(plain)} recent commits start with a lowercase type prefix. Most used: {top}.\n"
                        f"Follow the same style, e.g. '{first}: <what changed>'.",
                "reason": f"git history: {n}/{len(plain)} commits; e.g. {_samples(shas[first])}",
            })
        signed = [c["sha"] for c in plain if "Signed-off-by:" in c["body"]]
        if len(signed) >= 3 and len(signed) / len(plain) >= 0.6:
            out.append({
                "id": "git-signoff", "category": "conventions",
                "title": "Commits are signed off (DCO)",
                "body": f"{len(signed)} of {len(plain)} recent commits carry a Signed-off-by trailer. "
                        "Commit with `git commit -s`.",
                "reason": f"git history: {len(signed)}/{len(plain)}; e.g. {_samples(signed)}",
            })
    merges = [c["sha"] for c in commits if c["merge"]]
    if len(merges) >= 3:
        out.append({
            "id": "git-merge-style", "category": "conventions",
            "title": "Changes land on the main line as merge commits",
            "body": f"{len(merges)} of {len(commits)} recent commits are merges (no fast-forward). "
                    "Integrate branches with `git merge --no-ff`.",
            "reason": f"git history: {len(merges)} merges; e.g. {_samples(merges)}",
        })
    return out


def _relevant(files: list) -> list:
    return [f for f in files if not any(n in f for n in _NOISE)]


def _cochange(commits: list, min_pair: int = 3, min_ratio: float = 0.6, top: int = 8) -> list:
    single = Counter()
    pairs = Counter()
    shas: dict = {}
    for c in commits:
        if c["merge"]:
            continue
        files = sorted(set(_relevant(c["files"])))
        if not files or len(files) > MAX_FILES_PER_COMMIT:
            continue
        single.update(files)
        for a, b in combinations(files, 2):
            pairs[(a, b)] += 1
            shas.setdefault((a, b), []).append(c["sha"])
    rules = []
    for (a, b), k in pairs.items():
        if k < min_pair:
            continue
        for x, y in ((a, b), (b, a)):
            ratio = k / single[x]
            if ratio >= min_ratio and single[x] >= min_pair:
                rules.append((ratio, k, x, y, shas[(a, b)]))
    rules.sort(key=lambda r: (-r[0], -r[1], r[2]))
    seen, lines, ev = set(), [], []
    for ratio, k, x, y, s in rules:
        if (x, y) in seen or len(lines) >= top:
            continue
        seen.add((x, y))
        lines.append(f"- when {x} changes, {y} changed too in {k} of {single[x]} commits")
        ev.append(s[0])
    if not lines:
        return []
    return [{
        "id": "git-cochange", "category": "conventions",
        "title": "Files that change together",
        "body": "Seen together in git history (check the partner file when you edit one):\n" + "\n".join(lines),
        "reason": f"git history co-change counts; e.g. {_samples(ev)}",
    }]


def _hotspots(commits: list, top: int = 8) -> list:
    out = []
    counts = Counter(f for c in commits if not c["merge"] and len(c["files"]) <= MAX_FILES_PER_COMMIT
                     for f in set(_relevant(c["files"])))
    if counts:
        lines = [f"- {f} ({k} commits)" for f, k in counts.most_common(top) if k >= 2]
        if lines:
            out.append({
                "id": "git-hotspots", "category": "project-info",
                "title": "Most frequently changed files",
                "body": "Where most recent work happened:\n" + "\n".join(lines),
                "reason": f"git history: change counts over {len(commits)} commits",
            })
    fixes = [c for c in commits if not c["merge"] and _FIX_RE.search(c["subject"])]
    fx = Counter(f for c in fixes if len(c["files"]) <= MAX_FILES_PER_COMMIT for f in set(_relevant(c["files"])))
    lines = [f"- {f} ({k} fix/revert commits)" for f, k in fx.most_common(top) if k >= 2]
    if lines:
        out.append({
            "id": "git-fix-prone", "category": "lessons",
            "title": "Files most often touched by fixes",
            "body": "Fix and revert commits concentrate here; read the history (git log -p FILE) before "
                    "changing them:\n" + "\n".join(lines),
            "reason": f"git history: {len(fixes)} fix/revert commits; e.g. {_samples([c['sha'] for c in fixes])}",
        })
    return out


def _test_command(root: Path) -> list:
    found = []
    pp = root / "pyproject.toml"
    if pp.exists():
        text = pp.read_text(encoding="utf-8", errors="replace")
        if "pytest" in text:
            found.append(("python -m pytest -q", "pyproject.toml mentions pytest"))
    pj = root / "package.json"
    if pj.exists():
        try:
            test = (json.loads(pj.read_text(encoding="utf-8")).get("scripts") or {}).get("test")
        except (ValueError, OSError):
            test = None
        if test and "no test specified" not in test:
            found.append(("npm test", f"package.json scripts.test = {test[:60]}"))
    if (root / "Cargo.toml").exists():
        found.append(("cargo test", "Cargo.toml"))
    if (root / "go.mod").exists():
        found.append(("go test ./...", "go.mod"))
    mk = root / "Makefile"
    if mk.exists() and re.search(r"^test:", mk.read_text(encoding="utf-8", errors="replace"), re.M):
        found.append(("make test", "Makefile has a test target"))
    if not found:
        return []
    body = "\n".join(f"- `{cmd}` ({why})" for cmd, why in found)
    return [{
        "id": "git-test-command", "category": "project-info",
        "title": "Test command",
        "body": "Run the tests with:\n" + body,
        "reason": "build files at the repository root",
    }]


def candidates(root: Path, limit: int = 500) -> tuple:
    commits = read_history(root, limit)
    acts = _conventions(commits) + _cochange(commits) + _hotspots(commits) + _test_command(root)
    return commits, acts


def propose_from_git(ctx: Ctx, limit: int = 500) -> dict:
    """Write a curator proposal of cold-start memory entries; never writes memory itself."""
    from . import curator, memory

    commits, acts = candidates(ctx.root, limit)
    doc_in = {"actions": [{"op": "add", "evidence": "single", **a} for a in acts],
              "notes": f"cold start from git history ({len(commits)} commits); review, then apply"}
    entries = [curator._entry_brief(ctx, m) for m in memory.load_all(ctx)]
    norm = curator._validate(entries, doc_in, skill_names=set())
    doc = {
        "created_at": curator._utc_now(), "task": None, "model": None, "source": "git-history",
        "commits_read": len(commits),
        "actions": [curator._redact_action(a) for a in norm["actions"]],
        "invalid": [{"why": curator._clip(i["why"], 300), "action": curator._redact_obj(i["action"])}
                    for i in norm["invalid"]],
        "observations": [], "skill_suggestions": [], "notes": norm["notes"],
    }
    path = curator._proposal_path(ctx, "git")
    from .core import atomic_write

    atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"))
    return {"proposal": ctx.rel(path), "source": "git-history", "commits_read": len(commits),
            "actions": len(norm["actions"]), "invalid": len(norm["invalid"]),
            "titles": [a["title"] for a in norm["actions"]], "requires_apply": True,
            "next": f"agentkit memory curate --apply {ctx.rel(path)}"}

