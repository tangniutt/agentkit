# builds a deterministic repo for pack snapshot tests; usable against any agentkit checkout on sys.path
import json, subprocess, sys
from pathlib import Path

def seed(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    (root / "AGENTS.md").write_text("# Rules\n\nRun `python -m pytest -q` before finishing.\n\n## Style\n\nKeep functions small.\n")
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
           "PATH": "/usr/bin:/bin"}
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True, env=env)
    mem = root / ".agentkit" / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    entries = [
        ("test-command", "Test command", "project-info", True, "python -m pytest -q"),
        ("calc-notes", "calc.py arithmetic", "lessons", False, "add() had a sign bug once; check both operands."),
        ("style", "Code style", "conventions", True, "Small functions, type hints, no globals."),
    ]
    for mid, title, cat, pinned, body in entries:
        lines = ["---", f"id: {json.dumps(mid)}", f"title: {json.dumps(title)}", f"category: {json.dumps(cat)}",
                 f"pinned: {json.dumps(pinned)}", "related: []", "anchors: []", 'source: "host"',
                 'created: "2026-12-01T10:00:00"', 'updated: "2026-12-01T10:00:00"', "---", body, ""]
        (mem / f"{mid}.md").write_text("\n".join(lines))
    return root

TASK = {"id": "tsnap", "goal": "fix add() in calc.py", "checks": ["python -m pytest -q"], "allow": ["calc.py"],
        "memory_pack": ["calc-notes", "test-command"], "base": "HEAD", "backend": "codex"}

if __name__ == "__main__":
    root = seed(Path(sys.argv[1]))
    from agentkit import memory
    from agentkit.core import Ctx, dumps
    # the 0.2.9 inline assembly from tasks.py, executed against the checkout on sys.path
    b = memory.brief(Ctx(root=root, cwd=root, budget=500))
    brief_txt = dumps(b.data)
    pk = memory.pack_text(Ctx(root=root, cwd=root), TASK["memory_pack"], 2000)
    if pk:
        brief_txt += "\n\nMemory pack for this task:\n" + pk
    sys.stdout.write(brief_txt)
