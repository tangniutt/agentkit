import json, os, sys, subprocess
from pathlib import Path
import pytest
from conftest import git

CHECK = f"{sys.executable} -m pytest -q -p no:cacheprovider tests"
KEY = "fk" + "-" + "task" + "5" * 20
FIX = [{"call": "read", "args": {"spec": "calc.py"}},
       {"call": "edit", "args": {"path": "calc.py", "old": "a - b", "new": "a + b"}},
       {"call": "run", "args": {"command": CHECK}},
       {"call": "finish", "args": {"summary": "fixed"}}]

def project(repo, ak, fake, cfg: str = ""):
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import os, sys\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (repo / ".gitignore").write_text("__pycache__/\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    ak.env["FAKE_KEY"] = KEY
    r = ak("model", "add", "fake", "--base-url", fake.url, "--key-env", "FAKE_KEY", "--price-in", "1", "--price-out", "2", "--context", "32000")
    assert r["ok"], r
    p = repo / ".agentkit" / "config.toml"
    text = p.read_text().rstrip("\n") + "\n" + cfg + "\n[worker]\nbackoff_s = 0.05\n"
    p.write_text(text)

def create(ak, goal, *extra):
    r = ak("task", "create", goal, "--check", CHECK, *extra)
    assert r["ok"], r
    return r["data"]["id"]

def wait(ak, tid, timeout=90):
    r = ak("task", "wait", tid, "--timeout", str(timeout), "--no-report")
    assert r["data"]["done"], r
    return r["data"]["tasks"][0]

@pytest.mark.requires_bwrap
def test_diag(ak, repo, fake):
    project(repo, ak, fake)
    fake.add("[MEMPASS]", FIX)
    fake.add("[MEMFAIL]", [{"call": "finish", "args": {"summary": "all good"}}])
    t1 = create(ak, "fix add [MEMPASS]")
    wait(ak, t1)
    ak("task", "accept", t1)
    stats = ak("memory", "show", "model-stats")["data"]["body"]
    assert "fake | bugfix: 1 pass / 0 fail" in stats
    t2 = create(ak, "fix add [MEMFAIL]")
    w = wait(ak, t2)
    print("WAIT RESULT:", json.dumps(w, indent=1))
    tj = json.loads((repo / ".agentkit" / "tasks" / t2 / "task.json").read_text())
    print("TASK JSON:", json.dumps({k: v for k, v in tj.items() if k != "state_events"}, indent=1, default=str))
    print("STATE EVENTS:", json.dumps(tj.get("state_events"), indent=1, default=str))
    d = repo / ".agentkit" / "tasks" / t2
    print("FILES:", sorted(p.name for p in d.iterdir()))
    for name in ("report.json", "transcript.jsonl"):
        p = d / name
        if p.exists():
            print(name, ":", p.read_text()[-3000:])
    log = repo / ".agentkit" / "logs" / f"events-{t2}.jsonl"
    if log.exists():
        print("EVENTS:", log.read_text()[-4000:])
    assert w.get("verdict") == "fail"
