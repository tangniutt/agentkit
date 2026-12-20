# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""C-22 P1 / prompt condenser phase 1: the single funnel for worker context.

Every backend (builtin worker + codex, opencode, qoder, claude_code, cursor) receives its variable
context - project memory, mounted skills/docs, resume state - from :func:`build` and nothing else.
The goal, the acceptance checks and the allow list are never condensed: each backend frame prints
them verbatim.

Pipeline (all script, no model): collect -> clean -> dedup (memory id + normalized-text hash) ->
select (BM25 against the goal for skill/doc sections; pinned / anchored decisions forced) ->
partitioned budgets with CJK-aware token counts -> fixed plain-text render (stable zones first) ->
protected-token validation (anything that must survive verbatim and does not -> fall back to the
legacy text, recorded in the manifest). Output: the context strings + ``pack.json`` manifest
(what was kept, at which level, what was dropped and why).

``[pack] enabled = false`` reproduces the 0.2.9 context byte-for-byte (:func:`legacy`); the only
addition is the manifest file.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .config import language_directive
from .core import Ctx, atomic_write, dumps
from .tokens import estimate

VERSION = 1
ZONES = ("project", "code", "skills", "docs", "decisions", "procedures", "memory", "resume", "tools")
# 0.3.22: procedures 400 -> 200 after the 0.3.21 relevance floor landed. The 0.3.20 ablation (26
# briefs) said a cap of 200 was safe but unmeasured against the floor; re-run on the box corpus
# (37 briefs, procedures floor on) the zone keeps 296.8 mean tok at 400, 121.6 at 300 and 121.6 at
# 200 -- so 300 already binds and 200 costs nothing: must-item loss 0 at every cap. Pinned by
# ``tests/test_procedures_cap.py``.
DEFAULT_BUDGET = {"project": 300, "code": 0, "skills": 1200, "docs": 1200, "decisions": 600, "procedures": 200,
                  "memory": 800, "resume": 1500, "tools": 1500}
REMINDER_TOKENS = 200
EXTERNAL = ("codex", "opencode", "qoder", "cursor", "claude_code")
# Task-ranked code zone (fifth slice): a budget of 0 keeps the pre-slice pack byte-identical.
# Evidence.rank already measured recall@5 0.854 vs BM25 0.750; the real-model benchmark must
# decide whether this zone earns a nonzero default. Until then it is explicit opt-in only.
CODE_TOP_K = 5
# C-26 WP1 tools zone defaults (overridable under [pack], like every other zone's budget).
TOOLS_TOP_K = 8
TOOLS_DEFER_THRESHOLD = 2000
# P2: an external CLI already has these abilities; paying for an MCP twin of them is waste.
# Matched against a tool's name and its one-line description, case-insensitively.
NATIVE_CLI_KEYWORDS = (
    "read file", "read a file", "read the file", "read_file", "view file", "view a file", "cat file",
    "file content", "file contents", "open file", "get file content",
    "write file", "write a file", "write_file", "create file", "create a file", "save file", "overwrite file",
    "list directory", "list a directory", "list files", "list_files", "list_dir", "directory listing", "ls dir",
    "grep", "regex search", "search files", "search the repo", "search repository", "find in files",
    "ripgrep", "code search in files",
    "run shell", "run a shell", "run command", "run a command", "run_command", "execute command",
    "execute a command", "shell command", "bash command", "exec command",
)
# A project may need one of those anyway: [pack] tools_native_keep = ["server:tool", ...]
# (or "server:*" for a whole server) turns the exclusion off for exactly those entries.
#
# C-26 WP4 audit (2026-12-10): the must-inject path was audited with tests/test_must_inject.py
# before anything was added. Verified in code and by test: (a) an anchor-hit or pinned decision and
# the constraints/rejected pages always reach the brief even when decisions_tokens is exhausted;
# (b) must items are never degraded L2->L0 and never dropped; (c) every kept row is marked
# "must" and an item past the zone budget is flagged "over_budget". _fill reserves must items
# BEFORE ranking any filler and then re-sorts survivors into source order, so selection priority is
# the guarantee -- not render position. Only two things were genuinely missing and are added here:
# the explicit must budget slot ([pack] must_tokens) and the manifest roll-up
# (manifest["must_inject"]). Do not re-audit from zero; extend those tests instead.
# C-27: a section heading marks binding content by vocabulary alone. The set is explicit on
# purpose (no fuzzy/ML matching): a term on this list makes the section must-keep, nothing else
# does. te44129 evidence: "## 硬规矩" was dropped while a weaker section was kept, because the
# old vocabulary knew 硬规则 but not 硬规矩.
_MUST_HEAD = re.compile(
    r"(must|rules?|hard rules|ground rules|polic(?:y|ies)\b|mandatory|non-negotiable|constraints?|"
    r"red lines?|never|always|必须|约束|规则|硬规则|禁止|硬规矩|规矩|铁律|红线|底线|纪律|准则)", re.I)
# C-27: a section dropped for budget still leaves one line saying it exists and can be fetched.
# The allowance is a small, bounded addition on top of the zone budget (never a budget change),
# spent only on those index lines and only when a section was really dropped.
INDEX_ALLOWANCE = 120
# Relevance floor for the MEMORY zone. te44129 evidence (2026-12-15): memory entry
# "curator-limits" (323 tok) was 30% of a 1077-tok pack while AGENTS sections were dropped for
# budget -- it had been recalled lexically because its text grazed a keyword of the goal, not
# because it said anything about the task. A memory-zone filler therefore has to earn its place:
# below this floor it is not admitted even when the zone budget is still open.
#
# The score scale is the recall fusion's own, never a new one (see ``agentkit/memory.py``:
# ``score(d) = sum_arms weight / (RRF_K + rank + 1)`` with ``RRF_K = 60`` and weights fts 1.0,
# anchor 1.0, recency 0.1). Consequently:
#   * one real arm (text or anchor) at rank r scores 1 / (61 + r)   ->  rank 0 = 1/61 ~= 0.0164
#   * a text+anchor hit at rank 0 scores 2/61 ~= 0.0328 (the realistic ceiling)
#   * recency is a tie-breaker: it adds at most 0.1/61 ~= 0.0016 and never admits on its own
#     (the candidate set is text-or-anchor matches only), so the practical range is (0, ~0.034].
# The default is the scale's smallest *top-ranked single-arm* score, 1/(RRF_K + 1): conservative
# by construction -- it clears a top lexical hit, an anchor hit and a text hit near the top of the
# list (recency co-ranks every candidate, so roughly the first six or seven lexical hits survive)
# and refuses deep lexical matches, which is the shape of a keyword graze. ``[pack] memory_floor``
# overrides it; 0 disables the floor (every entry admitted, the pre-0.3.15 behavior). The constant
# is computed from ``memory.RRF_K`` itself, so an eval-gated change to the scale moves it too.
# ``tests/test_memory_floor.py`` pins the derivation.
def _default_memory_floor() -> float:
    from . import memory

    return 1.0 / (memory.RRF_K + 1)


MEMORY_FLOOR = _default_memory_floor()
# Relevance floor for the PROCEDURES zone (0.3.21), an exact mirror of the memory zone's gate.
# The 0.3.20 zone ablation (26 corpus briefs) showed the procedures cap of 400 is binding: a cap of
# 200 would cut 181 tok of mean pack with zero must-item loss -- so the zone is spending budget on
# items it keeps "by score fill", where the score is ``1.0 + 0.1 * len(evidence)``, a seniority
# proxy, never relevance to THIS task. A procedure the recall only grazed at a deep rank is kept
# whenever the zone still has room, exactly the te44129 shape that motivated ``memory_floor``.
# The floor sits on the recall fusion's OWN scale (see ``MEMORY_FLOOR`` above), so the default is
# the same ``1 / (RRF_K + 1)``: a procedure must clear one top-ranked lexical or anchor hit.
# ``[pack] procedures_floor`` overrides it; 0 disables the floor (the pre-0.3.21 behavior).
PROCEDURES_FLOOR = MEMORY_FLOOR
_PATH_RE = re.compile(r"(?<![\w/.-])(?:[\w.-]+/)+[\w.-]+\.\w{1,8}(?![\w/])|(?<![\w/.-])[\w-]+\.(?:py|js|ts|tsx|go|rs|java|md|toml|json|yaml|yml)\b")
_TICK_RE = re.compile(r"`([^`\n]{1,120})`")


# ---------------------------------------------------------------- settings


def settings(cfg: dict) -> dict:
    raw = (cfg or {}).get("pack") if isinstance((cfg or {}).get("pack"), dict) else {}
    budget = dict(DEFAULT_BUDGET)
    for z in ZONES:
        v = raw.get(f"{z}_tokens")
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            budget[z] = v
    enabled = raw.get("enabled", True)
    rr = raw.get("reminder_rounds")
    top_k = raw.get("tools_top_k")
    threshold = raw.get("tools_defer_threshold")
    keep = raw.get("tools_native_keep")
    must_tokens = raw.get("must_tokens")
    floor = raw.get("memory_floor")
    proc_floor = raw.get("procedures_floor")
    snapshot = raw.get("memory_snapshot")
    code_top_k = raw.get("code_top_k")
    return {"enabled": enabled is not False, "budget": budget,
            # te44129: relevance floor for the memory zone (see MEMORY_FLOOR for the scale).
            "memory_floor": (float(floor) if isinstance(floor, (int, float)) and not isinstance(floor, bool)
                             and floor >= 0 else MEMORY_FLOOR),
            # 0.3.21: the same gate for the procedures zone (see PROCEDURES_FLOOR).
            "procedures_floor": (float(proc_floor) if isinstance(proc_floor, (int, float))
                                 and not isinstance(proc_floor, bool) and proc_floor >= 0
                                 else PROCEDURES_FLOOR),
            # Pack portability: a host with no local store reads its entries from this JSON file
            # (``agentkit memory export`` on the manager, ``memory import`` on the worker).
            "memory_snapshot": snapshot.strip() if isinstance(snapshot, str) else "",
            # C-26 WP4: the explicit slot the contract predicted. It is not a cap (must items are
            # never refused); it reserves room inside the zone budget so filler cannot take the
            # share binding items are expected to need, and it is recorded in the manifest so a
            # reader can see which budget the must items were measured against.
            "must_tokens": (must_tokens if isinstance(must_tokens, int) and not isinstance(must_tokens, bool)
                            and must_tokens >= 0 else None),
            "skill_sections": raw.get("skill_sections", True) is not False,
            "reminder_rounds": rr if isinstance(rr, list) and all(isinstance(x, int) for x in rr) else None,
            # C-26 WP1 tools zone: top_k and the defer threshold are counts/limits, never budgets
            "tools_top_k": top_k if isinstance(top_k, int) and not isinstance(top_k, bool) and top_k >= 0 else TOOLS_TOP_K,
            "tools_defer_threshold": (threshold if isinstance(threshold, int) and not isinstance(threshold, bool)
                                      and threshold >= 0 else TOOLS_DEFER_THRESHOLD),
            "tools_native_keep": [str(x) for x in keep] if isinstance(keep, list) else [],
            # Deferred loading (WP1 item 5) is off by default and switches independently of the zone.
            "tools_deferred": raw.get("tools_deferred", False) is True,
            # Task-ranked code zone: a hard count, not a budget. It only matters when code_tokens
            # is explicitly nonzero, so the default pack cannot change by accident.
            "code_top_k": (code_top_k if isinstance(code_top_k, int) and not isinstance(code_top_k, bool)
                           and code_top_k >= 0 else CODE_TOP_K)}


def code_zone_active(st: dict) -> bool:
    """True only when the task explicitly bought a code zone (``[pack] code_tokens > 0``)."""
    return int((st or {}).get("budget", {}).get("code", 0) or 0) > 0


def enabled(cfg: dict) -> bool:
    return settings(cfg)["enabled"]


# ---------------------------------------------------------------- legacy (0.2.9 byte-for-byte)


def _external_diff(wt: Path, base: str) -> str:
    from .core import AKError
    from .tasks import git_invocation  # P0-A: trusted form when `wt` is a task worktree

    try:
        argv, genv = git_invocation(wt, "diff", "--no-ext-diff", base, "--")
        return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=120, env=genv).stdout
    except (OSError, subprocess.SubprocessError, AKError):
        return ""  # a redirected git link yields no context, never a worker-chosen command


def legacy(root: Path, cfg: dict, t: dict, backend: str, wt: Path, d: Path) -> tuple:
    """The 0.2.9 context assembly, moved here verbatim from tasks.py. Returns (brief, resume)."""
    from . import memory

    brief_txt = ""
    try:
        b = memory.brief(Ctx(root=root, cwd=root, budget=500))
        brief_txt = dumps(b.data)
    except Exception:
        pass
    if t.get("memory_pack"):
        try:
            pack_budget = int((cfg.get("memory") or {}).get("pack_tokens", 2000))
            pk = memory.pack_text(Ctx(root=root, cwd=root), t["memory_pack"], pack_budget)
            if pk:
                brief_txt += "\n\nMemory pack for this task:\n" + pk
        except Exception:
            pass
    resume_txt = None
    if t.get("resumes"):
        if backend in EXTERNAL:
            diff = _external_diff(wt, t["base"])
            resume_txt = "Continue from the existing worktree and current diff. Do not repeat completed work.\n" + diff[:6000]
        else:
            from .worker import resume_context

            resume_txt = resume_context(d / "transcript.jsonl", wt, t["base"], {**t, "reason": t.get("resumed_from")})
    # C-26 WP6 slice 3: a group child's parent handover also reaches the legacy (pack off) resume
    # text; a task without a seam context is byte-identical to 0.2.9.
    seam_text = str(t.get("dispatch_context") or "")
    # Batch 1 (A): a retried task's compact snapshot joins the legacy resume text too. A fresh
    # task never has one, so nothing changes when the feature is unused.
    snap = _retry_snapshot_text(t, d, 10 ** 6)
    if snap:
        resume_txt = (resume_txt + "\n\n" if resume_txt else "") + snap
    if seam_text:
        resume_txt = (resume_txt + "\n\n" if resume_txt else "") + seam_text
    return brief_txt, resume_txt


# ---------------------------------------------------------------- items


@dataclass
class Item:
    zone: str
    id: str
    text: str
    score: float = 0.0
    must: bool = False
    level: str = "L2"
    source: str = ""
    alt: list = field(default_factory=list)      # cheaper renderings [(level, text)], most detailed first
    rel: Optional[float] = None                  # recall (RRF) score against this goal, when recall scored it

    @property
    def tokens(self) -> int:
        return estimate(self.text)


@dataclass
class Packed:
    brief: str
    resume: Optional[str]
    manifest: dict
    reminder: str = ""          # decisions + procedures L0 list for mid-task reminders (builtin worker)


def _clean(text: str) -> str:
    """Strip trailing spaces and collapse runs of blank lines; never rewrites content."""
    lines = [ln.rstrip() for ln in str(text).splitlines()]
    out, blank = [], 0
    for ln in lines:
        blank = blank + 1 if not ln.strip() else 0
        if blank <= 1:
            out.append(ln)
    return "\n".join(out).strip()


# ---------------------------------------------------------------- BM25 (small, self-contained)

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]+|[\u4e00-\u9fff]")


def _terms(text: str) -> list:
    return [w.lower() for w in _WORD.findall(str(text))]


def bm25_scores(query: str, docs: list, k1: float = 1.2, b: float = 0.75) -> list:
    q = set(_terms(query))
    toks = [_terms(d) for d in docs]
    n = len(docs) or 1
    avg = (sum(len(t) for t in toks) / n) or 1.0
    df = {w: sum(1 for t in toks if w in t) for w in q}
    scores = []
    for t in toks:
        s = 0.0
        for w in q:
            f = t.count(w)
            if not f:
                continue
            idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
            s += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * len(t) / avg))
        scores.append(s)
    return scores


# ---------------------------------------------------------------- sections (skills / docs)


def split_sections(text: str) -> list:
    """Markdown -> [(heading, body)]; front matter becomes ('front matter', ...)."""
    text = str(text)
    out = []
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end > 0:
            out.append(("front matter", text[4:end].strip()))
            text = text[end + 4:]
    cur_head, cur = "(top)", []
    for line in text.splitlines():
        if re.match(r"^#{1,6}\s+\S", line):
            if any(x.strip() for x in cur):
                out.append((cur_head, "\n".join(cur).strip()))
            cur_head, cur = line.lstrip("#").strip(), []
        else:
            cur.append(line)
    if any(x.strip() for x in cur):
        out.append((cur_head, "\n".join(cur).strip()))
    return out


def _dropped_index(items: list, dropped: list, allowance: int) -> list:
    """C-27: one L0 index line per section the budget refused (heading + source label).

    te44129 evidence: a dropped section existed only in ``manifest["dropped"]``; the model was
    never told it existed, so it could not fetch it. The line is a pointer, not a summary: the
    heading and its source label, nothing from the body. Lines are spent against a small fixed
    ``allowance`` (``INDEX_ALLOWANCE``) on top of the zone -- the zone budget itself is unchanged.
    Only section items (``label#ordinal:heading``) qualify; decisions and memory entries already
    have their own L0/index mechanisms."""
    by_id = {it.id: it for it in items}
    out, used = [], 0
    for r in dropped:
        if r.get("reason") != "budget":
            continue
        it = by_id.get(r.get("id"))
        if it is None or "#" not in it.id:
            continue
        head = it.text.splitlines()[0].lstrip("# ").strip()
        if head in ("(top)", ""):
            continue
        text = f"- {head} ({it.source} section, dropped for budget; fetch on demand)"
        n = estimate(text)
        if used + n > allowance:
            break
        used += n
        # must=True so neither budget nor a zone cap can refuse the pointer; the allowance above
        # is what bounds it. It is excluded from the must_inject roll-up (it binds nothing).
        out.append(Item(it.zone, f"{it.id}!index", text, 0.0, True, "index", it.source))
    return out


def _section_items(zone: str, label: str, text: str, goal: str) -> list:
    secs = split_sections(text)
    scores = bm25_scores(goal, [h + "\n" + b for h, b in secs]) if secs else []
    items = []
    for i, ((head, body), sc) in enumerate(zip(secs, scores)):
        must = head == "front matter" or bool(_MUST_HEAD.search(head))
        full = f"### {head}\n{_clean(body)}"
        first = _clean(body).split("\n\n")[0]
        l0 = f"### {head}\n{first[:300]}"
        items.append(Item(zone, f"{label}#{i}:{head[:40]}", full, sc, must, "L2", label,
                          alt=[("L0", l0)] if l0 != full else []))
    return items


def _mount_text(root: Path, mount: dict) -> tuple:
    """(label, text) for a stored mount: {'skill': name, 'version'} or {'doc': rel}."""
    if mount.get("skill"):
        p = Path(__file__).parent / "skills" / mount["skill"] / "SKILL.md"
        return f"skill:{mount['skill']}", p.read_text(encoding="utf-8")
    rel = mount.get("doc")
    return f"doc:{rel}", (root / rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------- skill seats (upgrade queue item 2)

# SKILL.md front matter may carry ``seat: manager | worker | any``. Absent = no seat (today's
# behaviour). Off by default: only ``[skills] enforce_seats = true`` makes the arbiter read it.
SEATS = ("manager", "worker", "any")
# pack.build is the worker funnel (every backend's context comes from it), so its seat is worker.
PACK_SEAT = "worker"
WORKER_SKILL_TOKENS = 300
WORKER_SKILL_MAX = 1   # procedural skills a worker pack may carry
_SEAT_RE = re.compile(r"^seat:[ \t]*['\"]?([^'\"#\s]*)['\"]?[ \t]*(?:#.*)?$", re.M)


def skill_seat(text: str) -> Optional[str]:
    """The ``seat:`` of a SKILL.md front matter: None when absent, one of SEATS, else "invalid"
    (an unknown value fails closed: the arbiter treats it like a manager skill)."""
    text = str(text or "")
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    m = _SEAT_RE.search(text[4:end])
    if not m:
        return None
    v = m.group(1).strip().lower()
    return v if v in SEATS else "invalid"


def seat_settings(cfg: dict, ceiling: Optional[int] = None) -> dict:
    """``[skills]``: enforce_seats (default false) and worker_tokens (200-400, default 300).
    The effective worker budget never exceeds the skills-zone ceiling (``[pack] skills_tokens``)."""
    raw = (cfg or {}).get("skills") if isinstance((cfg or {}).get("skills"), dict) else {}
    wt = raw.get("worker_tokens")
    wt = wt if isinstance(wt, int) and not isinstance(wt, bool) and 200 <= wt <= 400 else WORKER_SKILL_TOKENS
    ceil = DEFAULT_BUDGET["skills"] if ceiling is None else int(ceiling)
    return {"enforce": raw.get("enforce_seats", False) is True, "worker_tokens": min(wt, ceil),
            "ceiling": ceil}


def _seat_skill_proposals(root: Path, t: dict, goal: str, st: dict, seats: dict, manifest: dict) -> tuple:
    """Skills-zone proposals for a seat-enforced worker pack: each mounted skill is filled on its
    own against the effective worker budget (its own toc line), and tagged with its seat and a
    goal rank so the arbiter -- not this function -- decides which skill survives."""
    loaded = []
    for n, mount in enumerate(t.get("mounts") or []):
        if not mount.get("skill"):
            continue
        try:
            label, text = _mount_text(root, mount)
        except (OSError, UnicodeDecodeError) as e:
            manifest["dropped"].append({"zone": "skills", "id": str(mount), "tokens": 0,
                                        "reason": f"unreadable: {e}"[:120]})
            continue
        manifest.setdefault("mount_hashes", {})[label] = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        loaded.append((n, label, text))
    ranks = bm25_scores(goal, [text for _, _, text in loaded]) if loaded else []
    items, table = [], {}
    for (n, label, text), rank in zip(loaded, ranks):
        table[label] = {"seat": skill_seat(text), "rank": round(float(rank), 5), "order": n}
        if st["skill_sections"]:
            mine = _section_items("skills", label, text, goal)
        else:
            mine = [Item("skills", label, _clean(text), 1.0, True, "L2", label)]
        kept = _fill(mine, seats["worker_tokens"], manifest)
        left = [r for r in manifest["dropped"] if r["zone"] == "skills" and r["reason"] == "budget"
                and r["id"].startswith(label + "#")]
        if left:
            kept.append(Item("skills", f"skills-toc:{label}", f"({label} sections not included: " +
                             "; ".join(r["id"].split(":", 2)[-1] for r in left) + ")", must=True,
                             level="L0", source=label))
        items += kept
    return items, table


# ---------------------------------------------------------------- touched set + decisions


def touched_paths(t: dict, diff: str = "") -> set:
    found = set(p.rstrip("/*") for p in (t.get("allow") or []))
    found |= set(_PATH_RE.findall(str(t.get("goal_original") or t.get("goal") or "")))
    found |= set(_PATH_RE.findall(str(t.get("goal_summary_en") or "")))
    found |= set(re.findall(r"^\+\+\+ b/(\S+)", diff or "", re.M))
    return {p for p in found if p}


def _anchor_paths(m: dict) -> set:
    out = set()
    for a in m.get("anchors") or []:
        if isinstance(a, dict) and a.get("path"):
            out.add(str(a["path"]))
        elif isinstance(a, str):
            out.add(a.split("#")[0])
    return out


def _hits(anchors: set, touched: set) -> bool:
    for a in anchors:
        for p in touched:
            if a == p or a.startswith(p.rstrip("/") + "/") or p.startswith(a.rstrip("/") + "/"):
                return True
    return False


def _entry_text(m: dict) -> str:
    return f"## {m.get('title', '')} ({m['id']})\n{_clean(m.get('body', ''))}"


def _entry_l1(m: dict) -> str:
    if m.get("overview"):
        return f"## {m.get('title', '')} ({m['id']})\n{_clean(m['overview'])}"
    body = _clean(m.get("body", ""))
    lines = body.splitlines()[:4]
    short = "\n".join(lines)[:400]
    more = " ..." if short != body else ""
    return f"## {m.get('title', '')} ({m['id']})\n{short}{more}"


def _entry_l0(m: dict) -> str:
    kind = m.get("kind")
    tag = m.get("category", "")
    if kind == "observation":
        tag = f"observation ×{len(m.get('evidence') or [])}"
    elif kind and kind != "fact":
        tag = f"{tag}/{kind}"
    return f"- {m['id']}: {m.get('abstract') or m.get('title', '')} [{tag}]"


def _weak_observation(m: dict) -> bool:
    """C-22 4.2: an induced conclusion with fewer than 3 supporting tasks is listed, never injected."""
    return m.get("kind") == "observation" and len(m.get("evidence") or []) < 3


# ---------------------------------------------------------------- goal zone (C-23)


def _goal_parts(t: dict) -> tuple:
    original = str(t.get("goal_original") if t.get("goal_original") is not None else (t.get("goal") or ""))
    summary = str(t.get("goal_summary_en") or "").strip()
    live = str(t.get("goal") or "")
    # Steer/answer text is appended to the live goal after creation; it is user text and must reach the
    # worker verbatim too (rule 5(a)). At creation goal == goal_original, so this is normally empty.
    extra = live[len(original):].strip("\n") if live.startswith(original) else ""
    return original, summary, extra


def goal_text(t: dict) -> str:
    """The goal as handed to the worker: the user's original verbatim, then the English summary.

    Rule 3: the original is never rewritten, trimmed or replaced. A missing summary leaves the
    original alone (``pack.json`` records ``summary_missing``); it never falls back to the summary.
    """
    original, summary, extra = _goal_parts(t)
    parts = [original]
    if summary:
        parts.append("GOAL (English summary):\n" + summary)
    if extra:
        parts.append(extra)
    return "\n\n".join(parts)


def goal_meta(t: dict) -> dict:
    """``pack.json``/frames: which goal parts exist and whether the summary is missing."""
    original, summary, extra = _goal_parts(t)
    sha = lambda s: hashlib.sha256(s.encode("utf-8", "surrogateescape")).hexdigest()[:16]  # noqa: E731
    return {"goal_original_sha256": sha(original),
            "goal_summary_en_sha256": sha(summary) if summary else None,
            "summary_missing": not bool(summary),
            **({"goal_extra_sha256": sha(extra)} if extra else {})}


# ---------------------------------------------------------------- memory relevance (te44129)


def _memory_relevance(ctx, mems: list, goal: str, touched, index: bool = True) -> dict:
    """{memory id: RRF score} against this task's goal, on the recall's own scale.

    Mirrors :func:`agentkit.memory.select_for_task` score-for-score -- the same three arms, the
    same fusion constants read from ``memory.RRF_K`` / ``memory.RRF_WEIGHTS`` (never copied), so
    an eval-gated reweighting flows through without a pack change. The caller only reads the
    score; the recall arm itself is not touched here. Any failure returns ``{}``: the floor is
    then not applied, exactly the pre-0.3.15 admission. ``index=False`` (snapshot entries, whose
    markdown files are not on this host) scores with the grep arm only, so no FTS index is
    written into a store this host does not have."""
    from . import memory

    by_id = {m["id"]: m for m in mems}
    rows = memory._fts_search(ctx, mems, goal) if index else memory._grep_search(mems, goal)
    if rows is None:
        rows = memory._grep_search(mems, goal)
    fts = [mid for mid, _ in rows if mid in by_id]
    paths = set(touched or []) | set(memory._QPATH.findall(str(goal or "")))

    def hits(m):
        n = 0
        for a in memory._anchor_set(m.get("anchors")):
            for p in paths:
                if a == p or a.startswith(p.rstrip("/") + "/") or p.startswith(a.rstrip("/") + "/") \
                        or a.endswith("/" + p) or p.endswith("/" + a):
                    n += 1
        return n

    anchored = sorted([m["id"] for m in mems if hits(m)], key=lambda i: -hits(by_id[i]))
    cands = list(dict.fromkeys(fts + anchored))
    recent = sorted(cands, key=lambda i: str(by_id[i].get("updated") or ""), reverse=True)
    scores: dict = {}
    for arm, ranking in (("fts", fts), ("anchor", anchored), ("recency", recent)):
        weight = float(memory.RRF_WEIGHTS[arm])
        for r, mid in enumerate(ranking):
            scores[mid] = scores.get(mid, 0.0) + weight / (memory.RRF_K + r + 1)
    return scores


# ---------------------------------------------------------------- budget fill


def _fill(items: list, budget: int, manifest: dict, reserve: int = 0) -> list:
    """Keep must items whole; fill the rest by score, degrading L2 -> cheaper alts before dropping.

    ``reserve`` (C-26 WP4, ``[pack] must_tokens``) is room held back for must items *before* any
    filler is considered: filler may only use ``budget - reserve``. Must items still may not be
    refused, so a reserve larger than the budget simply leaves filler nothing. The must rows keep
    the same shape as before; whether they ended over the zone budget is reported per row
    (``over_budget``) and rolled up by :func:`_must_rollup`."""
    kept, used = [], 0
    for it in [i for i in items if i.must]:
        kept.append(it)
        used += it.tokens
        row = {"zone": it.zone, "id": it.id, "tokens": it.tokens, "level": it.level, "must": True}
        if used > budget:
            row["over_budget"] = True
        manifest["kept"].append(row)
    # Filler may spend up to budget - reserve. Must items still may not be refused, so if they
    # already went past that line, filler gets whatever is strictly left under the zone budget.
    filler_ceiling = max(budget - max(0, reserve), min(used, budget))
    for it in sorted([i for i in items if not i.must], key=lambda i: -i.score):
        options = [(it.level, it.text)] + list(it.alt)
        placed = False
        for level, text in options:
            n = estimate(text)
            if used + n <= filler_ceiling:
                it.level, it.text = level, text
                kept.append(it)
                used += n
                manifest["kept"].append({"zone": it.zone, "id": it.id, "tokens": n, "level": level, "must": False})
                placed = True
                break
        if not placed:
            manifest["dropped"].append({"zone": it.zone, "id": it.id, "tokens": estimate(options[0][1]),
                                        "reason": "budget"})
    order = {id(i): n for n, i in enumerate(items)}
    return sorted(kept, key=lambda i: order[id(i)])


# ---------------------------------------------------------------- audit (C-28)


def audit(manifest: dict) -> dict:
    """One-screen verdict over a ``pack.json`` manifest (C-28, ``agentkit pack audit``).

    A pure roll-up of what the pack already wrote -- no re-routing, no re-counting of tokens.
    The red flag is a must item the pack did not keep: a dropped row explicitly marked ``must``,
    or an id ``must_inject`` declared that never reached ``kept`` (the shape a corrupted or
    hand-edited manifest takes; ``pack.build`` itself never drops a must item). The noise ratio is
    the share of KEPT rows that carry a numeric ``score`` under the manifest's ``memory_floor``;
    a manifest that records no kept scores reports ``scored: 0`` rather than a guess."""
    m = manifest if isinstance(manifest, dict) else {}
    kept = [r for r in (m.get("kept") or []) if isinstance(r, dict)]
    dropped = [r for r in (m.get("dropped") or []) if isinstance(r, dict)]
    zones: dict = {}
    for z in ZONES:
        rows = [r for r in kept if r.get("zone") == z]
        gone = [r for r in dropped if r.get("zone") == z]
        if not rows and not gone:
            continue
        zrow = {"items": len(rows), "kept_tokens": sum(int(r.get("tokens") or 0) for r in rows)}
        if isinstance(m.get("budget"), dict) and m["budget"].get(z) is not None:
            zrow["budget"] = m["budget"][z]
        if gone:
            zrow["dropped_items"] = len(gone)
            zrow["dropped_tokens"] = sum(int(r.get("tokens") or 0) for r in gone)
        zones[z] = zrow
    total = (m.get("tokens") or {}).get("total")
    if not isinstance(total, int) or isinstance(total, bool):
        total = sum(v["kept_tokens"] for v in zones.values())
    # Same rule as `_must_rollup`: a row whose level is "index" is a pointer marked must so no
    # budget can refuse it, and it binds nothing, so it is not counted as must content.
    must_kept = [r.get("id") for r in kept if r.get("must") and r.get("level") != "index"]
    must_dropped = [r.get("id") for r in dropped if r.get("must")]
    declared = (m.get("must_inject") or {}).get("items") or []
    kept_ids = {r.get("id") for r in kept}
    must_missing = [i for i in declared if i not in kept_ids]
    red_flags = list(must_dropped) + [f"missing:{i}" for i in must_missing]
    reasons: dict = {}
    for r in dropped:
        key = str(r.get("reason") or "?")
        reasons[key] = reasons.get(key, 0) + 1
    floor = m.get("memory_floor")
    scored = [r for r in kept if isinstance(r.get("score"), (int, float)) and not isinstance(r.get("score"), bool)]
    below = [r for r in scored if isinstance(floor, (int, float)) and r["score"] < floor]
    return {
        "ok": not red_flags,
        "total_tokens": total,
        "kept": len(kept),
        "dropped": len(dropped),
        "zones": zones,
        "must": {"kept": must_kept, "dropped": must_dropped, "missing": must_missing,
                 "ok": not red_flags},
        "drop_reasons": reasons,
        "memory_zone_status": m.get("memory_zone_status"),
        "noise": {"floor": floor, "scored": len(scored), "below_floor": len(below),
                  "ratio": round(len(below) / len(scored), 4) if scored else 0.0},
        "red_flags": red_flags,
    }


def render_audit(report: dict, label: Optional[str] = None) -> str:
    """The human half of `pack audit`: one screen, no manifest walking."""
    r = report or {}
    head = "PACK AUDIT: OK" if r.get("ok") else "PACK AUDIT: RED FLAG"
    out = [head + (f" ({label})" if label else "")]
    out.append(f"total tokens: {r.get('total_tokens', 0)}  (kept {r.get('kept', 0)}, dropped {r.get('dropped', 0)})")
    must = r.get("must") or {}
    out.append(f"must kept: {len(must.get('kept') or [])}  dropped: {len(must.get('dropped') or [])}"
               f"  declared-but-missing: {len(must.get('missing') or [])}")
    ztxt = ", ".join(f"{z} {v.get('kept_tokens', 0)}" + (f"/{v['budget']}" if v.get("budget") is not None else "")
                     for z, v in (r.get("zones") or {}).items())
    out.append("zones kept/budget (tok): " + (ztxt or "(none)"))
    hist = ", ".join(f"{k} {v}" for k, v in sorted((r.get("drop_reasons") or {}).items())) or "(none)"
    out.append("drop reasons: " + hist)
    out.append(f"memory zone: {r.get('memory_zone_status') or 'unknown'}")
    noise = r.get("noise") or {}
    out.append(f"noise: {noise.get('below_floor', 0)}/{noise.get('scored', 0)} kept rows below floor "
               f"{noise.get('floor')} ({round(float(noise.get('ratio') or 0) * 100)}%)")
    if r.get("red_flags"):
        out.append("RED FLAGS (must content dropped): " + ", ".join(str(x) for x in r["red_flags"]))
    return "\n".join(out)


def _must_rollup(manifest: dict, budget: dict, reserve) -> dict:
    """C-26 WP4: one manifest-level answer to "did every hard constraint arrive?".

    Built from the per-row ``must`` marks the audit proved are already written; it adds no new
    routing, only a roll-up a reader (manager, duty officer, WP6) can trust without walking
    ``kept``. ``over_budget`` is true when the must items alone cost more than their zone's
    budget -- the same situation the per-row flag records, said once."""
    rows = [k for k in manifest.get("kept") or [] if k.get("must") and k.get("level") != "index"]
    by_zone: dict = {}
    for row in rows:
        z = row.get("zone") or "?"
        b = by_zone.setdefault(z, {"items": [], "tokens": 0, "budget": None, "over_budget": False})
        b["items"].append(row.get("id"))
        b["tokens"] += int(row.get("tokens") or 0)
        if budget.get(z) is not None:
            b["budget"] = budget[z]
        if row.get("over_budget"):
            b["over_budget"] = True
    out = {"items": [r.get("id") for r in rows],
           "tokens": sum(int(r.get("tokens") or 0) for r in rows),
           "zones": by_zone,
           "over_budget": any(r.get("over_budget") for r in rows)}
    if reserve is not None:
        out["reserve"] = reserve
    return out


# ---------------------------------------------------------------- tools (C-26 WP1)


def _tools_config(cfg: dict) -> dict:
    raw = (cfg or {}).get("pack") if isinstance((cfg or {}).get("pack"), dict) else {}
    return raw


def tools_zone_active(task: dict) -> bool:
    """True when this task opted into the tools zone (C-26 WP1), i.e. it may pay for selection.

    ``--mcp server`` keeps its pre-C-26 meaning (the whole service, a direct config entry) and
    must stay byte-identical, so only these activate the zone:
    - ``--mcp-auto`` (a grant with ``source: "auto"``), or
    - ``--mcp server:tool`` (an explicit grant that names tools, not ``["*"]``).
    Script grants alone do not activate it either: WP2 already serves them through the shim."""
    for grant in task.get("mcp_grants") or []:
        if not isinstance(grant, dict) or not grant.get("server"):
            continue
        tools = [str(x) for x in grant.get("tools") or []]
        if str(grant.get("source") or "") == "auto":
            return True
        if tools and "*" not in tools:
            return True
    return False


def tool_scope(task: dict) -> dict:
    """Grants that the tools zone may draw from, per server.

    ``{"server": {"mode": "*" | "explicit", "tools": [...], "source": "explicit"|"auto"}}``.
    A whole-server grant (``"*"``) is the old ``--mcp NAME`` meaning: every tool the server
    lists is in scope. A per-tool grant (``--mcp server:tool`` or an auto pick) is exact.
    Grants without ``"source"`` predate C-26 and read as explicit."""
    from .script_shim import SCRIPT_SERVER

    scope: dict = {}
    for grant in task.get("mcp_grants") or []:
        if not isinstance(grant, dict):
            continue
        server = str(grant.get("server") or "")
        tools = grant.get("tools")
        if not server or not isinstance(tools, list) or not tools:
            continue
        whole = "*" in [str(x) for x in tools]
        slot = scope.setdefault(server, {"mode": "*" if whole else "explicit", "tools": set(),
                                         "source": str(grant.get("source") or "explicit")})
        if whole:
            slot["mode"] = "*"
        else:
            slot["tools"].update(str(x) for x in tools)
    if task.get("script_grants"):
        # C-26 WP2: the script shim is served by the same filter; its scope is the granted scripts.
        scope[SCRIPT_SERVER] = {"mode": "explicit", "source": "explicit",
                                "tools": {"script__" + str(g.get("script")) for g in task.get("script_grants") or []
                                          if isinstance(g, dict) and g.get("script")}}
    return scope


def in_scope(task: dict, server: str, tool: str) -> bool:
    slot = tool_scope(task).get(server)
    if not slot:
        return False
    return slot["mode"] == "*" or tool in slot["tools"]


def _native_duplicate(server: str, entry: dict, keep: list) -> bool:
    """A tool whose name/description mirrors what the external CLI already does (P2)."""
    for item in keep:
        if item == f"{server}:*" or item == f"{server}:{entry.get('name')}":
            return False
    text = f"{entry.get('name', '')} {entry.get('description', '')}".lower()
    return any(word in text for word in NATIVE_CLI_KEYWORDS)


def _tool_doc(entry: dict) -> str:
    return " ".join(str(entry.get(k) or "") for k in ("name", "description", "signature"))


def selection_query(t: dict) -> str:
    """Query text for the tools zone: the goal, the acceptance checks and the touched paths."""
    parts = [str(t.get("goal_original") or t.get("goal") or ""), str(t.get("goal_summary_en") or "")]
    parts += [str(c) for c in t.get("checks") or []]
    parts += sorted(touched_paths(t))
    return "\n".join(p for p in parts if p)


def _tool_selection_seat(cfg: dict, task: dict, backend: str, mandatory: list, optional: list,
                         transport=None) -> Optional[dict]:
    """C-26 WP6 tool-selection seat: ADVISORY ranking of the BM25 candidate set.

    Mandatory tools (named in the goal/checks, or explicitly granted) are kept unconditionally and
    BM25 remains the baseline. An enabled seat may only RANK the ``optional`` candidates; its
    ranking is recorded in the pack manifest as ``manifest["tools"]["decision"]`` (model, top
    choice, confidence, applied or record-only). It is APPLIED only with
    ``[decision] tool_rank_apply = true`` AND a confidence at/above the threshold, and even then
    it can only reorder/select WITHIN the candidate set: a mandatory tool is never dropped and a
    tool outside the catalog is never added.

    Returns ``None`` when the seat is disabled (the default: byte-identical selection). Otherwise
    ``{"model", "top", "confidence", "threshold", "action", "routed", "ranked"?}`` where
    ``ranked`` is the applied key order (only when ``action == "applied"``). Never raises."""
    from . import decision as D

    s = D.decision_settings(cfg)
    if not s.get("enabled"):
        return None
    cands = [k for k, _row in optional]
    if not cands:
        return None
    labels = [f"{server}:{name}" for server, name in cands]
    text = ("Rank the candidate tools for this task. Keep the order that best serves the goal; "
            "this ranking is advisory only and can never add a tool or remove a mandatory one.\n\n"
            f"goal:\n{str(task.get('goal_original') or task.get('goal') or '')[:1200]}\n\n"
            "candidates:\n" + "\n".join(labels[:24]))
    questions = {"tool": {"type": "choice",
                          "instructions": "Which single candidate best serves the goal first?",
                          "criteria": {label: "candidate" for label in labels[:24]}}}
    result = D.decide(text, questions, cfg=cfg, settings=s, transport=transport)
    rec = D.labelled(result)
    rec["reason"] = "decision-tool-rank"
    if result.get("status") != "answered":
        rec["action"] = "escalated"
        rec["routed"] = "BM25 baseline kept (no answer)"
        return rec
    ans = (result.get("answers") or {}).get("tool") or {}
    rec["top"] = ans.get("top")
    rec["confidence"] = ans.get("confidence")
    if not D.confident(result):
        rec["action"] = "escalated"
        rec["routed"] = "BM25 baseline kept (confidence below threshold)"
        return rec
    top_label = str(ans.get("top") or "")
    top_key = next((k for k in cands if f"{k[0]}:{k[1]}" == top_label), None)
    if top_key is None:  # the answer named a tool outside the candidate set: refuse to apply
        rec["action"] = "record"
        rec["routed"] = "BM25 baseline kept (answer names a tool outside the candidate set)"
        return rec
    if not s.get("tool_rank_apply"):
        rec["action"] = "record"
        rec["routed"] = ("recommended a top tool; not applied (record-only: set [decision] "
                         "tool_rank_apply=true)")
        return rec
    # Apply WITHIN the candidate set: the chosen candidate moves to the front of the optional
    # order; mandatory tools keep their (earlier) slots and nothing else is touched.
    ranked = [top_key] + [k for k in cands if k != top_key]
    rec["action"] = "applied"
    rec["routed"] = "candidate order re-ranked (mandatory tools untouched)"
    rec["ranked"] = [f"{s_}:{n}" for s_, n in ranked]
    return rec


def select_tools(cfg: dict, task: dict, backend: str = "", root=None, decision_transport=None) -> dict:
    """Choose the tools a task needs (C-26 WP1). Pure given (cfg, task, catalog, backend).

    Mandatory: tools named directly in the goal/checks, and tools the task was explicitly
    granted (``--mcp server:tool``). Everything else in scope ranks by BM25 over
    name+description+parameter names and fills the tools budget up to ``top_k``. Tools that
    duplicate the external CLI's own abilities are dropped for external backends (P2) unless
    the override table keeps them. When the whole in-scope schema is below the defer
    threshold every in-scope tool is given directly (no deferred round). Ungranted tools
    never enter the result."""
    from . import toolcat

    st = settings(cfg)
    budget = int(st["budget"].get("tools", DEFAULT_BUDGET["tools"]))
    top_k = int(st["tools_top_k"])
    threshold = int(st["tools_defer_threshold"])
    keep = [str(x) for x in st["tools_native_keep"]]
    external = bool(backend) and backend in EXTERNAL
    scope = tool_scope(task)
    query = selection_query(task)

    catalog: dict = {}          # (server, tool) -> entry, in-scope only
    order: list = []            # deterministic iteration order (server, then tool name)
    for server in sorted(scope):
        if server == "agentkit_scripts":
            entries = toolcat.script_entries(root) if root is not None else []
        elif root is not None:
            entries = (toolcat.read_cache(root, server) or {}).get("tools") or []
            if not entries:  # cache missing/stale: one handshake, then a loud failure
                entries = toolcat.server_entry(root, cfg, server).get("tools") or []
        else:
            entries = []
        for entry in entries:
            name = str(entry.get("name") or "")
            if not name or not in_scope(task, server, name):
                continue
            catalog[(server, name)] = entry
            order.append((server, name))

    docs = [_tool_doc(catalog[k]) for k in order]
    scores = dict(zip(order, bm25_scores(query, docs))) if order else {}
    goal_texts = " ".join([str(task.get("goal_original") or task.get("goal") or ""),
                           str(task.get("goal_summary_en") or ""), *[str(c) for c in task.get("checks") or []]]
                          ).lower()
    # "named" = the tool (or server:tool) appears verbatim; short generic names ("get", "run")
    # would otherwise match inside ordinary words, so only names of 3+ chars count as named.
    named_cache = {(s, n): (len(n) >= 3 and (n.lower() in goal_texts or f"{s}:{n}".lower() in goal_texts))
                   for s, n in order}
    try:
        min_score = float(_tools_config(cfg).get("tools_min_score", 0.0) or 0.0)
    except (TypeError, ValueError):
        min_score = 0.0

    selected, dropped = [], []
    total_in_scope = sum(int(catalog[k].get("schema_tokens") or 0) for k in order)
    # P2 scope filter: an external CLI already reads/writes/lists/greps/runs; exclude its MCP
    # twins BEFORE the defer decision, unless the task needs one by name or an explicit grant,
    # so "everything fits the threshold" cannot smuggle a native duplicate back in.
    native_keys = {k for k in order if external and _native_duplicate(k[0], catalog[k], keep)
                   and not named_cache.get(k, False)
                   and not (scope[k[0]]["mode"] == "explicit" and k[1] in scope[k[0]]["tools"])}
    effective = [k for k in order if k not in native_keys]
    for key in order:
        if key in native_keys:
            dropped.append({"server": key[0], "tool": key[1], "score": round(float(scores.get(key) or 0.0), 4),
                            "tokens": int(catalog[key].get("schema_tokens") or 0), "reason": "native"})
    if effective and sum(int(catalog[k].get("schema_tokens") or 0) for k in effective) <= threshold:
        selected = list(effective)
        mode = "all"
    else:
        mode = "select"
        mandatory, optional = [], []
        for key in effective:
            server, name = key
            entry = catalog[key]
            score = float(scores.get(key) or 0.0)
            slot = scope[server]
            explicit = slot["mode"] == "explicit" and name in slot["tools"]
            named = named_cache.get(key, False)
            row = {"server": server, "tool": name, "score": round(score, 4),
                   "tokens": int(entry.get("schema_tokens") or 0), "why": []}
            if explicit or named:
                row["why"].append("explicit" if explicit else "named")
                mandatory.append((key, row))
            else:
                optional.append((key, row))
        # C-26 WP6 tool-selection seat: ADVISORY ranking of the BM25 candidate set. Disabled (the
        # default) returns None and the order below is exactly the BM25 baseline. Applied only with
        # the opt-in AND a high-confidence answer, and only within the candidate set.
        seat = _tool_selection_seat(cfg, task, backend, mandatory, optional,
                                    transport=decision_transport)
        if seat is not None and seat.get("action") == "applied" and seat.get("ranked"):
            rank = {label: i for i, label in enumerate(seat["ranked"])}
            opt_order = sorted(optional,
                               key=lambda kr: (rank.get(f"{kr[0][0]}:{kr[0][1]}", len(rank)),
                                               kr[0][0], kr[0][1]))
        else:
            opt_order = sorted(optional, key=lambda o: (-o[1]["score"], o[0][0], o[0][1]))
        used = 0
        for key, row in sorted(mandatory, key=lambda kr: (kr[0][0], kr[0][1])):
            selected.append(key)
            used += row["tokens"]
        picked = 0
        for key, row in opt_order:
            if picked >= top_k:
                dropped.append({**{k: v for k, v in row.items() if k != "why"}, "reason": "top_k"})
                continue
            if row["score"] < min_score:
                dropped.append({**{k: v for k, v in row.items() if k != "why"}, "reason": "low_score"})
                continue
            if used + row["tokens"] > budget:
                dropped.append({**{k: v for k, v in row.items() if k != "why"}, "reason": "budget"})
                continue
            selected.append(key)
            picked += 1
            used += row["tokens"]
        for key, row in mandatory:
            if used > budget:
                # a mandatory tool is never dropped; the overrun is recorded instead
                row["over_budget"] = True

    selected_tokens = sum(int(catalog[k].get("schema_tokens") or 0) for k in selected)
    by_server: dict = {}
    for server, name in selected:
        by_server.setdefault(server, []).append(name)
    rows = []
    for server, name in selected:
        entry = catalog[(server, name)]
        rows.append({"server": server, "tool": name, "score": round(float(scores.get((server, name)) or 0.0), 4),
                     **({"signature": entry.get("signature")} if entry.get("signature") else {}),
                     "tokens": int(entry.get("schema_tokens") or 0)})
    out = {"selected": [{"server": r["server"], "tool": r["tool"], "score": r["score"],
                          "tokens": r["tokens"], **({"signature": r["signature"]} if r.get("signature") else {})}
                         for r in rows],
            "by_server": by_server, "scores": scores, "selected_tokens": selected_tokens,
            "in_scope_tokens": total_in_scope, "saved_tokens": max(0, total_in_scope - selected_tokens),
            "dropped": dropped, "mode": mode, "budget": budget, "top_k": top_k,
            "defer_threshold": threshold, "native_excluded": external,
            "backend": backend or None, "query_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]}
    if mode == "select" and seat is not None:
        # Recorded only when the seat was enabled (byte-identical selection otherwise). Never
        # binding: `selected`/`dropped` above are the effective answer.
        out["decision"] = seat
    return out


def tool_directory(cfg: dict, task: dict, root) -> str:
    """The ``server: N tools, e.g. a, b, c`` lines for tools that are authorized but deferred."""
    from . import toolcat

    scope = tool_scope(task)
    lines = []
    for server in sorted(scope):
        if server == "agentkit_scripts":
            names = [e["name"] for e in toolcat.script_entries(root)] if root is not None else []
        else:
            try:
                names = [str(t.get("name")) for t in (toolcat.read_cache(root, server) or {}).get("tools") or []]
            except Exception:
                names = []
        names = [n for n in names if n and in_scope(task, server, n)]
        if names:
            sample = ", ".join(names[:3])
            lines.append(f"- {server}: {len(names)} tools, e.g. {sample}")
    return "\n".join(lines)


def _resume_text(t: dict, backend: str, wt: Path, d: Path, budget: int, manifest: dict) -> tuple:
    # C-26 WP6 slice 3: a dispatch context prepared by the seam (the parent's handover) is context
    # for a FRESH group child too, so it is checked before the resume-only early return. With no
    # seam context this function is byte-for-byte what it was before the slice.
    seam_text = str(t.get("dispatch_context") or "")
    # Batch 1 (A): the compact retry snapshot. Only a retried/resumed task has one; a fresh task
    # never does, so the "no resumes and no seam text" early return keeps its old output exactly.
    snap = _retry_snapshot_text(t, d, budget)
    if not t.get("resumes") and not seam_text and not snap:
        return None, ""
    head, body, diff, rp = "", "", "", ""
    if not isinstance(manifest.get("resume"), dict):
        manifest["resume"] = {}
    if t.get("resumes"):
        head = "Continue from the existing worktree and current diff. Do not repeat completed work.\n"
        if backend in EXTERNAL:
            diff = _external_diff(wt, t["base"])
            from .compress import compress

            filtered, info = compress("git diff", diff)
            body = filtered
            manifest["resume"] = {"source": "git diff", "raw_tokens": estimate(diff), "filter": info.get("filter"),
                                  "filtered": bool(info.get("applied"))}
        else:
            from .worker import resume_context

            body = resume_context(d / "transcript.jsonl", wt, t["base"], {**t, "reason": t.get("resumed_from")},
                                  max_chars=max(6000, budget * 4))
            head = ""
            manifest["resume"] = {"source": "resume_context", "raw_tokens": estimate(body)}
        from .resumepack import render

        rp = render(t.get("resume_state"))
        if rp:
            manifest["resume"]["resume_pack"] = True
    if seam_text:
        # the seam's own text is budgeted here like everything else; never a must-inject zone.
        # A resumed task already has a richer manifest["resume"]; a fresh child gets a minimal one.
        if not isinstance(manifest.get("resume"), dict):
            manifest["resume"] = {"source": "dispatch_context"}
        manifest["resume"]["dispatch_context"] = estimate(seam_text)
    text = (rp + "\n\n" if rp else "") + (snap + "\n\n" if snap else "") + \
        (seam_text + "\n\n" if seam_text else "") + head + body
    # Step 4: the resume zone has the same problem the brief had -- the resume pack, the retry
    # snapshot, the seam text and the diff each restate status / outcome / changed files. One
    # arbiter pass at line granularity drops a later component's line when an earlier component
    # already carries that fact (verbatim modulo case/space, or the same file list). Order is
    # preserved, so the render stays prefix-stable; nothing is reworded, only omitted.
    text = _resume_dedup(
        [("resume_pack", rp), ("retry_snapshot", snap), ("dispatch_context", seam_text),
         ("body", head + body)], manifest,
        (rp + "\n\n" if rp else "") + (snap + "\n\n" if snap else "") +
        (seam_text + "\n\n" if seam_text else "") + head + body)
    if estimate(text) > budget:
        note = "\n(truncated by the resume budget" + (f"; full diff: git diff {t['base']}" if t.get("resumes")
                                                      else "") + ")"
        cut = len(text)
        while cut > 0 and estimate(text[:cut]) + estimate(note) > budget:
            cut = int(cut * 0.9)
        text = text[:cut].rsplit("\n", 1)[0] + note
        manifest["resume"]["truncated"] = True
    manifest["resume"]["tokens"] = estimate(text)
    return text, diff


def _resume_dedup(parts: list, manifest: dict, fallback: str) -> str:
    """Join the resume components through the arbiter's cross-component rule.

    Structural step 4 for the volatile zone: the resume pack, the retry snapshot, the seam text
    and the diff body render in a fixed order, so the first component to state a fact keeps it
    and a later restatement is dropped (recorded in ``manifest["resume"]["dedup"]``). The rule
    itself lives in :func:`agentkit.arbiter.join_blocks` -- the same one the dispatcher uses for
    handover/evidence/snapshot, so both paths dedup the same way. With nothing to drop the
    original concat is returned unchanged."""
    from . import arbiter as A

    text, dropped = A.join_blocks(parts)
    if not dropped:
        return fallback
    resume = manifest.get("resume")
    if isinstance(resume, dict):
        resume["dedup"] = {"dropped": len(dropped), "lines": dropped[:10]}
    return text


def _retry_snapshot_text(t: dict, d: Path, budget: int) -> str:
    """The stored retry snapshot's text, or "" when there is none (fresh task / cap 0)."""
    try:
        from . import snapshot as S
        from .resumepack import render_snapshot

        snap = S.read(d)
        if not snap:
            return ""
        # the snapshot was already capped at [tasks] snapshot_tokens; this only guards against a
        # resume zone tighter than that, and only fires for THAT case.
        return render_snapshot(snap, max_tokens=budget)
    except Exception:  # noqa: BLE001 -- a snapshot must never break context assembly
        return ""


# ---------------------------------------------------------------- task-ranked code zone


def _code_items(ctx: Ctx, goal: str, touched, st: dict, manifest: dict) -> list:
    """Propose code passages ranked by ``evidence.rank`` for THIS goal.

    This is opt-in: ``build`` calls it only when ``code_tokens`` is nonzero. The score in each
    Item is the real RRF fusion value returned by evidence, so the arbiter's global dedup can
    compare code passages with other zones on the same rank evidence, and the manifest records
    why a passage earned (or failed to earn) a slot.
    """
    from . import evidence

    query = str(goal or "").strip() + "\n" + "\n".join(str(p) for p in (touched or []))
    chunks = evidence.index(ctx)
    manifest["code_zone"] = {
        "indexed": len(chunks), "top_k": int(st["code_top_k"]),
        "query_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest()[:12],
    }
    if not chunks or st["code_top_k"] == 0:
        return []
    ranked = evidence.rank_with_scores(query, chunks)
    manifest["code_zone"]["ranked"] = len(ranked)
    items = []
    for idx, score in ranked[:int(st["code_top_k"])]:
        c = chunks[idx]
        where = f"{c['path']}:{c['start']}-{c['end']}"
        label = f" ({c['symbol']})" if c.get("symbol") else ""
        text = f"## {where}{label}\n```\n{c.get('text', '')}\n```\n"
        items.append(Item("code", f"code:{where}", text, float(score), False, "L2",
                          "evidence.rank", rel=float(score)))
    return items


# ---------------------------------------------------------------- build


def build(root: Path, cfg: dict, t: dict, backend: str, wt: Path, d: Path,
          force: Optional[bool] = None, decision_transport=None) -> Packed:
    """Assemble the worker context for this task. force=True/False overrides [pack] enabled."""
    from . import memory

    st = settings(cfg)
    on = st["enabled"] if force is None else bool(force)
    from .config import language_settings

    # The manifest budget lists the zones this task actually packs: a task without a tools
    # zone omits it, so pre-C-26 manifests stay byte-identical even with pack enabled.
    budget_shown = {z: v for z, v in st["budget"].items()
                    if (z != "tools" or tools_zone_active(t))
                    and (z != "code" or code_zone_active(st))}
    manifest: dict = {"version": VERSION, "backend": backend, "enabled": on, "budget": budget_shown,
                      "language": {**language_settings(cfg), **goal_meta(t)},
                      "tokens": {"total": 0, "by_zone": {}}, "kept": [], "dropped": [], "fallback": None}
    if not on:
        brief_txt, resume_txt = legacy(root, cfg, t, backend, wt, d)
        manifest["tokens"]["by_zone"] = {"brief": estimate(brief_txt), "resume": estimate(resume_txt)}
        manifest["tokens"]["total"] = sum(manifest["tokens"]["by_zone"].values())
        return Packed(brief_txt, resume_txt, manifest)

    # Structural step 4: zones propose, the arbiter disposes. It runs once, at the end, over
    # every zone's selection output -- one global pass can see duplicates a per-zone pass cannot.
    from . import arbiter as A

    budget = dict(st["budget"])
    # Upgrade queue item 2: with [skills] enforce_seats on, the skills zone of this worker pack
    # is budgeted at the effective worker size; the configured skills budget stays the ceiling.
    seats = seat_settings(cfg, budget["skills"])
    if seats["enforce"]:
        budget["skills"] = seats["worker_tokens"]
    # The global cap is the sum of the partitions that actually render (tools only when its zone
    # is active); zone caps below remain the per-zone proposals.
    brief_zones = ("project", "code", "skills", "docs", "decisions", "procedures", "memory", "tools")
    active_zones = tuple(z for z in brief_zones
                         if z in budget and (z != "tools" or tools_zone_active(t))
                         and (z != "code" or code_zone_active(st)))
    global_budget = sum(budget[z] for z in active_zones)
    arb = A.Arbiter(budget=global_budget,
                    zone_caps={z: budget[z] for z in active_zones},
                    must_reserve=st["must_tokens"] or 0)
    seat_table: dict = {}
    ctx = Ctx(root=root, cwd=root)
    goal = str(t.get("goal_original") or t.get("goal") or "") + "\n" + str(t.get("goal_summary_en") or "")
    resume_txt, diff = _resume_text(t, backend, wt, d, budget["resume"], manifest)
    touched = touched_paths(t, diff)

    # Zones below only *propose* items; the arbiter decides which earn the brief. `dedup` is now
    # the seam that used to drop exact hash copies inline -- the arbiter owns that call globally.
    def dedup(items: list) -> list:
        return list(items)

    zones: dict = {}
    # project: AGENTS.md / CLAUDE.md head (the rules the repo itself states)
    am = memory._agents_md(ctx)
    proj = [Item("project", "language", "### Language\n" + language_directive(cfg), 0.5, True, "L2")]
    if t.get("dispatch_first_edit"):
        # One-pipeline files-first default (owner 2026-12-15): stated structurally in the must
        # zone, not in any per-brief prose. Only a seam-prepared dispatch carries the flag.
        proj.append(Item("project", "dispatch-first-edit",
                         "- Files first: make the first edit within the first 3 rounds; do not survey "
                         "the whole repository before writing.", 0.5, True, "L2"))
    if am:
        secs = _section_items("project", am["path"], am["text"], goal)
        proj += dedup(secs)
        # Step 3: additive manifest note -- which task wrote these rules, when known. What is
        # injected is unchanged; a reader can now tell owner rules from worker-written ones.
        from . import provenance

        rec = provenance.get(ctx, "agents_md", am["path"])
        if rec:
            manifest["agents_md_provenance"] = {
                "path": am["path"], "origin_task": rec.get("origin_task"),
                "promoted_by": rec.get("promoted_by"), "trust": rec.get("trust")}
    zones["project"] = _fill(proj, budget["project"], manifest)
    # C-27: a section the project budget refused still leaves one L0 index line so the model can
    # fetch it on demand. The allowance is spent on top of the zone budget, never taken from it.
    zones["project"] += _dropped_index(
        proj, [r for r in manifest["dropped"] if r["zone"] == "project"], INDEX_ALLOWANCE)

    # Task-ranked code zone: explicit opt-in only. A zero budget leaves the pre-slice pack
    # byte-identical (no manifest entry, no indexed chunk scan, no brief text).
    if code_zone_active(st):
        try:
            zones["code"] = _fill(dedup(_code_items(ctx, goal, touched, st, manifest)),
                                  budget["code"], manifest)
        except Exception as e:  # a broken index must not block the task: record, then continue
            manifest["code_zone"] = {"error": str(e)[:200]}
            zones["code"] = []
    else:
        zones["code"] = []

    # skills / docs mounted for this task (pack mode stores mounts, not text in the goal)
    for zone, key in (("skills", "skill"), ("docs", "doc")):
        if zone == "skills" and seats["enforce"]:
            zones[zone], seat_table = _seat_skill_proposals(root, t, goal, st, seats, manifest)
            arb.seat_policy = {"seat": PACK_SEAT, "max_skills": WORKER_SKILL_MAX, "skills": seat_table}
            continue
        items = []
        for mount in t.get("mounts") or []:
            if not mount.get(key):
                continue
            try:
                label, text = _mount_text(root, mount)
            except (OSError, UnicodeDecodeError) as e:
                manifest["dropped"].append({"zone": zone, "id": str(mount), "tokens": 0, "reason": f"unreadable: {e}"[:120]})
                continue
            manifest.setdefault("mount_hashes", {})[label] = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
            if st["skill_sections"]:
                items += _section_items(zone, label, text, goal)
            else:
                items.append(Item(zone, label, _clean(text), 1.0, True, "L2", label))
        zones[zone] = _fill(dedup(items), budget[zone], manifest)
        left = [r for r in manifest["dropped"] if r["zone"] == zone and r["reason"] == "budget"]
        if left:
            zones[zone].append(Item(zone, f"{zone}-toc", "(sections not included: " +
                                    "; ".join(r["id"].split(":", 1)[-1] for r in left) + ")", must=True, level="L0"))

    # memory: decisions (anchor-forced), pinned, task pack, then an index of the rest
    # S5: auto entries learned from an unaccepted task are provisional and never reach a prompt.
    #
    # Pack portability: off-host (a box with no local store) the zone used to vanish silently --
    # the same task packed ~535 tok of memory on the manager and nothing on the box. So the store
    # state is read FIRST (before load_all, which would create the directory as a side effect),
    # the manifest records ``memory_zone_status`` ok|absent|empty, and an absent/empty store
    # leaves an explicit ``memory-store-absent`` notice instead of an omission. With
    # ``[pack] memory_snapshot`` set, an absent store is filled from that JSON file instead
    # (`agentkit memory export` on the manager, `agentkit memory import` on the worker).
    store_state = memory.store_state(ctx)
    snapshot_mems: list = []
    if store_state != "ok" and st["memory_snapshot"]:
        snapshot_mems = [m for m in memory.load_snapshot(st["memory_snapshot"]) if not m.get("superseded_by")]
    if store_state == "ok":
        mems = [m for m in memory.load_all(ctx) if not m.get("superseded_by") and memory.recallable(m, ctx)]
        manifest["memory_zone_status"] = "ok"
    elif snapshot_mems:
        # Snapshot entries come from another host, so this host has no provenance record for
        # them; the front-matter provisional mirror is the gate that still applies here.
        mems = [m for m in snapshot_mems if memory.recallable(m)]
        manifest["memory_zone_status"] = "ok"
        manifest["memory_snapshot"] = st["memory_snapshot"]
    else:
        mems = []
        manifest["memory_zone_status"] = store_state
        detail = ("memory store is empty on this host" if store_state == "empty"
                  else "no memory store on this host")
        detail += ("; [pack] memory_snapshot is set but unreadable/empty" if st["memory_snapshot"]
                   else "; set [pack] memory_snapshot (agentkit memory import) to seed this host")
        manifest["dropped"].append({"zone": "memory", "id": "memory-store", "tokens": 0,
                                    "reason": "memory-store-absent", "status": store_state,
                                    "detail": detail[:160]})
    by_id = {m["id"]: m for m in mems}
    # Snapshot entries are already gated by their exported provisional/front matter; this host
    # cannot have a provenance record for them, so they must not be denied by the local ledger.
    snapshot_ids = {m["id"] for m in snapshot_mems} if snapshot_mems else set()
    pack_ids = [i for i in (t.get("memory_pack") or []) if i in by_id]
    # te44129: a memory filler has to be relevant to THIS task, not merely budget-shaped. The
    # relevance is the recall's own RRF score against the goal/touched paths; a score below
    # [pack] memory_floor is refused even if the zone has room, and a one-line L0 index line is
    # left instead (0.3.13's rule: a dropped memory still tells the model it exists). Must items
    # and index lines never enter this gate (they are built elsewhere or must=True). With no score
    # (recall failed, or the entry was never ranked) nothing is refused.
    floor = st["memory_floor"]
    proc_floor = st["procedures_floor"]
    try:
        rel = (_memory_relevance(ctx, mems, goal, touched, index=store_state == "ok")
               if (floor > 0 or proc_floor > 0) and mems else {})
    except Exception:  # noqa: BLE001 -- a relevance read must never break context assembly
        rel = {}
    below_floor: list = []
    proc_below_floor: list = []
    floor_decisions: dict = {"memory": {}, "procedures": {}}

    dec_items, mem_items = [], []
    used_ids: set = set()
    for m in mems:
        if m.get("category") != "decisions":
            continue
        forced = _hits(_anchor_paths(m), touched) or m.get("pinned")
        src = "snapshot" if m["id"] in snapshot_ids else m["id"]
        it = Item("decisions", m["id"], _entry_text(m), 2.0 if m["id"] in pack_ids else 1.0, bool(forced), "L2",
                  src, alt=[("L1", _entry_l1(m)), ("L0", _entry_l0(m))])
        dec_items.append(it)
        used_ids.add(m["id"])
    for rank, m in enumerate([by_id[i] for i in pack_ids if i not in used_ids and not _weak_observation(by_id[i])] +
                             [m for m in mems if m.get("pinned") and m["id"] not in used_ids and m["id"] not in pack_ids
                              and not _weak_observation(m)]):
        score = 10.0 - rank * 0.1 if m["id"] in pack_ids else 5.0 - rank * 0.01
        # The floor is on the RECALL score, never on the ad-hoc fill order above. An entry recall
        # never ranked has no relevance evidence, so it may not outrank a weak-scored entry the
        # floor refused: both drop to the L0 index path. Must items and index lines never reach
        # this loop. A pinned entry is NOT exempt: the machine-maintained auto entries
        # (model-stats, outcome-*, task-failures) are written pinned, and exempting them would
        # exempt exactly the noise this gate exists to refuse.
        r = rel.get(m["id"])
        if floor > 0 and r is None:
            below_floor.append({"id": m["id"], "score": None, "reason": "unscored",
                                "tokens": estimate(_entry_text(m))})
            floor_decisions["memory"][m["id"]] = "unscored"
            used_ids.add(m["id"])
            continue
        if floor > 0 and r < floor:
            below_floor.append({"id": m["id"], "score": round(r, 5), "reason": "below-floor",
                                "tokens": estimate(_entry_text(m))})
            floor_decisions["memory"][m["id"]] = "below-floor"
            used_ids.add(m["id"])
            continue
        if floor > 0:
            floor_decisions["memory"][m["id"]] = "scored"
        src = "snapshot" if m["id"] in snapshot_ids else m["id"]
        mem_items.append(Item("memory", m["id"], _entry_text(m), score, False, "L2", src,
                              alt=[("L1", _entry_l1(m)), ("L0", _entry_l0(m))], rel=r))
        used_ids.add(m["id"])
    # C-22 5.1 project pages: constraints + rejected bind (decisions zone, must); the other two rank in memory
    for page in memory.load_pages(ctx):
        text = f"## page: {page['id']}\n{_clean(page.get('body', ''))}"
        if page["id"] in ("constraints", "rejected"):
            dec_items.append(Item("decisions", f"page:{page['id']}", text, 3.0, True, "L2", page["id"]))
        else:
            mem_items.append(Item("memory", f"page:{page['id']}", text, 4.0, False, "L2", page["id"],
                                  alt=[("L0", f"- page {page['id']}: agentkit memory show page:{page['id']}")]))
    # C-22 5.2 procedures whose applies_to matches this task type
    # 0.3.21: a procedure filler has to earn its zone budget exactly as a memory filler does. The
    # item score below (``1.0 + 0.1 * len(evidence)``) is seniority, not relevance, so it cannot
    # decide admission on its own; the recall's RRF score against this task's goal does. A
    # procedure below ``[pack] procedures_floor`` is refused even with room left, recorded
    # ``below-floor`` with its score, and put back into the L0 index pass below. An unscored
    # procedure is recorded ``unscored`` and uses the same index path; index lines are exempt.
    ttype = str(t.get("type") or "")
    proc_items = []
    for m in mems:
        if m.get("kind") != "procedure" or m["id"] in used_ids:
            continue
        applies = [str(x) for x in (m.get("applies_to") or [])]
        if applies and ttype not in applies and "*" not in applies:
            continue
        r = rel.get(m["id"])
        # An explicit applies_to hit is relevance evidence in its own right. Recall may not rank
        # a procedure whose only signal is the task type; without this, a matching procedure is
        # demoted to an index pointer and its body never reaches the worker (the C-22 contract).
        type_match = bool(applies) and (ttype in applies or "*" in applies)
        if proc_floor > 0 and r is None and type_match:
            r = proc_floor
            floor_decisions["procedures"][m["id"]] = "type-match"
        if proc_floor > 0 and r is None:
            proc_below_floor.append({"id": m["id"], "score": None, "reason": "unscored",
                                     "tokens": estimate(_entry_text(m))})
            floor_decisions["procedures"][m["id"]] = "unscored"
            used_ids.add(m["id"])
            continue
        if proc_floor > 0 and r < proc_floor:
            proc_below_floor.append({"id": m["id"], "score": round(r, 5), "reason": "below-floor",
                                     "tokens": estimate(_entry_text(m))})
            floor_decisions["procedures"][m["id"]] = "below-floor"
            used_ids.add(m["id"])
            continue
        if proc_floor > 0:
            floor_decisions["procedures"].setdefault(m["id"], "scored")
        src = "snapshot" if m["id"] in snapshot_ids else m["id"]
        proc_items.append(Item("procedures", m["id"], _entry_text(m), 1.0 + len(m.get("evidence") or []) * 0.1,
                               False, "L2", src, alt=[("L1", _entry_l1(m)), ("L0", _entry_l0(m))], rel=r))
        used_ids.add(m["id"])
    zones["decisions"] = _fill(dedup(dec_items), budget["decisions"], manifest,
                               reserve=st["must_tokens"] or 0)
    zones["procedures"] = _fill(dedup(proc_items), budget["procedures"], manifest)
    for row in proc_below_floor:
        manifest["dropped"].append({"zone": "procedures", "id": row["id"], "tokens": row["tokens"],
                                    "reason": row.get("reason", "below-floor"), "score": row["score"]})
    if proc_floor > 0:
        manifest["procedures_floor"] = proc_floor
    if proc_below_floor:
        # 0.3.13's rule, mirrored from the memory index: refused from the prompt is not invisible.
        # Must=True (neither budget nor the arbiter may refuse the pointer), level "index" so the
        # must_inject roll-up counts it as a pointer, not as binding content.
        room = max(budget["procedures"] - sum(i.tokens for i in zones["procedures"]), 60)
        zones["procedures"].append(Item("procedures", "index:hint", "Other procedures "
                                        "(read one with: agentkit memory show ID):", 0.0, True, "index"))
        listed, cut = [], 0
        for row in proc_below_floor:
            m = by_id.get(row["id"]) or {}
            ln = _entry_l0(m) if m else f"- {row['id']}: (procedure)"
            if estimate("\n".join(listed + [ln])) > room:
                cut += 1
                continue
            listed.append(ln)
            zones["procedures"].append(Item("procedures", f"index:{row['id']}", ln, 0.0, True, "index",
                                            str(m.get("source") or "")))
        if cut:
            zones["procedures"].append(Item("procedures", "index:more",
                                            f"(+{cut} more: agentkit memory list)", 0.0, True, "index"))
    zones["memory"] = _fill(dedup(mem_items), budget["memory"], manifest)
    # te44129: a memory filler refused by the floor is recorded with the score that refused it, so
    # a reader can see the gate rather than guess. It stays out of the brief but is put back at the
    # front of the L0 index pass below: dropped from the prompt is not the same as invisible
    # (0.3.13's rule). `used_ids` keeps it out of the procedures re-proposal.
    for row in below_floor:
        manifest["dropped"].append({"zone": "memory", "id": row["id"], "tokens": row["tokens"],
                                    "reason": row.get("reason", "below-floor"), "score": row["score"]})
    if floor > 0:
        manifest["memory_floor"] = floor
    if floor > 0 or proc_floor > 0:
        # Both the drop and the admit side are auditable: a reader can tell whether an entry
        # earned its L2 slot by a recall score, or was demoted for no score at all.
        manifest["floor_decisions"] = {z: rows for z, rows in floor_decisions.items() if rows}
    rest = [by_id[r["id"]] for r in below_floor if r["id"] in by_id] + \
           [m for m in mems if m["id"] not in used_ids]
    if rest:
        # Room left after the earlier memory items is a budget, not a per-line test: every index
        # line must fit *cumulatively*, exactly as the pre-arbiter one-line index did. Otherwise a
        # long list of small lines (each individually under `room`) blows the zone open.
        room = max(budget["memory"] - sum(i.tokens for i in zones["memory"]), 60)
        index_cut = 0
        hint = "Other entries (read one with: agentkit memory show ID):"
        zones["memory"].append(Item("memory", "index:hint", hint, 0.0, True, "L0"))
        listed: list = []
        for m in rest:
            ln = _entry_l0(m)
            if estimate("\n".join(listed + [ln])) > room:
                index_cut += 1
                continue
            listed.append(ln)
            # One proposal per index line (step 4): the arbiter decides line by line, so a
            # machine-maintained outcome/model-stats/task-failures line earns no slot while the
            # manager/human entries stay listed. They remain reachable via `agentkit memory show`.
            zones["memory"].append(Item("memory", f"index:{m['id']}", ln, 0.0, True, "L0",
                                        str(m.get("source") or "")))
        if index_cut:
            zones["memory"].append(Item("memory", "index:more",
                                        f"(+{index_cut} more: agentkit memory list)", 0.0, True, "L0"))

    # C-26 WP1: the tools zone. Only tasks with a tool-scoped grant get one, so every task that
    # does not use the new flags packs exactly as before (P5 byte-identical invariant).
    tools_sel = None
    if tools_zone_active(t):
        try:
            tools_sel = select_tools(cfg, t, backend, root, decision_transport=decision_transport)
        except Exception as e:  # a broken catalog must not block the task: record, then continue
            manifest["tools"] = {"error": str(e)[:200]}
    else:
        zones["tools"] = []
    if tools_sel is not None:
        zones["tools"] = _tools_items(cfg, t, tools_sel, root, backend)
        manifest["tools"] = {"selected": tools_sel["selected"], "dropped": tools_sel["dropped"],
                             "selected_tokens": tools_sel["selected_tokens"],
                             "in_scope_tokens": tools_sel["in_scope_tokens"],
                             "saved_tokens": tools_sel["saved_tokens"], "mode": tools_sel["mode"],
                             "budget": tools_sel["budget"], "top_k": tools_sel["top_k"],
                             "defer_threshold": tools_sel["defer_threshold"],
                             "native_excluded": tools_sel["native_excluded"],
                             "backend": tools_sel["backend"], "query_sha256": tools_sel["query_sha256"]}
        if tools_sel.get("decision"):
            # C-26 WP6: an enabled decision seat's advisory ranking, recorded in the manifest with
            # what it measured and whether it was applied. Never part of `selected`.
            manifest["tools"]["decision"] = tools_sel["decision"]
        if settings(cfg).get("tools_deferred") and tools_sel["mode"] != "all":
            manifest["tools"]["deferred"] = True
            manifest["tools"]["directory"] = tool_directory(cfg, t, root)

    # ---------------------------------------------------------------- arbiter (step 4)
    # Every zone above proposed items; nothing is rendered directly. One pass decides, across
    # zones, what earns context. The manifest is rewritten from the verdict, not appended to:
    # `_fill` wrote rows for what it proposed, and a proposal the arbiter then dropped (duplicate,
    # budget, trust, index noise) must not survive as a phantom "kept" row -- the roll-up in
    # `must_inject` is only trustworthy if `kept` is exactly what renders.
    cands = []
    try:
        from . import provenance

        trust_table = provenance.index(ctx)
    except Exception:  # noqa: BLE001 -- a provenance read must never break context assembly
        trust_table = {}
    for z in active_zones:
        for it in zones.get(z) or []:
            index_line = z == "memory" and it.id.startswith("index:")
            cands.append(A.Candidate(it, trust=_trust_of(ctx, it, trust_table),
                                     index_line=index_line, origin=str(it.source or ""),
                                     skill=(str(it.source) if z == "skills" and it.source in seat_table
                                            else "")))
    verdict = arb.run(cands)
    if seats["enforce"]:
        # What the seat gate decided, per skill, read back from the arbiter's own verdict.
        manifest["skill_seats"] = {
            "enforced": True, "pack_seat": PACK_SEAT, "worker_tokens": seats["worker_tokens"],
            "ceiling": seats["ceiling"], "max_skills": WORKER_SKILL_MAX,
            "mounted": [{"skill": k, "seat": v["seat"], "rank": v["rank"]} for k, v in seat_table.items()],
            **verdict.seats}
    admitted_ids = {id(c.item) for c, _ in verdict.admitted}
    must_over = {(d.zone, d.key) for d in verdict.log
                 if d.admitted and d.reason == "must-over-budget"}
    kept_rows = []
    for it in (c.item for c, _ in verdict.admitted):
        row = {"zone": it.zone, "id": it.id, "tokens": it.tokens, "level": it.level,
               "must": bool(it.must)}
        if it.must and (it.zone, it.id) in must_over:
            row["over_budget"] = True
        if it.rel is not None:
            # C-28: the recall score that admitted (or failed to refuse) this row, so
            # `pack audit` can measure noise on the manifest alone -- no store re-read.
            row["score"] = round(float(it.rel), 5)
        kept_rows.append(row)
    manifest["kept"] = kept_rows
    # `dropped` keeps what the zone fill already refused (never proposed, so the arbiter never
    # saw it) plus what the arbiter refused; each proposed item already has one decision row.
    manifest["dropped"] = list(manifest["dropped"]) + [
        {"zone": d.zone, "id": d.key, "tokens": d.tokens, "reason": d.reason}
        for d in verdict.log if not d.admitted]
    manifest["arbiter"] = verdict.summary()
    manifest["arbiter_decisions"] = [d.row() for d in verdict.log]
    zones = {z: [c.item for c, _ in verdict.admitted if c.item.zone == z]
             for z in active_zones}

    # render: stable zones first (cache-friendly), volatile last; goal/checks live in the backend frame
    titles = {"project": "PROJECT RULES", "code": "TASK-RANKED CODE", "skills": "MOUNTED SKILLS (binding for this task)",
              "docs": "MOUNTED DOCS", "decisions": "DECISIONS (binding; rejected options stay rejected)",
              "procedures": "PROCEDURES (proven steps for this kind of task)", "memory": "PROJECT MEMORY",
              "tools": "TOOLS FOR THIS TASK (MCP; call only these)"}
    # S3.2: the manager-frozen role line is a header, not a zone item. It never
    # consumes a memory/skills/doc budget and cannot be proposed by a worker.
    role = str(t.get("role_line") or "").strip()
    if role:
        manifest["role_line"] = {"text": role, "verified_by": "manager"}
    # The header uses a list literal so the only append below is a zone
    # section drawn from the arbiter verdict.
    parts = ["=== ROLE (manager-set) ===\n" + role] if role else []
    for z in active_zones:
        its = zones.get(z) or []
        if not its:
            continue
        parts.append(f"=== {titles[z]} ===\n" + "\n\n".join(i.text for i in its))
        manifest["tokens"]["by_zone"][z] = sum(i.tokens for i in its)
    brief_txt = "\n\n".join(parts)
    if resume_txt:
        manifest["tokens"]["by_zone"]["resume"] = estimate(resume_txt)

    # protected tokens: every must item's paths/backticks survive; goal/checks/allow are printed by the frame
    missing = []
    for z in zones.values():
        for it in z:
            if not it.must:
                continue
            for tok in set(_PATH_RE.findall(it.text)) | set(_TICK_RE.findall(it.text)):
                if tok not in brief_txt:
                    missing.append(tok)
    if missing:
        manifest["fallback"] = "protected_missing"
        manifest["missing"] = missing[:20]
        brief_txt, resume_txt = legacy(root, cfg, t, backend, wt, d)
    manifest["tokens"]["total"] = estimate(brief_txt) + estimate(resume_txt)
    legacy_brief, _ = legacy(root, cfg, {**t, "resumes": 0}, backend, wt, d)
    manifest["tokens"]["legacy_brief"] = estimate(legacy_brief)
    # C-26 WP4: the manifest-level must-inject marking. Same rows the audit proved are already
    # written per item; this only rolls them up so a reader sees it without walking `kept`.
    manifest["must_inject"] = _must_rollup(manifest, budget, st["must_tokens"])
    reminder = _reminder(zones, brief=brief_txt)
    if reminder:
        manifest["reminder_tokens"] = estimate(reminder)
    return Packed(brief_txt, resume_txt, manifest, reminder)


def _tools_items(cfg: dict, task: dict, selection: dict, root, backend: str = "") -> list:
    """Render the selected tools as one must-keep item (compact signatures, never full schemas).

    The brief tells the worker which tools exist and how to call them; the complete JSON
    schema is served by ``agentkit mcp-filter``, so it never enters the prompt. The builtin
    worker has no MCP client of its own (it reaches scripts through its script tools and an
    MCP server only through the supervisor's ``mcp_request`` grant), so for it the section
    names the selection without claiming the tools are directly callable."""
    lines = []
    for row in selection.get("selected") or []:
        sig = row.get("signature") or f"{row.get('tool')}(...)"
        lines.append(f"- {row['server']}: {sig}")
    if not lines:
        return []
    text = "\n".join(lines)
    if backend and backend not in EXTERNAL:
        if settings(cfg).get("tools_deferred") and selection.get("mode") != "all":
            # C-26 WP1 item 5: with deferred loading on the builtin worker really can reach these
            # tools (tool_search loads a granted schema, the call is forwarded), so say that.
            text += ("\n(Deferred loading is on: load one with tool_search, then call it. "
                     "A tool outside this selection needs the supervisor's mcp_request flow.)")
        else:
            text += ("\n(These MCP tools are not directly callable from this worker; "
                     "use the supervisor's mcp_request flow to reach a server.)")
    from .script_shim import SCRIPT_SERVER

    if any(r["server"] == SCRIPT_SERVER for r in selection.get("selected") or []):
        text += "\n- script__NAME tools run a verified stored script; pass {'input': {...}}"
    item = Item("tools", "tools", text, 1.0, True, "L0")
    return [item]


def _trust_of(ctx, it: Item, table: Optional[dict] = None) -> Optional[str]:
    """The provenance trust of one proposed item, read from the ledger; never overridden.

    Only persistent worker output has a record (memory entries, pages, scratchpad findings);
    project/skill/doc content and owner rules are owner-controlled or repo-checked and return
    no trust here. After the one-shot legacy migration, a memory/scratchpad output with no
    record is provisional, not legacy-pass. The arbiter re-checks as the last word.

    ``table`` is one ``provenance.index(ctx)`` read shared across every candidate, so an N-entry
    memory does not pay N store reads and N lock acquisitions per build."""
    try:
        from . import provenance

        zone, key = it.zone, it.id
        # Project pages are derived owner rules (constraints/rejected bind verbatim); they are
        # not a worker's unrecorded output, so the provenance ledger must not gate them.
        if zone == "decisions":
            return None
        kind = None
        if zone in ("procedures", "memory"):
            kind = "memory"
        elif zone == "scratchpad":
            kind = "scratchpad"
        # Index lines are pointers, not worker output; a snapshot entry was already gated by
        # the exported provisional mirror on the host that wrote it.
        if kind is None or not key or key.startswith("index:") or str(it.source or "") == "snapshot":
            return None
        mid = key.replace("page:", "", 1) if key.startswith("page:") else key
        if table is not None:
            # index() has already crossed the migration line; an absent pid is provisional.
            return table.get(provenance._pid(kind, mid), provenance.PROVISIONAL)
        return (provenance.PROMOTED if provenance.usable(ctx, kind, mid)
                else provenance.PROVISIONAL)
    except Exception:  # noqa: BLE001 -- a provenance read must never break context assembly
        return None


def _reminder(zones: dict, brief: str = "") -> str:
    """L0 lines of the admitted binding zones, <= REMINDER_TOKENS (C-22 5.3).

    Step 4: built from the arbiter's admitted decisions/procedures only, and carrying the delta
    -- the binding subject plus any body the brief does not already print verbatim
    (``arbiter.reminder_delta``). The brief stays in context for the whole task, so a reminder
    that repeats it line for line pays twice for the same fact."""
    from . import arbiter as A

    entries, text = [], ""
    for z in ("decisions", "procedures"):
        for it in zones.get(z) or []:
            first = it.text.splitlines()[0].lstrip("#- ").strip()
            body = " ".join(it.text.splitlines()[1:2]).strip()
            entries.append((first, body[:140]))
            text = A.reminder_delta(entries, brief)
            if estimate(text) > REMINDER_TOKENS:
                entries.pop()
                return A.reminder_delta(entries, brief)
    return text


def write_manifest(d: Path, manifest: dict) -> Path:
    p = Path(d) / "pack.json"
    atomic_write(p, json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8"))
    return p


# ---------------------------------------------------------------- CLI: agentkit pack --task ID


def _audit_result(ctx: Ctx, target: str) -> "Result":
    """`pack audit TASK-ID|pack.json`: the JSON report plus its one-screen text, from disk only.

    A task id reads ``<task dir>/pack.json``; anything else is a path (repo-relative allowed).
    The report rides ``data.audit`` and the human lines ``data.text``, so one command serves the
    machine and the manager. A dropped must item is the red flag: the result is still a report
    (not an error), but it carries ``exit_code = 1`` so a script or `&&` chain stops on it."""
    from .core import AKError, Result

    raw = target
    label = target
    p = None
    try:
        from .tasks import tpath

        if re.match(r"^t[0-9a-f]{6,12}$", target):
            p = tpath(ctx.root, target) / "pack.json"
    except AKError:
        p = None
    if p is None:
        # A plain path: repo-relative to the cwd. It is read straight from disk, not through
        # ctx.resolve, because the manifest a manager audits usually lives under
        # .agentkit/tasks/ -- which ctx.resolve refuses as protected state. The audit is
        # read-only and reads exactly the file it was pointed at.
        p = Path(os.path.expanduser(target))
        if not p.is_absolute():
            p = Path(ctx.cwd) / p
        p = Path(os.path.abspath(str(p)))
        label = raw
    try:
        manifest = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AKError(f"no pack.json for '{target[:40]}'",
                      "a task gets one after `agentkit pack --task ID`; pass a path otherwise",
                      "agentkit pack --task ID && agentkit pack audit ID", code="AK-TASK-UNKNOWN") from None
    except (OSError, ValueError) as e:
        raise AKError(f"cannot read pack.json: {raw[:60]}", str(e)[:200],
                      "pass a pack.json written by `agentkit pack --manifest`", code="AK-USAGE") from None
    report = audit(manifest)
    out = Result({"audit": report, "text": render_audit(report, label)})
    out.exit_code = 0 if report["ok"] else 1
    return out


def cmd_pack(ctx: Ctx, a) -> "Result":
    from .core import AKError, Result
    from .tasks import load as task_load, tpath

    target = [str(x) for x in (getattr(a, "audit", None) or [])]
    if target:
        if target[0] != "audit":
            raise AKError(f"unknown pack target '{target[0][:40]}'",
                          "the only positional form is `pack audit TASK-ID|pack.json`",
                          "agentkit pack --goal 'fix add()' --path calc.py", code="AK-USAGE")
        rest = [x for x in target[1:] if x.strip()]
        if len(rest) != 1:
            raise AKError("pack audit needs exactly one target",
                          "pass a task id or a pack.json path",
                          "agentkit pack audit t1a2b3c", code="AK-USAGE")
        return _audit_result(ctx, rest[0])

    if getattr(a, "goal", None) is not None and (getattr(a, "task", None) or getattr(a, "query", None)):
        raise AKError("pack needs one source",
                      "--goal prepares a direct session's pack; --task / --query are the other views",
                      "agentkit pack --goal 'TEXT' --path FILE", code="AK-USAGE")
    if getattr(a, "goal", None) is not None:
        # Owner idea 2026-12-10 (context half): a direct session gets the SAME pack a dispatch of
        # these inputs gets -- dispatch.prepare_single + pack.build, rendered by agentkit/direct.py.
        # No second assembly lives here; this branch only selects inputs and writes the file.
        from . import direct, tasks

        goal = str(a.goal or "")
        if not goal.strip():
            raise AKError("pack --goal needs a goal", "the opening context is prepared from a brief",
                          "agentkit pack --goal 'fix add() in calc.py' --path calc.py", code="AK-USAGE")
        # The tools half's export, as a direct session names it: `--mcp NAME` declares a scope
        # the packer picks tools inside (the auto grant), `--mcp NAME:TOOL` pins one tool. No
        # flag means no tools zone, so an offline pack never hands shakes an MCP server.
        names = [str(n) for n in (getattr(a, "mcp", None) or []) if str(n).strip()]
        exact = [n for n in names if ":" in n]
        scope = [n.split(":", 1)[0] for n in names if ":" not in n]
        grants = tasks.dispatch_mcp_grants(ctx.config, exact, ctx.root)
        if scope:
            grants += tasks.dispatch_auto_grants(ctx.config, scope, ctx.root)
        out = direct.build(ctx.root, ctx.config, goal=goal, declared_paths=a.path or [],
                           checks=a.check or [], summary=getattr(a, "goal_summary_en", "") or "",
                           mcp_grants=grants)
        if getattr(a, "out", None):
            target = ctx.resolve(a.out)
            atomic_write(target, out["text"].encode("utf-8"))
            out["out"] = ctx.rel(target)
        return Result(out, next="paste data.text as the session's opening message")
    if getattr(a, "query", None):
        from . import evidence

        ev = evidence.build(ctx, a.query, max(200, int(a.tokens or 2000)))
        data = {"query": a.query[:200], "tokens": ev["tokens"], "indexed": ev["indexed"], "passages": ev["passages"]}
        if a.out:
            out = ctx.resolve(a.out)
            atomic_write(out, ev["text"].encode("utf-8"))
            data["out"] = ctx.rel(out)
            data["next"] = f"agentkit task create GOAL --doc {ctx.rel(out)} --check CMD"
        else:
            data["text"] = ev["text"]
        return Result(data)
    if not getattr(a, "task", None):
        raise AKError("pack needs --task ID, --query TEXT or --goal TEXT", "",
                      "agentkit pack --goal 'fix retry in fetch()' --path src/fetch.py", code="AK-USAGE")
    try:
        t = task_load(ctx.root, a.task)
    except AKError as e:
        raise AKError(e.what, e.why, "agentkit task status", code="AK-TASK-UNKNOWN") from None
    d = tpath(ctx.root, t["id"])
    wt = ctx.root / t["worktree"] if t.get("worktree") else ctx.root
    if not wt.exists():
        wt = ctx.root
    backend = t.get("backend") or "builtin"
    p = build(ctx.root, ctx.config, t, backend, wt, d, force=False if a.raw else None)
    if a.manifest:
        data = {"task": t["id"], "manifest": p.manifest}
        snap = _snapshot_view(ctx.root, t)
        if snap:  # Post-0.3.0 batch 1 (A): what a retry was fed, inspectable from disk
            data["retry_snapshot"] = snap
        return Result(data)
    data = {"task": t["id"], "backend": backend, "enabled": p.manifest["enabled"],
            "tokens": p.manifest["tokens"], "goal": goal_text(t), "brief": p.brief}
    if p.resume:
        data["resume"] = p.resume
    if p.manifest.get("fallback"):
        data["fallback"] = p.manifest["fallback"]
    return Result(data)


def _snapshot_view(root: Path, t: dict) -> Optional[dict]:
    """A compact view of the stored retry snapshot for ``pack --manifest``; None when there is
    none (a fresh task, or the feature is off), so the output shape stays unchanged."""
    try:
        from . import snapshot as S
        from .tasks import tpath

        snap = S.read(tpath(root, t["id"]))
    except Exception:  # noqa: BLE001
        return None
    if not snap:
        return None
    return {k: snap.get(k) for k in ("tokens", "cap", "dropped") if k in snap}


__all__ = ["build", "legacy", "settings", "enabled", "write_manifest", "cmd_pack", "Packed", "Item",
           "split_sections", "bm25_scores", "touched_paths", "goal_text", "goal_meta", "language_directive"]

