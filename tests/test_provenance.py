# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural step 3: one provenance/trust record for every persistent worker output.

The point of this file is the structural teeth, in the same spirit as ``tests/test_executor.py``:

* Every write site that lands worker output in a *persistent* store (memory entries, memory
  pages, group scratchpad, sedimented script registry) must, from its own call graph, reach a
  ``provenance.record`` call. A new output-kind writer that forgets to record provenance fails
  the inventory; adding a store means making a conscious decision -- route it through
  ``provenance.record`` or justify an allowlist line.
* ``provenance.promote`` and ``provenance.revoke`` are called from exactly one production seam
  (``tasks.learn``, invoked by ``tasks.decide``); any other call site fails unless allowlisted
  with a reason.
* Trust is born structurally, moves only through a closed table, and ``promote``/``revoke`` are
  idempotent so a crash mid-``decide`` heals on the next run.
* The reject path is proven end to end: provisional memory + scratchpad + script from a
  rejected task reach no prompt, dispatch or reuse afterwards.
* Legacy entries (no record) stay recallable / usable; nothing is silently dropped.

The file must fail on the pristine 0.3.5 tree: ``agentkit.provenance`` does not exist there, so
every test errors at import.
"""
from __future__ import annotations

import ast
import collections
import json
from pathlib import Path

import pytest

from agentkit import evidence as E
from agentkit import memory, provenance, scratchpad as S, scripts, tasks
from agentkit.core import AKError, Ctx

ROOT = Path(__file__).resolve().parent.parent
AGENTKIT = ROOT / "agentkit"

# ---------------------------------------------------------------- inventory: output writers

# Store-handle tokens: a write whose path is built from one of these lands *persistent worker
# output*. The handles are module-scoped so an unrelated generic path helper in a runtime-state
# module (checkpoint, plans, toolcat) is not mistaken for worker output. A genuinely new output
# store introduces a new handle: add it here (the conscious decision this test forces) or the
# new writer escapes the scan.
GLOBAL_STORE_TOKENS = (
    "_memory_path",      # memory/<id>.md          (memory.py)
    "_pages_dir",        # memory/pages/<id>.md    (memory.py)
    "script_dir",        # scripts/<name>/script.py (+ fixtures)
    "_meta_path",        # scripts/<name>/meta.json
    "scratchpad.json",   # the group scratchpad store
    "_store_path",       # provenance.json          (provenance.py, the ledger itself)
)
# scratchpad builds its store path through a local ``_path(gdir)`` helper, so within that module
# any atomic_write is a pad write.
MODULE_EXTRA_TOKENS = {"scratchpad.py": ("_path(",)}

# Write primitives: the only way these modules persist bytes.
WRITE_ATTRS = {"atomic_write", "write_text"}

# Reviewed sites that write persistence but are NOT an entry point for worker output (low-level
# primitives covered by a recording entry point, or owner/curator-derived data) -- whoever adds a
# new writer must make this conscious decision or fail the inventory.
WRITE_ALLOWLIST = {
    ("provenance.py", "_save"): "the provenance store is the trust ledger, not worker output",
    ("memory.py", "write_page"): "pages are curator-derived project summaries, not raw worker output",
    ("scratchpad.py", "_save"): "low-level pad save; absorb() records provenance for every entry it adds",
    ("scripts.py", "write_meta"): "metadata write; _store records the script provenance and callers do not add entries",
    ("scripts.py", "_write_script"): "source+fixtures write; _store records the script provenance",
    ("scripts.py", "_edit"): "rewrites an already-recorded script's source and marks it unverified; trust is unchanged",
}


def _function_nodes(source: str, name: str = "<source>") -> dict:
    """``{qualified name: FunctionDef}`` for one module source (classes included as a prefix)."""
    tree = ast.parse(source, filename=name)
    out: dict = {}

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.stack: list = []

        def _enter(self, node):
            out[".".join(self.stack + [node.name])] = node
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_FunctionDef = _enter
        visit_AsyncFunctionDef = _enter

        def visit_ClassDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

    Visitor().visit(tree)
    return out


def _direct_calls(node) -> set:
    """Names of functions a node calls (bare name or attribute); the same-module graph."""
    names = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name):
                names.add(f.id)
            elif isinstance(f, ast.Attribute):
                names.add(f.attr)
    return names


def _reaches(funcs: dict, start: str, target_attr: str, target_owner: str) -> bool:
    """Does ``start`` reach a call ``<target_owner>.<target_attr>(...)`` in its same-module graph?"""
    callgraph = {q: _direct_calls(node) for q, node in funcs.items()}
    see, seen = collections.deque([start]), set()
    while see:
        q = see.popleft()
        if q in seen or q not in funcs:
            continue
        seen.add(q)
        for n in ast.walk(funcs[q]):
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute) and f.attr == target_attr \
                        and isinstance(f.value, ast.Name) and f.value.id == target_owner:
                    return True
        for callee in callgraph.get(q, ()):
            if callee in funcs and callee not in seen:
                see.append(callee)
    return False


def _write_sites(source: str, module: str) -> list:
    """``(module, qualified function, lineno, target text)`` for every store-token write site."""
    text = source
    tree = ast.parse(text, filename=module)
    funcs = _function_nodes(source, module)
    tokens = GLOBAL_STORE_TOKENS + MODULE_EXTRA_TOKENS.get(module, ())
    sites: list = []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.stack: list = []
            self.assigns: list = []

        def _enter(self, node):
            self.stack.append(node.name)
            self.assigns.append({})
            self.generic_visit(node)
            self.assigns.pop()
            self.stack.pop()

        visit_FunctionDef = _enter
        visit_AsyncFunctionDef = _enter

        def visit_ClassDef(self, node):
            self.stack.append(node.name)
            self.assigns.append({})
            self.generic_visit(node)
            self.assigns.pop()
            self.stack.pop()

        def visit_Assign(self, node):
            if self.assigns:
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        self.assigns[-1][t.id] = ast.get_source_segment(text, node.value) or ""
            self.generic_visit(node)

        def _expand(self, expr: str, depth: int = 0) -> str:
            if depth > 3:
                return expr
            out = expr
            for nm, val in (self.assigns[-1] if self.assigns else {}).items():
                if nm in expr:
                    out += " " + self._expand(val, depth + 1)
            return out

        def visit_Call(self, node):
            f = node.func
            attr = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if attr in WRITE_ATTRS and node.args and self.assigns:
                target = ast.get_source_segment(text, node.args[0]) or ""
                if any(tok in self._expand(target) for tok in tokens):
                    sites.append((module, ".".join(self.stack), node.lineno, target[:60]))
            self.generic_visit(node)

    Visitor().visit(tree)
    return sites, funcs


def _scan_repo() -> tuple:
    sites, funcs_by_module = [], {}
    for path in sorted(AGENTKIT.glob("*.py")):
        found, funcs = _write_sites(path.read_text(encoding="utf-8"), path.name)
        sites.extend(found)
        funcs_by_module[path.name] = funcs
    return sites, funcs_by_module


def test_inventory_every_store_write_reaches_provenance():
    """The structural teeth: a store write with no path to provenance.record must fail."""
    sites, funcs_by_module = _scan_repo()
    assert sites, "the store-write scan found nothing -- the detector itself broke"
    offenders = []
    for module, qualname, lineno, target in sites:
        if (module, qualname) in WRITE_ALLOWLIST:
            continue
        if not _reaches(funcs_by_module[module], qualname, "record", "provenance"):
            offenders.append(f"{module}:{lineno} {qualname} -> writes {target!r} without provenance.record")
    assert not offenders, ("persistent worker-output writes that never record provenance:\n  "
                           + "\n  ".join(offenders))


def test_inventory_flags_a_synthetic_output_writer():
    """Sabotage: a new output writer in a real store module, with no provenance, must be flagged."""
    dummy = (
        "from .core import atomic_write\n"
        "def _dummy_writer(ctx, mid, body):\n"
        "    atomic_write(_memory_path(ctx, mid), body.encode())\n"
    )
    sites, funcs = _write_sites(dummy, "memory.py")
    assert sites, "the synthetic writer was not detected as a store write"
    assert not _reaches(funcs, "_dummy_writer", "record", "provenance")
    assert ("memory.py", "_dummy_writer") not in WRITE_ALLOWLIST


def test_allowlist_entries_are_real_and_justified():
    """A stale allowlist line hides a deleted site and would cover a future one: refuse both."""
    sites, _funcs = _scan_repo()
    real = {(m, q) for m, q, _l, _t in sites}
    stale = [f"{m}#{q}" for (m, q) in WRITE_ALLOWLIST if (m, q) not in real]
    assert not stale, f"allowlist entries that no longer correspond to a write site: {stale}"
    for (m, q), why in WRITE_ALLOWLIST.items():
        assert why.strip(), f"{m}#{q} needs a one-line justification"


# ---------------------------------------------------------------- inventory: promote seam

# The single production seam that may promote/revoke: tasks.learn, called by tasks.decide.
PROMOTE_SITES = {
    ("tasks.py", "learn", "promote"): "the acceptance gate: decide() -> learn() -> promote()",
    ("tasks.py", "learn", "revoke"): "the rejection gate: decide() -> learn() -> revoke()",
}


def _promote_call_sites() -> list:
    """``(module, qualified function, which)`` for every provenance.promote/revoke call site."""
    sites = []
    for path in sorted(AGENTKIT.glob("*.py")):
        funcs = _function_nodes(path.read_text(encoding="utf-8"), path.name)
        for qualname, node in funcs.items():
            for n in ast.walk(node):
                if isinstance(n, ast.Call):
                    f = n.func
                    if isinstance(f, ast.Attribute) and f.attr in ("promote", "revoke") \
                            and isinstance(f.value, ast.Name) and f.value.id == "provenance":
                        sites.append((path.name, qualname, f.attr))
    return sites


def test_promote_and_revoke_are_called_only_at_the_acceptance_seam():
    """Promote/revoke outside the one decide() seam defeats 'untrusted until accepted'."""
    offenders = [f"{m}#{q} -> provenance.{w}"
                 for (m, q, w) in _promote_call_sites() if (m, q, w) not in PROMOTE_SITES]
    assert not offenders, ("provenance.promote/revoke called outside the acceptance seam:\n  "
                           + "\n  ".join(offenders))


def test_the_seam_allowlist_names_real_call_sites():
    real = set(_promote_call_sites())
    stale = [f"{m}#{q}.{w}" for (m, q, w) in PROMOTE_SITES if (m, q, w) not in real]
    assert not stale, f"seam allowlist entries with no real call site: {stale}"


def test_decide_is_the_one_gate_that_reaches_learn():
    """``tasks.decide`` must call ``learn``; ``learn`` is where the one promote lives.

    Read from source text (not ``inspect.getsource``) so a monkeypatched/cloned function in
    another test's state cannot make this assertion vacuous.
    """
    tasks_src = (AGENTKIT / "tasks.py").read_text(encoding="utf-8")
    tree = ast.parse(tasks_src, filename="tasks.py")
    funcs = _function_nodes(tasks_src, "tasks.py")
    decide_src = ast.get_source_segment(tasks_src, funcs["decide"]) or ""
    assert "learn(root, t, accepted=bool(accept)" in decide_src
    # and groups/plans must not call learn themselves (decide is the seam)
    for module in ("groups.py", "plans.py"):
        src = (AGENTKIT / module).read_text(encoding="utf-8")
        mod_funcs = _function_nodes(src, module)
        step_src = ast.get_source_segment(src, mod_funcs["step"]) or ""
        assert "learn(" not in step_src, module


# ---------------------------------------------------------------- record shape + birth


def test_record_shape_is_the_brief_one():
    ctx = _ctx()
    rec = provenance.record(ctx, "memory", "m1", origin_task="tabc123", origin_actor="worker")
    assert set(rec) >= {"id", "kind", "key", "origin_task", "origin_actor", "trust",
                        "created", "promoted_by", "promoted_at", "events"}
    assert rec["kind"] == "memory" and rec["origin_task"] == "tabc123"
    assert rec["trust"] == provenance.PROVISIONAL and rec["promoted_by"] is None


def test_worker_output_is_born_provisional_and_owner_output_promoted():
    ctx = _ctx()
    assert provenance.record(ctx, "scratchpad", origin_actor="worker")["trust"] == "provisional"
    assert provenance.record(ctx, "memory", "x", origin_actor="system")["trust"] == "promoted"
    assert provenance.record(ctx, "script", "y", origin_actor="human")["trust"] == "promoted"


def test_a_flag_never_widens_birth_trust():
    """A caller asking for a promoted worker item (or a provisional owner item) is refused."""
    ctx = _ctx()
    for kind, actor, trust in (("memory", "worker", "promoted"), ("script", "system", "provisional"),
                               ("scratchpad", "human", "provisional")):
        with pytest.raises(AKError) as e:
            provenance.record(ctx, kind, "k", origin_actor=actor, trust=trust)
        assert e.value.code == "AK-PROVENANCE"
    # nothing was written by a refused birth
    assert provenance.index(ctx) == {}


def test_unknown_kind_and_actor_are_refused_before_any_write():
    ctx = _ctx()
    with pytest.raises(AKError) as e:
        provenance.record(ctx, "not-a-kind", "k")
    assert e.value.code == "AK-PROVENANCE"
    with pytest.raises(AKError) as e:
        provenance.record(ctx, "memory", "k", origin_actor="robot")
    assert e.value.code == "AK-PROVENANCE"
    assert provenance.index(ctx) == {}


# ---------------------------------------------------------------- the closed trust table


def test_illegal_trust_transitions_raise_before_any_write():
    """promoted -> promoted is a no-op; revoked -> * has no edge; the table refuses them."""
    ctx = _ctx()
    provenance.record(ctx, "memory", "a", origin_actor="worker")
    provenance.promote(ctx, "tabc", actor="system")            # nothing of task tabc, no-op
    # promote an unknown task is a no-op, not an error
    assert provenance.promote(ctx, "tabc", actor="system") == []
    # a promoted record cannot be moved to revoked by the system seat (human-only retraction)
    ctx2 = _ctx()
    provenance.record(ctx2, "memory", "b", origin_actor="worker", origin_task="tabc")
    provenance.promote(ctx2, "tabc", actor="system")
    with pytest.raises(AKError) as e:
        provenance.check("promoted", "provisional", "human")
    assert e.value.code == "AK-PROVENANCE"
    with pytest.raises(AKError) as e:
        provenance.check("revoked", "promoted", "human")
    assert e.value.code == "AK-PROVENANCE"
    assert provenance.revoke(ctx2, "tabc", actor="system") == []  # no provisional target; promoted survives


def test_promotion_records_the_seat():
    ctx = _ctx()
    provenance.record(ctx, "memory", "m", origin_actor="worker", origin_task="tabc")
    provenance.promote(ctx, "tabc", actor="human")
    rec = provenance.get(ctx, "memory", "m")
    assert rec["trust"] == "promoted" and rec["promoted_by"] == "human"
    assert rec["promoted_at"] and rec["events"][-1]["actor"] == "human"


# ---------------------------------------------------------------- idempotency


def test_promote_and_revoke_are_idempotent():
    ctx = _ctx()
    provenance.record(ctx, "memory", "m", origin_actor="worker", origin_task="tabc")
    moved = provenance.promote(ctx, "tabc", actor="system")
    assert moved == ["memory:m"]
    assert provenance.promote(ctx, "tabc", actor="system") == []      # second run moves nothing
    assert provenance.trust(ctx, "memory", "m") == "promoted"

    ctx2 = _ctx()
    provenance.record(ctx2, "memory", "r", origin_actor="worker", origin_task="tdef")
    assert provenance.revoke(ctx2, "tdef", actor="system") == ["memory:r"]
    assert provenance.revoke(ctx2, "tdef", actor="system") == []
    assert provenance.trust(ctx2, "memory", "r") == "revoked"


def test_legacy_entries_without_a_record_become_provisional_after_migration():
    ctx = _ctx()
    # Old assertion said an unrecorded output stays usable forever. That was the default-allow
    # defect: after the one-shot migration there is no way to tell a new unrecorded output from
    # old history, so unrecorded must mean provisional. Discoverable legacy outputs are
    # migrated to explicit records instead (see test_default_deny.py).
    assert provenance.get(ctx, "memory", "never-written") is None
    assert provenance.usable(ctx, "memory", "never-written") is False
    assert provenance.usable_pid(ctx, None) is False
    assert provenance.usable_pid(ctx, "memory:dangling") is False


# ---------------------------------------------------------------- memory gate reads trust


def test_memory_recall_reads_provenance_trust_not_only_the_front_matter():
    ctx = _ctx()
    memory.add(ctx, "worker learned this", "from a task", "lessons", mid="prov", provisional=True, task="tabc")
    m = memory.get(ctx, "prov")
    assert m.get("provisional") is True
    assert memory.recallable(m, ctx) is False
    # a record born provisional (mirror lost) is still refused through the record alone
    m2 = dict(m)
    m2.pop("provisional", None)
    provenance.record(ctx, "memory", "prov", origin_task="tabc", origin_actor="worker")
    assert memory.recallable(m2, ctx) is False
    # promoting makes it recallable, and the mirror is cleared
    provenance.promote(ctx, "tabc", actor="system")
    assert memory.recallable(memory.get(ctx, "prov"), ctx) is True
    assert memory.get(ctx, "prov").get("provisional") is None


def test_legacy_memory_without_provenance_is_recallable():
    ctx = _ctx()
    # an entry written straight to disk (pre-provenance history)
    p = ctx.root / ".agentkit" / "memory" / "old.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\nid: \"old\"\ntitle: \"old lesson\"\ncategory: \"lessons\"\n---\nkept\n", encoding="utf-8")
    assert provenance.get(ctx, "memory", "old") is None
    assert memory.recallable(memory.get(ctx, "old"), ctx) is True


# ---------------------------------------------------------------- the reject path, end to end


def _repo_with_task(tmp_path, tid="t123abc", verdict="pass"):
    root = tmp_path / "repo"
    (root / ".agentkit" / "tasks" / tid).mkdir(parents=True)
    (root / ".agentkit" / "tasks" / tid / "report.json").write_text(
        json.dumps({"verdict": verdict, "suspicious": [], "changed": ["M calc.py"]}), encoding="utf-8")
    t = {"id": tid, "status": "done", "verdict": verdict, "accepted": False, "model": "fake",
         "type": "bugfix", "goal": "fix add", "rounds": 1, "tokens": 10,
         "branch": f"agentkit/{tid}", "worktree": f".agentkit/worktrees/{tid}", "base": "HEAD"}
    tasks.save(root, t)
    return Ctx(root=root, cwd=root, config={}), root, t


def test_rejected_task_leaves_no_provisional_memory_scratchpad_or_script_reachable(tmp_path):
    ctx, root, t = _repo_with_task(tmp_path)
    tid = t["id"]
    # 1) provisional memory from the unaccepted run
    memory.add(ctx, "learned", "body", "lessons", mid=f"outcome-{tid}", provisional=True, task=tid, source="auto")
    # 2) provisional scratchpad entry from the same task
    gdir = tmp_path / "group"
    S.absorb(gdir, [{"file": "calc.py", "line": 2, "claim": "add subtracts"}], cap=800, root=root,
             source="w", origin_task=tid, origin_actor="worker", ctx=root)
    # 3) provisional script from the same task (worker-authored, not accepted)
    sname = "health"
    sd = root / ".agentkit" / "scripts" / sname
    sd.mkdir(parents=True)
    (sd / "script.py").write_text("print('{}')\n", encoding="utf-8")
    (sd / "meta.json").write_text(json.dumps({"name": sname, "status": "verified", "source_tasks": [tid],
                                              "verified_sha": "x"}), encoding="utf-8")
    scripts._record_origin(ctx, scripts.read_meta(root, sname))
    assert provenance.trust(ctx, "script", sname) == "provisional"

    # everything is available while provisional via the direct read path but gated out
    assert memory.recallable(memory.get(ctx, f"outcome-{tid}"), ctx) is False
    # the prompt builder never carries it: pack only ever sees recallable entries
    from agentkit import pack as P

    mems = [m for m in memory.load_all(ctx) if memory.recallable(m, ctx)]
    assert all(m["id"] != f"outcome-{tid}" for m in mems)
    pack, stale = S.select(gdir, root, "fix add", [], cap=800)
    assert pack is None and stale and "provisional" in stale[0]["reason"]
    # a dispatch-level grant is refused because the script is not promoted
    with pytest.raises(AKError) as e:
        scripts.dispatch_script_grants({}, root, [sname])
    assert e.value.code == "AK-SCRIPT-PROVISIONAL"

    # reject -> revoke everything provisional for this task
    t.update(rejected=True)
    tasks.save(root, t)
    tasks.learn(root, t, accepted=False, actor="human")

    # 1) memory file removed
    with pytest.raises(AKError):
        memory.get(ctx, f"outcome-{tid}")
    # 2) scratchpad entry refused as revoked
    pack2, stale2 = S.select(gdir, root, "fix add", [], cap=800)
    assert pack2 is None and stale2 and "revoked" in stale2[0]["reason"]
    # 3) script refused for reuse
    assert provenance.trust(ctx, "script", sname) == "revoked"
    assert scripts._script_usable(root, sname) is False
    with pytest.raises(AKError) as e:
        scripts._check_serviceable(root, sname, scripts.read_meta(root, sname), sd / "script.py")
    assert e.value.code == "AK-SCRIPT-PROVISIONAL"


def test_accepted_task_promotes_its_outputs_in_one_gate(tmp_path):
    ctx, root, t = _repo_with_task(tmp_path)
    tid = t["id"]
    memory.add(ctx, "learned", "body", "lessons", mid=f"outcome-{tid}", provisional=True, task=tid, source="auto")
    gdir = tmp_path / "group"
    S.absorb(gdir, [{"file": "calc.py", "line": 2, "claim": "add subtracts"}], cap=800, root=root,
             source="w", origin_task=tid, origin_actor="worker", ctx=root)
    sname = "review"
    sd = root / ".agentkit" / "scripts" / sname
    sd.mkdir(parents=True)
    (sd / "script.py").write_text("print('{}')\n", encoding="utf-8")
    (sd / "meta.json").write_text(json.dumps({"name": sname, "status": "verified", "source_tasks": [tid],
                                              "verified_sha": "x"}), encoding="utf-8")
    scripts._record_origin(ctx, scripts.read_meta(root, sname))

    t.update(accepted=True)
    tasks.save(root, t)
    tasks.learn(root, t, accepted=True, actor="system")

    assert memory.recallable(memory.get(ctx, f"outcome-{tid}"), ctx) is True
    pack, stale = S.select(gdir, root, "fix add", [], cap=800)
    assert pack and pack["findings"] and not stale
    assert provenance.trust(ctx, "script", sname) == "promoted"
    assert scripts._script_usable(root, sname) is True
    assert provenance.get(ctx, "memory", f"outcome-{tid}")["promoted_by"] == "system"


def test_human_retraction_of_an_accepted_task_revokes_its_promoted_output(tmp_path):
    """Rejecting an already-accepted task (a human retraction) also revokes promoted output."""
    ctx, root, t = _repo_with_task(tmp_path)
    tid = t["id"]
    memory.add(ctx, "learned", "body", "lessons", mid=f"outcome-{tid}", provisional=True, task=tid, source="auto")
    t.update(accepted=True)
    tasks.save(root, t)
    tasks.learn(root, t, accepted=True, actor="human")
    assert provenance.trust(ctx, "memory", f"outcome-{tid}") == "promoted"
    # human retraction: reject the accepted task
    t.update(rejected=True)
    tasks.save(root, t)
    tasks.learn(root, t, accepted=False, actor="human")
    assert provenance.trust(ctx, "memory", f"outcome-{tid}") == "revoked"
    assert memory.recallable(memory.get(ctx, f"outcome-{tid}"), ctx) is False
    # the memory file is kept for audit (not deleted on a retraction of accepted work)
    assert (root / ".agentkit" / "memory" / f"outcome-{tid}.md").exists()


# ---------------------------------------------------------------- evidence import gate


def test_evidence_import_refuses_a_provisional_corpus_entry(tmp_path):
    ctx = _ctx(tmp_path)
    corpus = E.export_corpus("group:g", [{"file": "calc.py", "line": 2, "claim": "x", "trust": "provisional"}],
                             ctx.root)
    with pytest.raises(AKError) as e:
        E.check_corpus(corpus, ctx.root)
    assert e.value.code == "AK-EVIDENCE-STALE"
    # a promoted / legacy corpus imports normally
    ok = E.export_corpus("group:g", [{"file": "calc.py", "line": 2, "claim": "x"}], ctx.root)
    entries, _stale = E.check_corpus(ok, ctx.root)
    assert len(entries) == 1


# ---------------------------------------------------------------- helpers


def _ctx(tmp_path=None):
    import tempfile

    if tmp_path is None:
        tmp_path = Path(tempfile.mkdtemp(prefix="ak-prov-"))
    root = Path(tmp_path) / "repo"
    root.mkdir(parents=True, exist_ok=True)
    (root / ".agentkit" / "tasks").mkdir(parents=True, exist_ok=True)
    return Ctx(root=root, cwd=root, config={})

