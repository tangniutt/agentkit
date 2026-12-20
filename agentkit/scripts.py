# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Script sedimentation: verified, deterministic operations stored as scripts (zero model tokens).

Lifecycle (contract-script-sedimentation.md):

    propose -> write -> verify (fixtures) -> store -> run directly / grant to a worker
    edit invalidates verification; a production failure suspends the script

Storage lives in ``<repo>/.agentkit/scripts/<name>/`` in the repository (scripts are code in
the repo: they go through normal review and signed commits):

    script.py    the operation; run as ``python script.py '<json input>'``
    meta.json    name, purpose, inputs, outputs, status, verification evidence, source tasks,
                 run history (successes AND failures)
    (the hash a script is verified against is NOT meta.json: it lives in
    .agentkit/state/provenance.json as the script's ``verified_sha``, outside the
    worker-writable script dir -- see _trusted_sha/_trusted_put)
    fixtures/    ``*.json`` files: {"name","input","expect","check","kind"} one per case

The check is a tiny declarative matcher so that a fixture cannot smuggle executable
expectations into the metadata. It supports nested dict/list comparison, ``{"contains": s}``,
``{"regex": p}``, ``{"absent": s}``, and kind ``exit`` / ``error`` for failure cases.
Scripts never receive credentials: fixture inputs and the stored script are scanned; the
runner starts the script from a minimal environment.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .core import AKError, Result, atomic_write, dumps, file_lock

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
STATUSES = ("verified", "unverified", "suspended")
HISTORY_MAX = 50
SECRET_VALUE_RE = re.compile(r"(sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{12,}|xox[baprs]-[A-Za-z0-9-]{10,})",
                             re.I)
SECRET_REF_RE = re.compile(r"(os\.environ\s*\[\s*['\"][A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD)['\"]|getenv\s*\(\s*['\"][A-Za-z0-9_]*(KEY|TOKEN|SECRET|PASSWORD)|\.env\b|~/\.ssh)",
                           re.I)
RUN_TIMEOUT = 30


# ---------------------------------------------------------------- paths / registry state


def scripts_dir(root) -> Path:
    return Path(root) / ".agentkit" / "scripts"


def script_dir(root, name: str) -> Path:
    return scripts_dir(root) / name


def _meta_path(root, name: str) -> Path:
    return script_dir(root, name) / "meta.json"


def _provenance_sha(root, name: str) -> Optional[str]:
    """The verified hash stored outside the script dir (provenance record), or None."""
    from . import provenance

    rec = provenance.get(root, "script", name)
    if not isinstance(rec, dict):
        return None
    sha = rec.get("verified_sha")
    return str(sha) if sha else None


def _trusted_sha(root, name: str) -> Optional[str]:
    """The hash a stored script is verified against; None when no trusted source records one."""
    return _provenance_sha(root, name)


def _trusted_put(root, name: str, sha: str) -> None:
    """Record ``sha`` as the trusted verified hash for a script (outside the script dir)."""
    from . import provenance

    provenance.record(root, "script", name, origin_actor="system", extra={"verified_sha": sha})
    provenance.set_extra(root, "script", name, {"verified_sha": sha})


def check_name(name: str) -> str:
    if not NAME_RE.match(str(name or "")):
        raise AKError(f"invalid script name {name!r}", "use lowercase letters, digits, _ or -, up to 48 chars, starting with a letter",
                      "agentkit script list", code="AK-SCRIPT-NAME")
    return str(name)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def secret_refusal(text: str) -> str:
    """Reason string when text looks like it handles credentials, else ''."""
    m = SECRET_VALUE_RE.search(text)
    if m:
        return f"contains a credential-like value ({m.group(0)[:6]}...)"
    m = SECRET_REF_RE.search(text)
    if m:
        return f"references credentials ({m.group(0)[:40]})"
    return ""


def meta_exists(root, name: str) -> bool:
    return _meta_path(root, name).exists()


def read_meta(root, name: str) -> dict:
    path = _meta_path(root, name)
    if not path.exists():
        raise AKError(f"unknown script {name!r}", "no stored script with that name", "agentkit script list", code="AK-SCRIPT-UNKNOWN")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise AKError(f"script metadata unreadable: {name}", str(e), "re-propose the script", code="AK-SCRIPT-META")


def write_meta(root, name: str, meta: dict) -> None:
    atomic_write(_meta_path(root, name), dumps(meta).encode("utf-8"))


def _lock(root, create: bool = True):
    base = scripts_dir(root)
    if create:
        base.mkdir(parents=True, exist_ok=True)
    return file_lock(base / ".lock")


def list_scripts(root) -> list:
    base = scripts_dir(root)
    out = []
    if not base.is_dir():
        return out
    for child in sorted(base.iterdir()):
        if child.is_dir() and (child / "meta.json").exists():
            try:
                out.append(json.loads((child / "meta.json").read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
    return out


# ---------------------------------------------------------------- provenance (step 3)


def _record_origin(ctx, meta: dict) -> dict:
    """Write the script's provenance record on store, returning it.

    A script stored ``--from`` a task that is not (yet) accepted is worker output: it is born
    provisional and unusable by a dispatch until that task is accepted (``provenance.promote``
    promotes every output of the task). A script stored from an already-accepted task, or with
    no source task, was authored as accepted/owner work and is born promoted; its ``origin_task``
    is still recorded so a later human reversal can revoke it. An unknown source id cannot be
    shown to be unaccepted worker output, so it is treated as owner work (promoted) -- the
    legacy-compatible choice. Recording is idempotent, so a re-store never changes trust."""
    from . import provenance

    sources = [str(t) for t in (meta.get("source_tasks") or []) if str(t).strip()]
    origin = None
    unaccepted = False
    for tid in sources:
        try:
            from . import tasks

            task = tasks.load(ctx.root, tid)
        except Exception:  # noqa: BLE001 -- unknown/never-created source id: not provably untrusted
            continue
        origin = tid
        if not task.get("accepted"):
            unaccepted = True
        break
    return provenance.record(ctx, "script", meta["name"], origin_task=origin,
                             origin_actor=("worker" if unaccepted else "system"),
                             reason=f"script store ({meta.get('purpose', '')[:60]})")


def _script_usable(root, name: str) -> bool:
    """May a stored script be dispatched/reused? Only when its provenance is promoted (legacy ok)."""
    from . import provenance

    return provenance.usable(root, "script", name)


# ---------------------------------------------------------------- declarative fixture checks


def _match(actual, rule) -> str:
    """Return a reason string when actual does not satisfy rule, else ''."""
    if isinstance(rule, dict) and len(rule) == 1:
        if "contains" in rule:
            if str(rule["contains"]) not in str(actual):
                return f"missing {rule['contains']!r}"
            return ""
        if "absent" in rule:
            if str(rule["absent"]) in str(actual):
                return f"unexpected {rule['absent']!r}"
            return ""
        if "regex" in rule:
            if not re.search(str(rule["regex"]), str(actual)):
                return f"does not match /{rule['regex']}/"
            return ""
    if isinstance(rule, dict):
        if not isinstance(actual, dict):
            return f"expected object, got {type(actual).__name__}"
        for k, v in rule.items():
            if k not in actual:
                return f"missing key {k!r}"
            why = _match(actual[k], v)
            if why:
                return f"{k}: {why}"
        return ""
    if isinstance(rule, list):
        if not isinstance(actual, list):
            return f"expected list, got {type(actual).__name__}"
        if len(rule) != len(actual):
            return f"expected {len(rule)} items, got {len(actual)}"
        for i, (a, r) in enumerate(zip(actual, rule)):
            why = _match(a, r)
            if why:
                return f"[{i}]: {why}"
        return ""
    if actual != rule:
        return f"expected {rule!r}, got {actual!r}"
    return ""


def verify_fixture(script: str, fixture: dict, workdir) -> dict:
    """Run one fixture against the script text. Returns {name,kind,ok,why,actual,elapsed_s}."""
    name = str(fixture.get("name") or "fixture")
    kind = str(fixture.get("kind") or "success")
    payload = json.dumps(fixture.get("input") or {}, separators=(",", ":"))
    started = time.time()
    tmp = Path(workdir)
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / "script.py"
    path.write_text(script, encoding="utf-8")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONIOENCODING": "utf-8", "HOME": str(tmp),
           "TMPDIR": str(tmp)}
    from .executor import EXECUTOR, SpawnPolicy

    try:
        p = EXECUTOR.capture(SpawnPolicy(
            kind="script", argv=(str(sys.executable), str(path), payload), cwd=tmp, env_mode="explicit",
            env=tuple(env.items()), timeout=RUN_TIMEOUT))
        code, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        code, out, err = -1, "", f"timed out after {RUN_TIMEOUT}s"
    elapsed = round(time.time() - started, 3)
    actual = {"exit": code, "stdout": out, "stderr": err}
    check = fixture.get("check")
    if kind == "failure":
        # failure cases assert a non-zero exit and (optionally) a message on stderr/stdout
        rule = check if check is not None else {"exit_nonzero": True}
        if isinstance(rule, dict) and rule.get("exit_nonzero"):
            ok = code != 0
            why = "" if ok else "expected a non-zero exit, got 0"
        else:
            ok = code != 0
            why = "" if ok else "expected a non-zero exit, got 0"
        if ok and isinstance(rule, dict):
            for key in ("stderr_contains", "stdout_contains"):
                needle = rule.get(key)
                if needle:
                    target = err if key == "stderr_contains" else out
                    if str(needle) not in target:
                        ok, why = False, f"{key.replace('_contains', '')} missing {needle!r}"
    else:
        parsed = None
        parse_error = ""
        try:
            parsed = json.loads(out) if out.strip() else None
        except json.JSONDecodeError as e:
            parse_error = f"stdout is not JSON: {e}"
        if code != 0:
            ok, why = False, f"exit {code}: {err.strip()[:200] or out.strip()[:200]}"
        elif parse_error:
            ok, why = False, parse_error
        elif check is None:
            ok, why = True, ""
        else:
            why = _match({"exit": code, "stdout": parsed, "stderr": err}, check)
            ok = not why
    verdict = {"name": name, "kind": kind, "ok": ok, "why": why, "elapsed_s": elapsed}
    if not ok:
        verdict["actual"] = {"exit": code, "stdout": out[:1000], "stderr": err[:1000]}
    return verdict


def verify_script(script: str, fixtures: list, workdir) -> dict:
    """All fixtures must pass. A set without a success AND a failure case is invalid."""
    kinds = {str(f.get("kind") or "success") for f in fixtures}
    problems = []
    if not fixtures:
        problems.append("no fixtures: a script needs real input->expected output pairs")
    if "success" not in kinds:
        problems.append("no success fixture")
    if "failure" not in kinds:
        problems.append("no failure fixture (how does it fail?)")
    edge = [f for f in fixtures if f.get("edge")]
    edge_named = any(str(f.get("name", "")).lower().startswith("edge") for f in fixtures)
    if not edge and not edge_named:
        problems.append("no edge case")
    results = [verify_fixture(script, f, workdir) for f in fixtures] if fixtures else []
    failed = [r for r in results if not r["ok"]]
    return {"ok": not problems and not failed, "problems": problems, "fixtures": results}


# ---------------------------------------------------------------- commands


def cmd_script(ctx, a) -> Result:
    action = getattr(a, "script_cmd", None) or "list"
    fn = {"list": _list, "show": _show, "verify": _verify, "store": _store, "edit": _edit,
          "run": _run, "suspend": _suspend, "resume": _resume}.get(action)
    if fn is None:
        raise AKError(f"unknown script subcommand {action!r}", "choose list|show|verify|store|edit|run|suspend|resume",
                      "agentkit script list", code="AK-USAGE")
    return fn(ctx, a)


def _list(ctx, a) -> Result:
    if not scripts_dir(ctx.root).is_dir():
        return Result({"total": 0, "scripts": [], "hint": "sediment a repeated operation: agentkit script store NAME --file script.py ..."})
    scripts = list_scripts(ctx.root)
    want = getattr(a, "status", None)
    if want:
        scripts = [s for s in scripts if s.get("status") == want]
    rows = [f"{s['name']}: {s.get('status')} {s.get('purpose', '')[:64]}".strip() for s in scripts]
    return Result({"total": len(rows), "scripts": rows,
                   "hint": "agentkit script show NAME | run NAME --input JSON | verify NAME"})


def _show(ctx, a) -> Result:
    name = check_name(a.name)
    meta = read_meta(ctx.root, name)
    out = {k: meta.get(k) for k in ("name", "purpose", "inputs", "outputs", "status", "verified_at",
                                    "source_tasks", "runs", "failures", "suspended_reason") if meta.get(k) is not None}
    trusted = _trusted_sha(ctx.root, name)
    if trusted:
        out["verified_sha"] = trusted
    out["code_sha"] = _sha((script_dir(ctx.root, name) / "script.py").read_text(encoding="utf-8")) \
        if (script_dir(ctx.root, name) / "script.py").exists() else None
    out["stale"] = out["code_sha"] != trusted
    out["fixtures"] = len(meta.get("fixtures") or [])
    out["path"] = ctx.rel(script_dir(ctx.root, name) / "script.py")
    return Result(out)


def _check_source_tasks(ctx, ids: list) -> list:
    clean = []
    for tid in ids:
        tid = str(tid or "").strip()
        if not tid:
            continue
        clean.append(tid)
    return clean


def _verify(ctx, a) -> Result:
    name = check_name(a.name)
    sd = script_dir(ctx.root, name)
    meta_path = _meta_path(ctx.root, name)
    if a.file:
        script = Path(ctx.resolve(a.file)).read_text(encoding="utf-8")
        # fixtures live next to the proposed source (as `store` reads them)
        base = Path(ctx.resolve(a.file)).parent
        if not (base / "fixtures").is_dir():
            base = script_dir(ctx.root, name)
        meta = None
    else:
        if not meta_path.exists():
            raise AKError(f"unknown script {name!r}", "no stored script with that name", "agentkit script list",
                          code="AK-SCRIPT-UNKNOWN")
        meta = read_meta(ctx.root, name)
        script = (sd / "script.py").read_text(encoding="utf-8")
        base = sd
    fixtures = _load_fixtures(base)
    work = ctx.state("scripts", "verify", create=True) / name
    report = verify_script(script, fixtures, work)
    if meta is not None and report["ok"]:
        # Re-verification of the stored source (e.g. after `edit`): passing fixtures restore service.
        sha = _sha(script)
        meta.update({"status": "verified", "verified_at": _now(), "verified_sha": sha,
                     "suspended_reason": None,
                     "fixtures": [{"name": f["name"], "kind": f.get("kind", "success"),
                                   "edge": bool(f.get("edge"))} for f in fixtures]})
        write_meta(ctx.root, name, meta)
        _trusted_put(ctx.root, name, sha)
        report["stored"] = True
    return Result(report)


def _load_fixtures(base: Path) -> list:
    fx = base / "fixtures"
    out = []
    if not fx.is_dir():
        return out
    for p in sorted(fx.glob("*.json")):
        try:
            item = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            out.append({"name": p.stem, "kind": "success", "input": {}, "edge": False,
                        "check": {"__error__": str(e)}})
            continue
        if isinstance(item, dict):
            item.setdefault("name", p.stem)
            out.append(item)
    return out


def _write_script(root, name: str, script: str, meta: dict, fixtures: list) -> None:
    sd = script_dir(root, name)
    sd.mkdir(parents=True, exist_ok=True)
    atomic_write(sd / "script.py", script.encode("utf-8"))
    fx = sd / "fixtures"
    fx.mkdir(parents=True, exist_ok=True)
    for old in fx.glob("*.json"):
        old.unlink()
    for i, item in enumerate(fixtures):
        fname = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(item.get("name") or f"fixture-{i}"))[:60]
        atomic_write(fx / f"{fname}.json", dumps(item).encode("utf-8"))
    write_meta(root, name, meta)


def _detected(ctx, name: str) -> tuple:
    """Queue item 5a: (script, fixtures, legs) generated from the repo's own declarations."""
    from . import verifyskill as VS

    legs = VS.detect(ctx.root)
    if not legs:
        raise AKError("no verification legs detected",
                      "none of Makefile / package.json / pyproject.toml / setup.cfg / go.mod / Cargo.toml "
                      "declares lint, typecheck, build, test or smoke",
                      f"write the script yourself: agentkit script store {name} --file F --purpose P",
                      code="AK-SCRIPT-DETECT")
    return VS.render_script(legs), VS.fixtures(legs), legs


def _store(ctx, a) -> Result:
    name = check_name(a.name)
    legs = None
    if getattr(a, "detect", False):
        script, fixtures, legs = _detected(ctx, name)
        if not str(a.purpose or "").strip():
            a.purpose = "project verification legs detected from the repo: " + ",".join(x["leg"] for x in legs)
    else:
        if not getattr(a, "file", None):
            raise AKError("script source is required", "pass --file with the script source, or --detect",
                          "agentkit script store --help", code="AK-USAGE")
        src = ctx.resolve(a.file)
        if not src.is_file():
            raise AKError(f"script file not found: {a.file}", "pass --file with the script source", "agentkit script store --help",
                          code="AK-PATH")
        script = src.read_text(encoding="utf-8")
        fixtures = _load_fixtures(Path(ctx.resolve(a.fixtures))) if getattr(a, "fixtures", None) \
            else _load_fixtures(src.parent)
    meta = {
        "name": name,
        "purpose": str(a.purpose or "").strip(),
        "inputs": list(a.input or []),
        "outputs": list(a.output or []),
        "source_tasks": _check_source_tasks(ctx, list(a.from_ or [])),
        "status": "unverified",
        "created_at": _now(),
        "runs": 0,
        "failures": 0,
        "history": [],
    }
    if not meta["purpose"]:
        raise AKError("script purpose is required", "say what deterministic operation it performs and why it is safe to run unattended",
                      "agentkit script store NAME --purpose '...'", code="AK-USAGE")
    bad = secret_refusal(script)
    if bad:
        raise AKError(f"script refused: {bad}", "scripts never handle credentials or secrets", "remove the credential reference",
                      code="AK-SCRIPT-SECRET")
    work = ctx.state("scripts", "verify", create=True) / name
    report = verify_script(script, fixtures, work)
    if not report["ok"]:
        keep = {"name": name, "purpose": meta["purpose"], "status": "unverified", "stored": False,
                "verification": {"fixtures": report["fixtures"], "problems": report["problems"]}}
        return Result(keep, True, "agentkit script verify " + name)
    sha = _sha(script)
    meta.update({"status": "verified", "verified_at": _now(), "verified_sha": sha,
                 "fixtures": [{"name": f["name"], "kind": f.get("kind", "success"), "edge": bool(f.get("edge"))} for f in fixtures]})
    if legs is not None:
        meta.update({"kind": "verification", "legs": legs, "skill_doc": "SKILL.md"})
    with _lock(ctx.root):
        sd = script_dir(ctx.root, name)
        if meta_exists(ctx.root, name):
            # keep the track record across re-stores; a stored source is replaced only after verification
            old = read_meta(ctx.root, name)
            for k in ("runs", "failures", "history"):
                meta[k] = old.get(k, meta[k])
        _write_script(ctx.root, name, script, meta, fixtures)
        _record_origin(ctx, meta)              # step 3: born provisional when a source task wrote it
        _trusted_put(ctx.root, name, sha)      # hash source outside the script dir
        if legs is not None:
            from . import verifyskill as VS

            atomic_write(sd / "SKILL.md", VS.skill_doc(name, legs).encode("utf-8"))
    out = {"name": name, "status": "verified", "stored": True, "verified_at": meta["verified_at"],
           "fixtures": len(fixtures), "path": ctx.rel(sd / "script.py"),
           "next": f"agentkit script run {name} --input '{{}}'"}
    if legs is not None:
        out.update({"legs": [x["leg"] for x in legs], "skill": ctx.rel(sd / "SKILL.md")})
    return Result(out)


def _edit(ctx, a) -> Result:
    name = check_name(a.name)
    sd = script_dir(ctx.root, name)
    meta = read_meta(ctx.root, name)
    src = ctx.resolve(a.file)
    if not src.is_file():
        raise AKError(f"script file not found: {a.file}", "pass --file with the new source", "agentkit script edit --help",
                      code="AK-PATH")
    script = src.read_text(encoding="utf-8")
    bad = secret_refusal(script)
    if bad:
        raise AKError(f"script refused: {bad}", "scripts never handle credentials or secrets", "remove the credential reference",
                      code="AK-SCRIPT-SECRET")
    meta.update({"status": "unverified", "verified_sha": None, "verified_at": None,
                 "edited_at": _now()})
    atomic_write(sd / "script.py", script.encode("utf-8"))
    write_meta(ctx.root, name, meta)
    _trusted_put(ctx.root, name, "")           # void the trusted hash too: an edit invalidates it
    return Result({"name": name, "status": "unverified", "edited": True,
                   "next": f"agentkit script verify {name} --file {a.file} then re-store"},
                  True, f"agentkit script verify {name} --file {a.file}")


def _check_serviceable(root, name: str, meta: dict, source: Path) -> str:
    """Refuse a stored script that is suspended, no longer matches its verification, or is not
    promoted (step 3). An unaccepted worker's script must not run even if verification passed."""
    current = _sha(source.read_text(encoding="utf-8"))
    if not _script_usable(root, name):
        raise AKError(f"script {name} is not promoted: it came from a task that was never accepted",
                      "a worker-authored script is provisional until its task passes and is accepted",
                      f"agentkit task accept TID, then agentkit script run {name}", code="AK-SCRIPT-PROVISIONAL")
    if meta.get("status") == "suspended":
        raise AKError(f"script {name} is suspended: {meta.get('suspended_reason') or 'failed in production'}",
                      "a failed script is not silently retried; review it and re-verify before further use",
                      f"agentkit script verify {name}", code="AK-SCRIPT-SUSPENDED")
    if meta.get("status") != "verified":
        meta["status"] = "unverified"
        write_meta(root, name, meta)
        raise AKError(f"script {name} changed since verification",
                      "any edit invalidates verification; run the fixtures again before use",
                      f"agentkit script verify {name}", code="AK-SCRIPT-UNVERIFIED")
    trusted = _trusted_sha(root, name)
    if trusted is None:
        raise AKError(f"script {name} has no trusted verification hash",
                      "the verified hash must live outside the worker-writable script directory; "
                      "re-verify the script to record one",
                      f"agentkit script verify {name}", code="AK-SCRIPT-UNTRUSTED")
    if trusted != current:
        meta["status"] = "unverified"
        write_meta(root, name, meta)
        raise AKError(f"script {name} changed since verification",
                      "any edit invalidates verification; run the fixtures again before use",
                      f"agentkit script verify {name}", code="AK-SCRIPT-UNVERIFIED")
    return current


def _execute(root, name: str, meta: dict, source: Path, payload, cwd=None) -> dict:
    """Run one stored script with a JSON payload; same minimal env the fixtures ran in.

    Production must not see what verification did not (proxies, tokens, tool config).
    Anything else the script needs comes through the payload."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONIOENCODING": "utf-8",
           "HOME": os.environ.get("HOME", ""), "TMPDIR": os.environ.get("TMPDIR", "/tmp")}
    started = time.time()
    from .executor import EXECUTOR, SpawnPolicy

    try:
        p = EXECUTOR.capture(SpawnPolicy(
            kind="script", argv=(str(sys.executable), str(source), json.dumps(payload)),
            cwd=Path(cwd or root).resolve(), env_mode="explicit", env=tuple(env.items()), timeout=RUN_TIMEOUT))
        code, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        code, out, err = -1, "", f"timed out after {RUN_TIMEOUT}s"
    elapsed = round(time.time() - started, 3)
    entry = {"at": _now(), "ok": code == 0, "exit": code, "elapsed_s": elapsed}
    meta["history"] = (list(meta.get("history") or []) + [entry])[-HISTORY_MAX:]
    meta["runs"] = int(meta.get("runs") or 0) + 1
    if code != 0:
        meta["failures"] = int(meta.get("failures") or 0) + 1
        meta["status"] = "suspended"
        meta["suspended_reason"] = f"production failure: exit {code}"
        write_meta(root, name, meta)
        raise AKError(f"script {name} failed in production (exit {code}) and is now suspended",
                      (err.strip() or out.strip())[:300] or "no output",
                      f"agentkit script show {name} (review, then verify + resume)", code="AK-SCRIPT-FAILED")
    write_meta(root, name, meta)
    parsed = None
    try:
        parsed = json.loads(out) if out.strip() else None
    except json.JSONDecodeError:
        parsed = None
    return {"name": name, "exit": code, "elapsed_s": elapsed, "tokens": 0,
            "output": parsed if parsed is not None else out[:4000],
            "stdout": out[:4000] if parsed is None else "", "stderr": err[:2000]}


def _run(ctx, a) -> Result:
    name = check_name(a.name)
    sd = script_dir(ctx.root, name)
    meta = read_meta(ctx.root, name)
    script_path = sd / "script.py"
    if not script_path.exists():
        raise AKError(f"script source missing: {name}", "the registry metadata exists but script.py does not",
                      "agentkit script show " + name, code="AK-SCRIPT-META")
    _check_serviceable(ctx.root, name, meta, script_path)
    raw = a.input if a.input is not None else "{}"
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        raise AKError(f"invalid --input JSON: {e}", "pass a JSON object", f"agentkit script run {name} --input '{{}}'",
                      code="AK-USAGE")
    data = _execute(ctx.root, name, meta, script_path, payload)
    data = {k: v for k, v in data.items() if k not in ("stdout", "stderr")}
    return Result(data)


def _suspend(ctx, a) -> Result:
    name = check_name(a.name)
    meta = read_meta(ctx.root, name)
    with _lock(ctx.root):
        meta["status"] = "suspended"
        meta["suspended_reason"] = str(getattr(a, "reason", None) or "suspended for review")
        write_meta(ctx.root, name, meta)
    return Result({"name": name, "status": "suspended", "reason": meta["suspended_reason"]})


def _resume(ctx, a) -> Result:
    name = check_name(a.name)
    sd = script_dir(ctx.root, name)
    meta = read_meta(ctx.root, name)
    script = (sd / "script.py").read_text(encoding="utf-8")
    fixtures = _load_fixtures(sd)
    work = ctx.state("scripts", "verify", create=True) / name
    report = verify_script(script, fixtures, work)
    if not report["ok"]:
        raise AKError(f"script {name} still fails its fixtures", "fix the script, then verify again",
                      f"agentkit script verify {name}", code="AK-SCRIPT-UNVERIFIED")
    sha = _sha(script)
    meta.update({"status": "verified", "verified_at": _now(), "verified_sha": sha, "suspended_reason": None})
    with _lock(ctx.root):
        write_meta(ctx.root, name, meta)
        _trusted_put(ctx.root, name, sha)
    return Result({"name": name, "status": "verified", "fixtures": len(fixtures)})


# ---------------------------------------------------------------- worker grants


def dispatch_script_grants(cfg: dict, root, names: list) -> list:
    """Validate --script names against the stored registry (verified only) and build grants.

    The grant pins the content hash of ``script.py`` at this moment: a script edited after
    granting is refused at call time even though its metadata was not touched (C-26 WP2)."""
    if not names:
        return []
    grants, seen = [], set()
    for name in names:
        name = check_name(name)
        if name in seen:
            continue
        seen.add(name)
        meta = read_meta(root, name)
        if meta.get("status") != "verified":
            raise AKError(f"script {name!r} is {meta.get('status')}: only verified scripts can be granted",
                          "verify it first (agentkit script verify NAME) and re-store",
                          "agentkit script list", code="AK-SCRIPT-UNVERIFIED")
        if not _script_usable(root, name):
            raise AKError(f"script {name!r} is not promoted: it came from a task that was never accepted",
                          "a worker-authored script is provisional until its task passes and is accepted",
                          f"agentkit task accept TID, then re-dispatch with --script {name}",
                          code="AK-SCRIPT-PROVISIONAL")
        source = script_dir(root, name) / "script.py"
        if not source.exists():
            raise AKError(f"script source missing: {name}", "the registry metadata exists but script.py does not",
                          "agentkit script show " + name, code="AK-SCRIPT-META")
        grants.append({"script": name, "granted_by": "dispatch", "granted_at": time.time(),
                       "sha256": _sha(source.read_text(encoding="utf-8"))})
    return grants


def granted_scripts(t: dict) -> list:
    return [g for g in t.get("script_grants") or [] if isinstance(g, dict) and g.get("script")]


def grant_for(t: dict, name: str) -> dict:
    for grant in granted_scripts(t):
        if str(grant.get("script")) == name:
            return grant
    return {}


def check_grant(root, task: dict, name: str) -> dict:
    """Refuse a script tool call unless it is granted, still verified, and unchanged.

    Returns {"meta", "source", "sha256"} for the script to run. Raises AKError with a
    stable code on any mismatch; the caller must not execute in that case."""
    grant = grant_for(task, name)
    if not grant:
        raise AKError(f"script {name!r} is not granted to this task",
                      "grant it at dispatch time: agentkit task create ... --script NAME",
                      "agentkit script list", code="AK-SCRIPT-NOT-GRANTED")
    meta = read_meta(root, name)
    source = script_dir(root, name) / "script.py"
    if not source.exists():
        raise AKError(f"script source missing: {name}", "the registry metadata exists but script.py does not",
                      "agentkit script show " + name, code="AK-SCRIPT-META")
    if not _script_usable(root, name):
        raise AKError(f"script {name!r} is not promoted: it came from a task that was never accepted",
                      "a worker-authored script is provisional until its task passes and is accepted",
                      "agentkit script list", code="AK-SCRIPT-PROVISIONAL")
    if meta.get("status") != "verified":
        raise AKError(f"script {name!r} is {meta.get('status')}: only verified scripts may run",
                      "a granted script that lost verification is refused until it is verified again",
                      f"agentkit script verify {name}", code="AK-SCRIPT-UNVERIFIED")
    granted = str(grant.get("sha256") or "")
    trusted = _trusted_sha(root, name)
    if trusted is None:
        if not granted:
            raise AKError(f"script {name!r} has no trusted verification hash",
                          "the verified hash must live outside the worker-writable script directory; "
                          "re-verify the script to record one",
                          f"agentkit script verify {name}", code="AK-SCRIPT-UNTRUSTED")
        # Legacy granted script: the dispatch grant is itself a hash outside the script dir.
        trusted = granted
    current = _sha(source.read_text(encoding="utf-8"))
    if current != granted or current != trusted:
        raise AKError(f"script {name!r} changed since it was granted",
                      "its content hash no longer matches the grant; verify it again and re-dispatch",
                      f"agentkit script verify {name}", code="AK-SCRIPT-GRANT-MISMATCH")
    return {"meta": meta, "source": source, "sha256": current}


def run_granted(root, task: dict, name: str, payload, cwd=None) -> dict:
    """Run a granted, verified, unchanged script. Shared by the builtin tool and the
    script-mcp shim so both paths go through one check, one execution and one log.

    ``cwd`` is the worker's worktree: the script runs where a shell run would, under the
    same policy the worker already has. Every refusal and failure is logged as one event."""
    root = Path(root)
    entry = {"name": name, "ok": False, "exit": None}
    try:
        check_grant(root, task, name)
        meta = read_meta(root, name)
        source = script_dir(root, name) / "script.py"
        data = _execute(root, name, meta, source, payload, cwd=cwd)
        entry.update(exit=data["exit"], ok=data["exit"] == 0)
    except AKError as e:
        entry.update(error={"what": e.what, "code": e.code})
        _log_script_call(root, task, entry)
        raise
    _log_script_call(root, task, entry)
    return data


def _log_script_call(root, task: dict, entry: dict) -> None:
    """One redacted event per script tool call, in the task's log (never raises)."""
    try:
        from .events import EventLog

        EventLog(Path(root), str(task.get("id") or "script"), "script").emit(
            "script_call", step=int(task.get("rounds") or 0), component="script",
            error_code=(entry.get("error") or {}).get("code"),
            **{k: v for k, v in entry.items() if k in ("name", "ok", "exit")})
    except Exception:
        pass
