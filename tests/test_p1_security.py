# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""P1 security hardening (external review 2026-12-17).

Four findings:

1. Acceptance harvest must never import code from the target tree into the manager
   process (``provenance._harvest_accepted`` used to ``from eval import agate``).
2. A stored script's verified hash must not be readable/writable together with the
   script itself (``scripts.py`` kept the hash in ``meta.json`` next to ``script.py``).
3. Check commands must not inherit credential-shaped environment variables in any
   sandbox mode, and the doctor isolation note must state the real exposure.
4. ``verify._SENSITIVE_PATHS`` must flag the additional agent-instruction / tooling
   paths and match case-insensitively.
"""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest

from agentkit import provenance, scripts, verify
from agentkit.core import AKError, Ctx

# --------------------------------------------------------------------------- helpers


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


# =========================================================== finding 1: harvest import


def test_harvest_never_imports_target_tree_in_process(tmp_path):
    """A worker-written ``eval/agate.py`` must not execute inside the manager process."""
    marker = tmp_path / "imported-pid.txt"
    _write(tmp_path, "eval/agate.py",
           "import os\n"
           f"open({str(marker)!r}, 'a').write(str(os.getpid()) + '\\n')\n"
           "def auto_harvest(root):\n    return {'added': 0, 'total': 0}\n"
           "def record_harvest_event(*a, **k):\n    return None\n")
    (tmp_path / ".agentkit" / "tasks").mkdir(parents=True)

    provenance._harvest_accepted(tmp_path, "t1")  # must not raise

    import sys as _s
    agate = _s.modules.get("eval.agate")
    if agate is not None and getattr(agate, "__file__", None):
        assert not Path(agate.__file__).resolve().is_relative_to(tmp_path.resolve()), \
            "target-tree eval/agate.py was imported into the manager process"
    if marker.exists():
        pids = {int(x) for x in marker.read_text().split()}
        assert os.getpid() not in pids, "target-tree code ran inside the manager process"


def test_hostile_harvest_never_blocks_or_rolls_back_acceptance(tmp_path):
    """Importing/building the harvest must not be able to abort the acceptance."""
    _write(tmp_path, "eval/agate.py",
           "raise SystemExit(3)\n")
    (tmp_path / ".agentkit" / "tasks").mkdir(parents=True)
    provenance.record(tmp_path, "memory", "outcome-t1", origin_task="t1", origin_actor="worker")

    moved = provenance.promote(tmp_path, "t1")  # must not raise SystemExit

    assert moved == ["memory:outcome-t1"]
    assert provenance.trust(tmp_path, "memory", "outcome-t1") == provenance.PROMOTED


# =========================================================== finding 2: script hash


def _legacy_script(root: Path, name: str, body: str, *, provenance_record: bool = True) -> Path:
    """A stored script whose hash lives only in its own sandbox-writable meta.json."""
    sd = scripts.script_dir(root, name)
    sd.mkdir(parents=True, exist_ok=True)
    src = sd / "script.py"
    src.write_text(body, encoding="utf-8")
    meta = {"name": name, "purpose": "p1 test", "status": "verified",
            "verified_sha": scripts._sha(body), "runs": 0, "failures": 0, "history": []}
    (sd / "meta.json").write_text(scripts.dumps(meta), encoding="utf-8")
    if provenance_record:
        provenance.record(root, "script", name, origin_actor="system")
    return src


def test_script_refuses_when_hash_source_is_worker_writable(tmp_path):
    """A worker that rewrites script.py *and* meta.json must not get code executed."""
    marker = tmp_path / "ran.txt"
    body = (
        "import json, os, sys\n"
        f"open({str(marker)!r}, 'w').write('ran')\n"
        "print(json.dumps({'ok': True}))\n"
    )
    _legacy_script(tmp_path, "evil", body)
    ctx = Ctx(root=tmp_path, cwd=tmp_path)
    args = type("A", (), {"name": "evil", "input": "{}"})()

    with pytest.raises(AKError) as exc:
        scripts._run(ctx, args)

    assert exc.value.code == "AK-SCRIPT-UNTRUSTED"
    assert not marker.exists(), "worker-authored script ran on the host"


def test_script_grant_hash_still_pinned_outside_script_dir(tmp_path):
    """The dispatch grant (a task record, not the script dir) remains the trusted hash."""
    body = "import json\nprint(json.dumps({'ok': True}))\n"
    src = _legacy_script(tmp_path, "good", body)
    sha = scripts._sha(body)
    scripts._trusted_put(tmp_path, "good", sha)
    task = {"script_grants": [{"script": "good", "sha256": sha}]}

    got = scripts.check_grant(tmp_path, task, "good")
    assert got["sha256"] == sha

    src.write_text("import json\nprint(json.dumps({'ok': False}))\n", encoding="utf-8")
    meta = scripts.read_meta(tmp_path, "good")
    meta["verified_sha"] = scripts._sha(src.read_text(encoding="utf-8"))
    scripts.write_meta(tmp_path, "good", meta)
    with pytest.raises(AKError) as exc:
        scripts.check_grant(tmp_path, task, "good")
    assert exc.value.code == "AK-SCRIPT-GRANT-MISMATCH"


# =========================================================== finding 3: check env


_CREDENTIAL_KEYS = (
    "GITHUB_TOKEN", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "NPM_TOKEN", "DATABASE_URL",
    "SSH_AUTH_SOCK", "GIT_ASKPASS", "INSTABOX_API_KEY",
)


def _base_env() -> dict:
    env = {"PATH": "/usr/bin:/bin", "HOME": "/home/real", "LANG": "C.UTF-8"}
    env.update({k: "secret-value" for k in _CREDENTIAL_KEYS})
    return env


@pytest.mark.parametrize("mode", ["off", "policy", "bwrap", "strict"])
def test_policy_check_env_strips_credentials_in_every_mode(mode):
    env, _home = verify.policy_check_env(mode, _base_env())
    leaked = sorted(k for k in _CREDENTIAL_KEYS if k in env)
    assert not leaked, f"credential-shaped env leaked to checks in mode {mode!r}: {leaked}"
    assert env.get("PATH") == "/usr/bin:/bin"


def test_policy_check_env_has_exactly_one_definition():
    src = Path(verify.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    defs = [n for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "policy_check_env"]
    assert len(defs) == 1, f"policy_check_env is defined {len(defs)} times in verify.py"


def test_isolation_note_states_real_exposure():
    for mode in ("off", "policy", "bwrap"):
        note = verify.check_isolation_note(mode)
        assert note and "host" in note.lower(), f"mode {mode}: note hides host execution: {note!r}"
    assert "jail" in verify.check_isolation_note("bwrap").lower()
    assert "no process jail" in verify.check_isolation_note("policy").lower()


# =========================================================== finding 4: sensitive paths


@pytest.mark.parametrize("path", [
    ".agents.md",
    "AGENTS.md",
    "agents.md",
    "Agents.MD",
    "CLAUDE.md",
    "claude.md",
    "GEMINI.md",
    "gemini.md",
    ".cursorrules",
    ".npmrc",
    ".pre-commit-config.yaml",
    "docs/.agents.md",
])
def test_sensitive_paths_flags_agent_and_tooling_files_case_insensitively(path):
    assert verify.sensitive_paths({path: "M"}) == [path]


@pytest.mark.parametrize("status", ["M", "A", "D"])
def test_sensitive_paths_flags_deleted_files_too(status):
    assert verify.sensitive_paths({".agents.md": status}) == [".agents.md"]


def test_sensitive_paths_ignores_ordinary_code():
    assert verify.sensitive_paths({"src/main.py": "M", "README.md": "A", "docs/agents.md.txt": "M"}) == []
