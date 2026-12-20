# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 5a: create-verification-skill.

A project's acceptance used to be one pytest leg. This module reads the repository's own
declarations -- ``Makefile`` targets, ``package.json`` scripts, ``pyproject.toml``/``setup.cfg``
tool tables, ``go.mod``, ``Cargo.toml`` -- and derives the project's verification legs
(lint, typecheck, build, test, smoke). Detection is deterministic: file reads only, a fixed
precedence (Makefile > package.json > language defaults), a fixed leg order, no network and no
command execution.

The legs become an ordinary sedimented script (``agentkit script store NAME --detect``): the
generated ``script.py`` and its fixtures go through the same verify -> store path as any other
script, so the hash it is verified against lives in the manager-only provenance record
(``scripts._trusted_put``, the P1-D fix), never in the worker-writable script directory. Beside
it a ``SKILL.md`` (``seat: worker``) tells a worker how to run it.

Fixtures run the script in an empty temp dir, so they exercise its interface with
``dry_run``/unknown-leg inputs; a real run executes the legs in the repository root.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

LEGS = ("lint", "typecheck", "build", "test", "smoke")
# Makefile / package.json names that mean a leg, first match wins.
_NAMES = {"lint": ("lint",), "typecheck": ("typecheck", "type-check", "types", "tsc"),
          "build": ("build",), "test": ("test", "check"), "smoke": ("smoke",)}
_NPM_DEFAULT_TEST = "no test specified"
_TARGET = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(?!=)")


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _make(root: Path) -> dict:
    text = _read(root / "Makefile") or _read(root / "makefile") or _read(root / "GNUmakefile")
    targets = {m.group(1) for ln in text.splitlines() if (m := _TARGET.match(ln))}
    out = {}
    for leg in LEGS:
        for name in _NAMES[leg]:
            if name in targets:
                out[leg] = f"make {name}"
                break
    return out


def _npm(root: Path) -> dict:
    p = root / "package.json"
    if not p.is_file():
        return {}
    try:
        scripts = (json.loads(_read(p)) or {}).get("scripts") or {}
    except (ValueError, AttributeError):
        return {}
    if not isinstance(scripts, dict):
        return {}
    out = {}
    for leg in LEGS:
        for name in _NAMES[leg]:
            body = scripts.get(name)
            if not isinstance(body, str) or not body.strip():
                continue
            if name == "test" and _NPM_DEFAULT_TEST in body:
                continue
            out[leg] = "npm test --silent" if name == "test" else f"npm run {name} --silent"
            break
    return out


def _packages(root: Path) -> list:
    pkgs = sorted(c.name for c in root.iterdir()
                  if c.is_dir() and not c.name.startswith((".", "_")) and (c / "__init__.py").is_file()
                  and c.name not in ("tests", "test"))
    src = root / "src"
    if src.is_dir():
        pkgs += sorted(f"src/{c.name}" for c in src.iterdir() if c.is_dir() and (c / "__init__.py").is_file())
    return pkgs


def _python(root: Path) -> dict:
    py = _read(root / "pyproject.toml")
    cfg = _read(root / "setup.cfg") + _read(root / "tox.ini")
    if not (py or cfg or (root / "setup.py").is_file()):
        return {}
    out = {}
    if "[tool.ruff" in py or (root / "ruff.toml").is_file() or (root / ".ruff.toml").is_file():
        out["lint"] = "{python} -m ruff check ."
    elif "[flake8]" in cfg or (root / ".flake8").is_file():
        out["lint"] = "{python} -m flake8"
    if "[tool.mypy" in py or "[mypy" in cfg or (root / "mypy.ini").is_file():
        out["typecheck"] = "{python} -m mypy ."
    pkgs = _packages(root)
    if pkgs:
        out["build"] = "{python} -m compileall -q " + " ".join(pkgs)
    if ("[tool.pytest" in py or "[tool:pytest]" in cfg or (root / "pytest.ini").is_file()
            or (root / "conftest.py").is_file() or (root / "tests").is_dir()):
        out["test"] = "{python} -m pytest -q -p no:cacheprovider"
    if pkgs:
        mods = [p.split("/")[-1] for p in pkgs[:3]]
        out["smoke"] = "{python} -c " + json.dumps("import " + ", ".join(mods))
    return out


def _go(root: Path) -> dict:
    if not (root / "go.mod").is_file():
        return {}
    return {"lint": "go vet ./...", "build": "go build ./...", "test": "go test ./..."}


def _cargo(root: Path) -> dict:
    if not (root / "Cargo.toml").is_file():
        return {}
    return {"typecheck": "cargo check --offline", "build": "cargo build --offline",
            "test": "cargo test --offline"}


SOURCES = (("Makefile", _make), ("package.json", _npm), ("pyproject.toml", _python),
           ("go.mod", _go), ("Cargo.toml", _cargo))


def detect(root) -> list:
    """The project's verification legs, ``[{leg, cmd, source}]`` in LEGS order. Pure file reads."""
    root = Path(root)
    found: dict = {}
    for source, fn in SOURCES:
        for leg, cmd in fn(root).items():
            found.setdefault(leg, {"leg": leg, "cmd": cmd, "source": source})
    return [found[leg] for leg in LEGS if leg in found]


_SCRIPT = '''"""Generated by agentkit (create-verification-skill): run this project's verification legs.

Input JSON: {"legs": [names] (default: all), "dry_run": bool}. Output JSON: {"ok", "legs": [...]}.
Exit 0 only when every selected leg exits 0; an unknown leg name exits 2.
"""
import json
import subprocess
import sys

LEGS = %s


def main():
    req = json.loads(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].strip() else {}
    names = [leg["leg"] for leg in LEGS]
    want = req.get("legs")
    want = names if want is None else [str(x) for x in want]
    unknown = [x for x in want if x not in names]
    if unknown:
        sys.stderr.write("unknown leg(s): %%s (known: %%s)\\n" %% (", ".join(unknown), ", ".join(names)))
        return 2
    rows = []
    for leg in LEGS:
        if leg["leg"] not in want:
            continue
        cmd = leg["cmd"].replace("{python}", sys.executable)
        if req.get("dry_run"):
            rows.append({"leg": leg["leg"], "cmd": leg["cmd"]})
            continue
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True)
        rows.append({"leg": leg["leg"], "cmd": leg["cmd"], "exit": p.returncode,
                     "tail": (p.stdout + p.stderr)[-400:] if p.returncode else ""})
    ok = all(r.get("exit", 0) == 0 for r in rows)
    print(json.dumps({"ok": ok, "legs": rows}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
'''


def render_script(legs: list) -> str:
    body = json.dumps([{"leg": x["leg"], "cmd": x["cmd"]} for x in legs], indent=1)
    return _SCRIPT % body


def fixtures(legs: list) -> list:
    """success (dry-run plan of every leg), failure (unknown leg), edge (empty selection)."""
    plan = [{"leg": x["leg"], "cmd": x["cmd"]} for x in legs]
    return [
        {"name": "plan-all", "kind": "success", "input": {"dry_run": True},
         "check": {"stdout": {"ok": True, "legs": plan}}},
        {"name": "unknown-leg", "kind": "failure", "input": {"legs": ["no-such-leg"]},
         "check": {"exit_nonzero": True, "stderr_contains": "unknown leg"}},
        {"name": "edge-empty-selection", "kind": "success", "edge": True, "input": {"legs": [], "dry_run": True},
         "check": {"stdout": {"ok": True, "legs": []}}},
    ]


def skill_doc(name: str, legs: list) -> str:
    rows = "\n".join(f"| `{x['leg']}` | `{x['cmd']}` | {x['source']} |" for x in legs)
    return (f"---\nname: {name}\n"
            f"description: \"Project verification legs ({', '.join(x['leg'] for x in legs)}) detected from the "
            f"repository, stored as the verified script '{name}'. Run it before reporting a change done.\"\n"
            f"seat: worker\n---\n\n# Verify: {name}\n\n"
            f"Run every leg (repository root; `{{python}}` is the agentkit interpreter):\n\n"
            f"    agentkit script run {name}\n\n"
            f"One leg: `agentkit script run {name} --input '{{\"legs\": [\"test\"]}}'`; "
            f"plan only: `--input '{{\"dry_run\": true}}'`. A worker granted it (`task create --script {name}`) "
            f"calls it as a tool. Output `{{ok, legs: [{{leg, cmd, exit, tail}}]}}`; exit 0 only when every "
            f"selected leg passes. A failing run suspends the script (re-verify, then `script resume`).\n\n"
            f"| leg | command | from |\n|---|---|---|\n{rows}\n\n"
            f"Edit the project files, then re-run `agentkit script store {name} --detect` to regenerate; "
            f"never edit `script.py` by hand (an edit voids its verification).\n")
