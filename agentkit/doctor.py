# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""M-18 doctor and M-11 direct-mode `task` stub."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile

from . import __version__
from .config import config_problems, model_configured, saved_credentials_allowed, user_config_path
from .core import Ctx, Result


def _check(name, ok, value, fix=None):
    d = {"name": name, "ok": bool(ok), "value": value}
    if not ok and fix:
        d["fix"] = fix
    return d


def _isolation_value(report: dict) -> str:
    tiers = ",".join(f"{t['tier']}={'ok' if t['available'] else t['status']}" for t in report["tiers"])
    sel = report["selected"] or "none"
    return f"mode={report['mode']}, selected={sel}, enforced={str(report['enforced']).lower()}; {tiers}"


def _envelope_value(env: dict) -> str:
    host = f"{env['host_mib']} MiB/{env['host_cpus']} cpus" if env["host_mib"] or env["host_cpus"] else "host unknown"
    head = f"host {host}, reserve {env['reserve_mib']} MiB; write={env['write']}, readonly={env['readonly']}"
    zero = [r for r, n in ((env["write_reason"], env["write"]), (env["readonly_reason"], env["readonly"])) if not n]
    return head + (f"; {zero[0]}" if zero else "")


def cmd_doctor(ctx: Ctx, a) -> Result:
    checks = []
    checks.append(_check("version", True, f"agentkit {__version__}, python {sys.version.split()[0]}"))
    py_ok = sys.version_info >= (3, 10)
    checks.append(_check("python>=3.10", py_ok, sys.version.split()[0], "install Python 3.10+"))
    git = shutil.which("git")
    gv = ""
    if git:
        try:
            gv = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            git = None
    checks.append(_check("git", bool(git), gv or "not found",
                         "install git (apt install git / brew install git); without it verify uses a temp copy and checkpoints still work"))
    checks.append(_check("git_repo", ctx.is_git, str(ctx.root),
                         "optional: `git init` gives verify a clean worktree; direct mode works without it"))
    try:
        d = ctx.state("state")
        with tempfile.NamedTemporaryFile(dir=d, delete=True):
            pass
        w_ok, w_val = True, f"{ctx.root}/.agentkit writable"
    except OSError as e:
        w_ok, w_val = False, str(e)[:120]
    checks.append(_check("write_permission", w_ok, w_val, "run in a directory you own, or pass --root DIR"))
    du = shutil.disk_usage(str(ctx.root))
    free_mb = du.free // (1024 * 1024)
    checks.append(_check("disk_space", free_mb >= 500, f"{free_mb} MB free", "free at least 500 MB (logs/checkpoints live in .agentkit/)"))
    from .symbols import treesitter_available

    ts = treesitter_available()
    checks.append(_check("tree_sitter", ts, "available" if ts else "unavailable (regex/plain-text fallback)",
                         "pip install tree-sitter-language-pack (needs network once to fetch grammars)"))
    rg = shutil.which("rg")
    checks.append(_check("ripgrep", bool(rg), rg or "not found (built-in Python search used)",
                         "optional: install ripgrep for fast search on big repos"))
    model = model_configured(ctx.config)
    checks.append(_check("model_config", model, "configured" if model else "none -> direct mode",
                         "optional: direct mode needs no model; for dispatch: agentkit model add NAME --base-url URL --key-env VAR"))
    from . import sandbox

    smode = sandbox.mode(ctx.config)
    savail = sandbox.available() if os.name == "posix" and smode not in ("off", "policy") else False
    try:
        network_label = sandbox.network_label(ctx.config)
        network_ok = not (smode == "policy" and sandbox.restricted_network(ctx.config))
        if not network_ok:
            network_label = "policy requires shared network; isolated/allowlist needs bubblewrap"
    except ValueError as e:
        network_label, network_ok = str(e), False
    checks.append(_check("sandbox", smode in ("off", "policy") or savail,
                         f"mode={smode}, bubblewrap={'available' if savail else 'unavailable'}, network={network_label}",
                         "install bubblewrap, use [sandbox] mode=policy for explicit no-jail execution, or mode=off for tests"))
    checks.append(_check("sandbox_network_policy", network_ok, network_label,
                         "use true, false, or an array of bare hostnames/IP addresses"))
    # S2: acceptance checks are executed by this process, not by the worker. Say how they are
    # isolated, so policy mode's remaining exposure is stated rather than assumed.
    from . import verify as _verify

    checks.append(_check("check_isolation", True, _verify.check_isolation_note(smode),
                         "use [sandbox] mode=auto/required (bubblewrap) for a process jail around checks"))
    # C-26 WP6: real isolation probes (never trust `which`) and the group resource envelope.
    from . import isolation

    probe = not getattr(a, "no_probe", False)
    report = isolation.isolation_report(ctx.config, probe=probe)
    for tier in report["tiers"]:
        checks.append(_check(f"isolation:{tier['tier']}", tier["available"],
                             isolation.tier_line(tier),
                             "install bubblewrap or Docker; mode=policy is an explicit no-jail tier"))
    checks.append(_check("isolation", report["error"] is None,
                         _isolation_value(report), report["error"] or
                         "install bubblewrap or Docker for an enforced tier; mode=policy is no-jail"))
    host_mib = isolation.host_mem_mib()
    host_cpus = isolation.host_cpus()
    env = isolation.envelope(host_mib, host_cpus, ctx.config.get("groups"))
    checks.append(_check("resources", env["write"] > 0 or env["readonly"] > 0, _envelope_value(env),
                         "raise [groups] max_parallel or run on a larger host; workers still start, "
                         "they are just not capped"))
    from . import codeintel
    from .backends import (claude_code_available, claude_code_config, codex_available, codex_config,
                           cursor_available, cursor_config, opencode_available, opencode_config, qoder_available,
                           qoder_config, qoder_config_dir)

    saved_allowed = saved_credentials_allowed(ctx.config)
    checks.append(_check("saved_credentials", True,
                         "user opt-in enabled" if saved_allowed else
                         f"disabled (API keys/PAT only); opt in via {user_config_path()}"))
    if codex_config(ctx.config):
        cavail = codex_available(ctx.config)
        checks.append(_check("codex_backend", cavail, "configured" if cavail else "not found",
                             "set workers.codex.command or install Codex CLI"))
    if opencode_config(ctx.config):
        oavail = opencode_available(ctx.config)
        checks.append(_check("opencode_backend", oavail, "configured" if oavail else "not found",
                             "set workers.opencode.command or install OpenCode v1 CLI"))
    if qoder_config(ctx.config):
        qavail = qoder_available(ctx.config)
        qdir = qoder_config_dir(ctx.config, ctx.root)
        qcfg = qoder_config(ctx.config)
        qkey = str(qcfg.get("key_env") or "")
        has_pat = bool(os.environ.get("QODER_PERSONAL_ACCESS_TOKEN"))
        has_key = bool(qkey and os.environ.get(qkey)) or has_pat
        if qkey and not has_key:
            auth = "dedicated PAT missing"
        else:
            auth = "PAT" if has_key else "saved login approved" if saved_allowed else "saved login disabled"
        ready = has_key or (not qkey and saved_allowed)
        if not qavail:
            qfix = "set workers.qoder.command or install Qoder CLI"
        elif qkey and not has_key:
            qfix = f"export {qkey}=... or set QODER_PERSONAL_ACCESS_TOKEN"
        elif not ready:
            qfix = f"set QODER_PERSONAL_ACCESS_TOKEN or enable [security] allow_saved_credentials=true in {user_config_path()}"
        else:
            qfix = None
        checks.append(_check("qoder_backend", qavail and ready,
                             f"configured; {auth}; directory {qdir}" if qavail else "not found", qfix))
    if cursor_config(ctx.config):
        cavail = cursor_available(ctx.config)
        checks.append(_check("cursor_backend", cavail, "configured; CURSOR_API_KEY required" if cavail else "not found",
                             "set workers.cursor.command, install Cursor CLI, then set CURSOR_API_KEY"))
    if claude_code_config(ctx.config):
        aavail = claude_code_available(ctx.config)
        akey = str(claude_code_config(ctx.config).get("key_env") or "")
        if akey and not os.environ.get(akey):
            afix = f"export {akey}=..."
        elif akey:
            afix = None
        else:
            afix = "optional: set workers.claude_code.key_env or use the Claude Code CLI's own saved login"
        checks.append(_check("claude_code_backend", aavail,
                             "configured" + (f"; {akey} required" if akey else "; CLI saved login") if aavail else "not found",
                             "set workers.claude_code.command or install Claude Code CLI" if not aavail else afix))
    ccfg = ctx.config.get("codeintel") or {}
    cmode = codeintel._backend(ccfg)
    checks.append(_check("codeintel", cmode != "xerj" or codeintel.xerj_available(ccfg),
                         f"backend={cmode}, xerj={'available' if codeintel.xerj_available(ccfg) else 'not found'}",
                         "optional: install xerj or set codeintel.xerj_path; builtin search remains available"))
    for language in sorted((ccfg.get("lsp") or {}).keys()):
        available = codeintel.lsp_available(ccfg, language)
        checks.append(_check(f"lsp:{language}", available, "configured" if available else "not found",
                             f"install the server or fix [codeintel.lsp.{language}] command"))
    from .models import ChatClient, ModelError, all_models

    for m in all_models(ctx.config).values():
        key_ok = (not m.key_env) or bool(os.environ.get(m.key_env))
        limit = str(m.context_limit) if m.context_limit else "unknown"
        val = (f"{m.model_id} @ {m.base_url} ({m.tier}); context_limit={limit}; "
               f"context_budget={m.context_budget}{' (default)' if m.context_budget_defaulted else ''}") + ("" if key_ok else f"; ${m.key_env} not set")
        fix = f"export {m.key_env}=...  (the key is read from this variable; never put it in config)"
        if key_ok and getattr(a, "online", False):
            try:
                ChatClient(m, retries=0, capacity_retries=0).chat([{"role": "user", "content": "Reply: ok"}], timeout=30, max_tokens=8)
                val += "; reachable"
            except ModelError as e:
                key_ok, fix = False, f"agentkit model test {m.name}  ({e.kind})"
                val += f"; {e.kind}"
        elif key_ok:
            val += "; connectivity: run `agentkit doctor --online` or `agentkit model test`"
        checks.append(_check(f"model:{m.name}", key_ok, val, fix))
    problems = config_problems(ctx.config)
    checks.append(_check("config_values", not problems, "valid" if not problems else "; ".join(problems),
                         "edit .agentkit/config.toml"))
    if ctx.config.get("_error"):
        checks.append(_check("config_parse", False, ctx.config["_error"][:160], "fix the TOML syntax in .agentkit/config.toml"))
    external = bool(codex_config(ctx.config) or opencode_config(ctx.config) or qoder_config(ctx.config)
                    or cursor_config(ctx.config) or claude_code_config(ctx.config))
    dispatch = (bool(model) or external) and os.name == "posix"
    by_name = {check["name"]: check for check in checks}
    direct_required = {"python>=3.10", "write_permission", "disk_space", "config_parse", "config_values"}
    direct_ready = all(check["ok"] for check in checks if check["name"] in direct_required)
    worker_ready = any(by_name.get(f"model:{name}", {}).get("ok", False) for name in all_models(ctx.config))
    for backend, table in (("codex", codex_config(ctx.config)), ("opencode", opencode_config(ctx.config)),
                           ("qoder", qoder_config(ctx.config)), ("cursor", cursor_config(ctx.config)),
                           ("claude_code", claude_code_config(ctx.config))):
        if table:
            worker_ready = worker_ready or by_name.get(f"{backend}_backend", {}).get("ok", False)
    dispatch_ready = bool(dispatch and direct_ready and worker_ready and
                          by_name.get("sandbox", {}).get("ok", False) and
                          by_name.get("sandbox_network_policy", {}).get("ok", False))
    mode = "dispatch" if dispatch else "direct"
    healthy = dispatch_ready if dispatch else direct_ready
    return Result({"healthy": healthy, "healthy_for": mode, "direct_ready": direct_ready,
                   "dispatch_ready": dispatch_ready, "mode": mode, "checks": checks})


_ = os
