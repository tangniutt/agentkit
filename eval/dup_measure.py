# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural step 4: the context-dup measure -- how much of a pack is repetition?

Three scenarios reproduce the three shapes a worker prompt takes in real use:

* ``fresh`` -- first dispatch: AGENTS.md, pinned decisions, memory, plus machine-maintained
  memory entries (outcome / model-stats / task-failures) that land in the "other entries" index;
* ``retry`` -- a resumed task: the same brief plus the retry snapshot in the resume zone, whose
  status / outcome / file list restate what the resume pack already says;
* ``group_child`` -- a subtask: an evidence/scratchpad pack is merged into the resume zone while
  the parent handover repeats the same claims.

Measures per scenario (all script, no model):

* ``tokens`` -- total rendered tokens (brief + resume), the pack cost;
* ``index_noise`` -- tokens in the memory index that come from auto-maintained entries, and
  their share of the whole pack;
* ``dup_exact`` -- share of rendered *lines* that occur more than once verbatim;
* ``dup_shingle`` -- share of 5-word shingles of the rendered text that are repeated (near-dup
  brought by reworded copies across zones, which exact matching cannot see);
* ``reminder_dup`` -- share of the mid-task reminder that already appears in the brief verbatim.

Run with the checkout on ``sys.path``::

    python -m eval.dup_measure                 # this tree
    python -m eval.dup_measure --json          # machine-readable

The fixture is deliberately fixed (no clock, no randomness): the same tree always prints the
same numbers, so the pre/post comparison is meaningful. It uses only ``pack.build`` -- anything
reader-only, nothing written to the repo.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from agentkit import memory, pack
from agentkit.core import Ctx
from agentkit.tokens import estimate

WRITE_TASK = {"id": "dupme", "goal": "make add() correct in calc.py",
              "goal_original": "修复 calc.py 里 add() 的符号错误，并补一个测试",
              "checks": ["python -m pytest -q"], "allow": ["calc.py"], "base": "HEAD",
              "backend": "codex", "type": "bugfix", "model": "gpt-x"}

AGENTS = ("# Rules\n\nRun `python -m pytest -q` before finishing.\n\n## Style\n\n"
          "Keep functions small and typed. Never commit straight to main.\n")
WORDS = re.compile(r"[A-Za-z_][A-Za-z0-9_]+|[一-鿿]")


def _seed(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "AGENTS.md").write_text(AGENTS)
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x", "PATH": "/usr/bin:/bin"}
    for cmd in (["git", "init", "-q", str(root)], ["git", "-C", str(root), "add", "-A"],
                ["git", "-C", str(root), "commit", "-qm", "init"]):
        subprocess.run(cmd, check=True, env=env)
    ctx = Ctx(root=root, cwd=root)
    rows = [
        ("test-command", "Test command", "project-info", True, "python -m pytest -q"),
        ("style", "Code style", "conventions", True, "Small functions, type hints, no globals."),
        ("storage", "Storage decision", "decisions", True,
         "Keep the change inside calc.py; do not add a new module for it."),
        ("calc-notes", "calc.py arithmetic", "lessons", False,
         "add() had a sign bug once; check both operands and the return sign."),
        ("flaky", "Flaky suite note", "lessons", False,
         "tests/test_calc.py once failed on a stale cache; rerun before believing it."),
        ("vendored", "Vendored helpers", "conventions", False,
         "Do not edit vendor/; regenerate it with the script instead."),
    ]
    for mid, title, cat, pinned, body in rows:
        memory.add(ctx, title, body, cat, pinned=pinned, mid=mid, source="host")
    # machine-maintained entries: these are the index noise (they restate run history, not rules)
    memory.add(ctx, "Worker model results by task type",
               "\n".join(f"- m{i} | bugfix: {i} pass / {i} fail" for i in range(1, 7)),
               "tools-models", mid="model-stats", source="auto")
    memory.add(ctx, "Recent task failure reasons",
               "\n".join(f"- 2026-12-0{i} bugfix via gpt-x: check failed: python -m pytest -q -> exit 1"
                         for i in range(1, 7)), "lessons", mid="task-failures", source="auto")
    for i in range(1, 5):
        memory.add(ctx, f"Outcome dup-{i}: make add() correct in calc.py",
                   f"task: bugfix via codex/gpt-x\nverdict: pass\nrounds: {i} tokens: {1000 + i * 100}",
                   "project-info", mid=f"outcome-dup-{i}", source="auto")
    return root


def _snapshot_text(root: Path) -> str:
    from agentkit import snapshot

    f = snapshot.facts({**WRITE_TASK, "status": "interrupted", "attempts": 2,
                        "reason": "gateway timeout after 3 rounds",
                        "verdict": "fail"}, worktree=root,
                       report={"verdict": "fail",
                               "checks": [{"cmd": "python -m pytest -q", "result": "fail"}],
                               "handover": {"changed_files": ["calc.py", "tests/test_calc.py"],
                                            "next_step": "fix the sign in add()",
                                            "dead_ends": ["reordering operands"]}},
                       manifest={"kept": [{}] * 7, "dropped": [{}] * 2, "tokens": {"total": 650}})
    text, _ = snapshot.render(f, max_tokens=600)
    return text


def _shingle_dups(text: str, k: int = 5) -> tuple:
    words = [w.lower() for w in WORDS.findall(text)]
    sh = [" ".join(words[i:i + k]) for i in range(len(words) - k + 1)]
    if not sh:
        return 0, 0
    total, seen, dup = len(sh), set(), 0
    for s in sh:
        if s in seen:
            dup += 1
        seen.add(s)
    return dup, total


def _line_dups(text: str) -> tuple:
    lines = [" ".join(l.split()) for l in text.splitlines() if l.strip()]
    seen, dup = set(), 0
    for ln in lines:
        if ln in seen:
            dup += 1
        seen.add(ln)
    return dup, len(lines)


NOISE_IDS = ("outcome", "model-stats", "task-failures")


def _index_noise(text: str) -> int:
    """Tokens the pack spends restating auto-maintained run history (outcome/model-stats/
    task-failures). Matches both the pre-arbiter one-line index form
    (``- outcome-dup-1: ... [project-info]``) and the per-line proposals the arbiter sees, so the
    same measure runs on both trees."""
    total = 0
    for ln in text.splitlines():
        body = ln.lstrip("- ").strip()
        mid = body.split(":", 1)[0].strip()
        if any(mid == k or mid.startswith(f"{k}-") or mid.startswith(f"index:{k}")
               for k in NOISE_IDS):
            total += estimate(ln)
    return total


def measure(root: Path) -> dict:
    d = root / ".agentkit" / "tasks" / WRITE_TASK["id"]
    d.mkdir(parents=True, exist_ok=True)
    out = {}
    fresh = pack.build(root, {}, dict(WRITE_TASK), "codex", root, d)
    out["fresh"] = _row(fresh)

    snap = _snapshot_text(root)
    from agentkit import snapshot as S

    S.write(d, {"text": snap, "tokens": estimate(snap)})
    # A resumed task renders the resume pack AND the retry snapshot: both name the status, the
    # changed files and the next step -- the "status/outcome x3, files x3" shape in the brief.
    retry_task = {**WRITE_TASK, "resumes": 1, "resume_state": {
        "status": "interrupted", "files_changed": ["calc.py", "tests/test_calc.py"],
        "done_steps": ["read add()", "wrote the failing test"],
        "current_step": "fix the sign in add()",
        "next_step": "re-run python -m pytest -q",
        "stopped_because": "gateway timeout after 3 rounds"}}
    retry = pack.build(root, {}, retry_task, "codex", root, d)
    out["retry"] = _row(retry)

    # group child: the child's own brief plus a scratchpad/evidence pack in the resume zone
    child = {**WRITE_TASK, "id": "dupme", "type": "bugfix"}
    from agentkit import dispatch

    ctx = dispatch.dispatch_context(
        task_id="dupme", subtask_id="s1", role="write", declared_paths=["calc.py"],
        scratchpad={"source": "group-scratchpad",
                    "findings": [{"file": "calc.py", "line": 1,
                                  "claim": "add() subtracts; the sign is the bug"},
                                 {"file": "calc.py", "line": 2,
                                  "claim": "add() subtracts and the return sign is the bug"}]})
    seam = dispatch.prepare_dispatch(ctx, scratchpad_cap=800)
    S.write(d, {"text": snap, "tokens": estimate(snap)})
    # pack.build has no scratchpad argument; measure the child brief + the rendered pack as the
    # worker sees it (the seam text is appended to the resume by the dispatcher).
    group = pack.build(root, {}, dict(child), "codex", root, d)
    text = (group.brief + "\n\n" + (group.resume or "") + "\n\n" + seam["text"]).strip()
    out["group_child"] = _row_text(text, group)
    return out


def _row(p) -> dict:
    return _row_text((p.brief + ("\n\n" + p.resume if p.resume else "")).strip(), p)


def _row_text(text: str, p) -> dict:
    exact, lines = _line_dups(text)
    sd, st = _shingle_dups(text)
    noise = _index_noise(text)
    reminder = p.reminder or ""
    r_lines = [ln for ln in reminder.splitlines() if ln.strip()]
    # A reminder line is a duplicate when its CONTENT (the part after ``: ``) is already printed
    # by the brief -- that is the delta rule: the brief stays in context, so the reminder only
    # earns its tokens by carrying something the brief does not.
    brief_norm = "\n".join(" ".join(ln.lower().split()) for ln in p.brief.splitlines())
    r_dup = sum(1 for ln in r_lines if ":" in ln and
                " ".join(ln.split(": ", 1)[1].lower().split()) in brief_norm)
    return {
        "tokens": estimate(text),
        "index_noise_tokens": noise,
        "index_noise_share": round(noise / max(1, estimate(text)), 3),
        "exact_dup_lines": exact,
        "exact_dup_share": round(exact / max(1, lines), 3),
        "shingle_dups": sd,
        "shingle_total": st,
        "shingle_dup_share": round(sd / max(1, st), 3),
        "reminder_tokens": estimate(reminder),
        "reminder_dup_share": round(r_dup / max(1, len(r_lines)), 3),
        "arbiter": (p.manifest or {}).get("arbiter"),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--root", default="", help="seed here instead of a temp dir")
    a = ap.parse_args(argv)
    import tempfile

    if a.root:
        root = _seed(Path(a.root))
        res = measure(root)
    else:
        with tempfile.TemporaryDirectory(prefix="dup-measure-") as tmp:
            root = _seed(Path(tmp) / "p")
            res = measure(root)
    if a.json:
        print(json.dumps(res, indent=1, ensure_ascii=False))
    else:
        cols = ("tokens", "index_noise_tokens", "index_noise_share", "exact_dup_share",
                "shingle_dups", "shingle_total", "shingle_dup_share", "reminder_tokens",
                "reminder_dup_share")
        print("scenario     " + "  ".join(f"{c:>18}" for c in cols))
        for name, row in res.items():
            print(f"{name:12} " + "  ".join(f"{str(row[c]):>18}" for c in cols))
    return 0


if __name__ == "__main__":
    sys.exit(main())
