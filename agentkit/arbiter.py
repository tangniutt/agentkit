# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Structural step 4: one arbiter decides what earns context.

Before this module every zone of :mod:`agentkit.pack` decided inclusion by its own convention:
resume text, retry snapshot, diff, decisions, procedures, memory, index lines and the reminder
each re-stated the same fact, and machine-maintained index lines spent budget as noise. Zones
now propose candidates; :func:`arbitrate` disposes.

The rules, applied in this order (deterministic -- no model call, no wall clock, no
randomness):

1. **Trust gate.** A candidate whose provenance trust is ``provisional`` or ``revoked`` is
   never admitted, whatever zone proposed it. The executor/provenance gates already refuse
   such output; this is defense in depth and the last word.
2. **Must.** Must candidates (goal frame, acceptance, pinned decisions, AGENTS.md head,
   mounted skills) are always admitted. An over-budget must set is flagged, never silently
   dropped.
3. **Near-duplicate suppression across zones.** Normalized-line and word-shingle overlap
   identify two candidates carrying the same fact; the higher-trust / higher-score / more
   specific one wins, the other is dropped *with a reason*.
4. **Index noise.** Auto-maintained outcome / model-stats / task-failures index lines are not
   admitted as index entries; they stay reachable through ``agentkit memory show`` / recall.
   Manager/auto entries that are not index lines earn admission by score like everything else.
5. **Reminder delta.** The mid-task reminder is built from admitted decisions/procedures only
   and drops lines the brief already carries verbatim: the reminder carries the delta.
1c. **Seat gate** (upgrade queue item 2; only when a pack sets ``seat_policy``, i.e.
   ``[skills] enforce_seats = true``). A worker pack never admits a skill whose SKILL.md seat is
   ``manager`` (or an unknown value, fail closed), and carries at most ``max_skills`` of the
   rest: the highest goal rank wins, ties go to mount order. Every candidate of a refused skill,
   must sections included, is dropped with a ``seat:*`` reason. Without a policy nothing changes.
6. **Budget.** A global pack budget is enforced by score density after the must items; zone
   budgets are proposals (caps). The admitted set keeps the stable zone order so the rendered
   prefix stays cache-friendly.

Nothing here ranks *inside* memory recall (that stays lexical/three-arm) and nothing here
changes trust: the arbiter reads trust states, it never overrides them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .tokens import estimate

# Trust states that never earn context (provenance.PROVISIONAL / REVOKED).
REFUSED_TRUST = ("provisional", "revoked")

# Machine-maintained index lines: an entry the toolkit rewrites about itself (outcome tally,
# model statistics, repeated task failures). These are useful through recall, never as a
# prompt line, so they earn no index slot.
INDEX_NOISE_IDS = ("outcome", "model-stats", "task-failures")

# Stable render order; the arbiter never reorders zones (prompt-cache prefix stability).
ZONE_ORDER = ("project", "code", "skills", "docs", "decisions", "procedures", "memory", "tools")

_SHINGLE = 5
# Words for shingling. Digits are part of a token on purpose: "note-1" and "note-2" are two
# index entries, not the same fact reworded, and dropping digits would collapse them.
_WORD = re.compile(r"[A-Za-z0-9_]+|[一-鿿]")


@dataclass
class Candidate:
    """One proposed context item, as every zone hands it to the arbiter."""

    item: object                      # pack.Item (zone, id, text, score, must, level, source, alt)
    trust: Optional[str] = None       # provenance trust state; None = legacy/owner content
    provenance: dict = field(default_factory=dict)
    origin: str = ""                  # "auto" for machine-maintained entries
    index_line: bool = False          # rendered as one line of an index, not as a full item
    skill: str = ""                   # mounted skill label (skills zone, seat-enforced packs only)


@dataclass
class Decision:
    zone: str
    key: str
    admitted: bool
    reason: str
    tokens: int = 0

    def row(self) -> dict:
        return {"zone": self.zone, "id": self.key, "admitted": self.admitted,
                "reason": self.reason, "tokens": self.tokens}


@dataclass
class Verdict:
    admitted: list = field(default_factory=list)     # [(Candidate, reason)] in stable zone order
    log: list = field(default_factory=list)          # [Decision]
    reminder: str = ""
    seats: dict = field(default_factory=dict)       # seat gate outcome (only with a seat policy)

    def summary(self) -> dict:
        dropped = [d for d in self.log if not d.admitted]
        return {"admitted": sum(1 for d in self.log if d.admitted), "dropped": len(dropped),
                "dropped_tokens": sum(d.tokens for d in dropped),
                "by_reason": _counts(dropped)}


def _counts(decisions: Iterable[Decision]) -> dict:
    out: dict = {}
    for d in decisions:
        out[d.reason] = out.get(d.reason, 0) + 1
    return out


# ---------------------------------------------------------------- normalization / shingles


def _norm_lines(text: str) -> list:
    """Content lines, normalized for comparison: case/space folded, markdown noise dropped."""
    out = []
    for raw in str(text).splitlines():
        ln = " ".join(raw.lower().split())
        if not ln or set(ln) <= set("-|` "):
            continue
        out.append(ln)
    return out


def _shingles(text: str) -> set:
    words = [w for w in _WORD.findall(str(text).lower())]
    if len(words) < _SHINGLE:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i:i + _SHINGLE]) for i in range(len(words) - _SHINGLE + 1)}


def _overlap(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


# A shingle match on a one- or two-shingle item is not evidence of duplication: any two short
# lines share a token or two by accident. Require this many shared shingles before the shingle
# rule may fire; normalized-line containment (the exact case) has no such floor.
_MIN_SHARED_SHINGLES = 3


# ---------------------------------------------------------------- the arbiter


class Arbiter:
    """Collect candidates from every zone, return the admitted set + a decision log.

    ``budget`` is the global pack budget; ``must_reserve`` is held back for filler before must
    items are counted (matching ``[pack] must_tokens``). Zone caps in ``zone_caps`` are
    proposals: they bound a zone's share but never refuse a must item."""

    def __init__(self, budget: int = 0, zone_caps: Optional[dict] = None, must_reserve: int = 0,
                 near_dup: float = 0.6, shingle_dup: float = 0.4, seat_policy: Optional[dict] = None):
        self.budget = budget
        # {"seat": pack seat, "max_skills": n, "skills": {label: {"seat", "rank", "order"}}}
        self.seat_policy = seat_policy
        self.zone_caps = dict(zone_caps or {})
        self.must_reserve = must_reserve
        self.near_dup = near_dup
        self.shingle_dup = shingle_dup

    def run(self, candidates: Iterable[Candidate]) -> Verdict:
        cands = [c for c in candidates if c is not None and c.item is not None]
        log: dict = {}
        survivors: list = []

        # 1. trust gate; 1b. index noise
        for c in cands:
            it = c.item
            key = getattr(it, "id", "")
            if c.trust in REFUSED_TRUST:
                log[(getattr(it, "zone", ""), key)] = Decision(it.zone, key, False, f"trust:{c.trust}",
                                                               estimate(it.text))
                continue
            if c.index_line and self._is_index_noise(c):
                log[(it.zone, key)] = Decision(it.zone, key, False, "index-noise", estimate(it.text))
                continue
            survivors.append(c)

        # 1c. seat gate (worker packs with enforce_seats only)
        seats: dict = {}
        if self.seat_policy:
            survivors, seats = self._seat_gate(survivors, log)

        # 2. must: always admitted
        admitted: list = [c for c in survivors if getattr(c.item, "must", False)]
        filler = [c for c in survivors if not getattr(c.item, "must", False)]

        # 3. near-duplicate suppression, must first so a must fact is never shadowed
        kept: list = []
        displaced: list = []
        for c in admitted + filler:
            winner = self._dup_of(c, kept, displaced)
            if winner is not None:
                log[(c.item.zone, c.item.id)] = Decision(c.item.zone, c.item.id, False,
                                                         f"duplicate-of:{winner.item.id}",
                                                         estimate(c.item.text))
                continue
            kept.append(c)
        for c, why in displaced:
            log[(c.item.zone, c.item.id)] = Decision(c.item.zone, c.item.id, False, why,
                                                     estimate(c.item.text))

        # 6. budget: every must item first (it always survives; an overrun is flagged), then
        # filler by score density. Zone caps are proposals applied to filler only.
        by_density = sorted([c for c in kept if not getattr(c.item, "must", False)],
                            key=lambda c: (-self._density(c.item),
                                           -float(getattr(c.item, "score", 0.0) or 0.0),
                                           str(getattr(c.item, "id", ""))))
        ordered = [c for c in kept if getattr(c.item, "must", False)] + by_density
        # `must_reserve` is room held back from filler for must items (`[pack] must_tokens`). Like
        # `_fill`, it bounds filler spend; must items themselves are never refused.
        filler_spent = 0
        filler_room = max(0, self.budget - self.must_reserve) if self.budget else 0

        used, per_zone, final = 0, {}, []
        for c in ordered:
            it = c.item
            n = estimate(it.text)
            must = getattr(it, "must", False)
            cap = self.zone_caps.get(it.zone)
            zone_used = per_zone.get(it.zone, 0)
            if must:
                used += n
                per_zone[it.zone] = zone_used + n
                final.append(c)
                # Flag, never drop: the set is over its zone cap and/or the global budget.
                over = ((cap is not None and zone_used + n > cap)
                        or (self.budget and used > self.budget))
                log[(it.zone, it.id)] = Decision(it.zone, it.id, True,
                                                 "must-over-budget" if over else "admitted", n)
                continue
            if self.budget and (used + n > self.budget or filler_spent + n > filler_room):
                log[(it.zone, it.id)] = Decision(it.zone, it.id, False, "budget", n)
                continue
            if cap is not None and zone_used + n > cap:
                log[(it.zone, it.id)] = Decision(it.zone, it.id, False, "zone-cap", n)
                continue
            final.append(c)
            used += n
            filler_spent += n
            per_zone[it.zone] = zone_used + n
            log[(it.zone, it.id)] = Decision(it.zone, it.id, True, "admitted", n)

        order = {id(c): n for n, c in enumerate(cands)}
        zpos = {z: n for n, z in enumerate(ZONE_ORDER)}
        final.sort(key=lambda c: (zpos.get(c.item.zone, len(zpos)), order[id(c)]))
        # the log is ordered like the render: stable zone order, then proposal order
        by_key = {(d.zone, d.key): d for d in log.values()}
        seq = [(getattr(c.item, "zone", ""), getattr(c.item, "id", "")) for c in cands]
        rows = []
        for k in seq:
            d = by_key.pop(k, None)
            if d is not None:
                rows.append(d)
        rows.extend(by_key[k] for k in sorted(by_key))
        return Verdict(admitted=[(c, log[(c.item.zone, c.item.id)].reason) for c in final], log=rows,
                       seats=seats)

    def _seat_gate(self, survivors: list, log: dict) -> tuple:
        pol = self.seat_policy or {}
        table = pol.get("skills") or {}
        pack_seat = pol.get("seat") or "worker"
        cap = int(pol.get("max_skills", 1))
        refused: dict = {}
        if pack_seat == "worker":
            for label, meta in table.items():
                if meta.get("seat") in ("manager", "invalid"):
                    refused[label] = f"seat:{meta.get('seat')}"
        eligible = sorted((k for k in table if k not in refused),
                          key=lambda k: (-float(table[k].get("rank") or 0.0), int(table[k].get("order") or 0), k))
        kept = eligible[:cap] if cap >= 0 else eligible
        for label in eligible[len(kept):]:
            refused[label] = "seat:skill-cap"
        out = []
        for c in survivors:
            why = refused.get(c.skill) if c.skill else None
            if why:
                log[(c.item.zone, c.item.id)] = Decision(c.item.zone, c.item.id, False, why,
                                                         estimate(c.item.text))
                continue
            out.append(c)
        return out, {"kept": kept,
                     "dropped": [{"skill": k, "seat": table[k].get("seat"), "reason": refused[k],
                                  **({"kept_instead": kept[0]} if refused[k] == "seat:skill-cap" and kept else {})}
                                 for k in table if k in refused]}

    def _is_index_noise(self, c: Candidate) -> bool:
        it = c.item
        if not c.index_line:
            return False
        src = str(c.origin or getattr(it, "source", "") or "")
        if src != "auto":
            return False
        key = str(getattr(it, "id", ""))
        mid = key[len("index:"):] if key.startswith("index:") else key
        return mid in INDEX_NOISE_IDS or any(mid.startswith(f"{k}-") for k in INDEX_NOISE_IDS)

    def _dup_of(self, c: Candidate, kept: list, displaced: list) -> Optional[Candidate]:
        """The kept candidate that already carries this fact, if any (deterministic).

        When ``c`` is the better copy the earlier one is displaced (recorded, never silently
        lost); when the kept one is better, ``c`` is the one dropped by the caller."""
        for other in list(kept):
            if not self._same_fact(c, other):
                continue
            # Rule b outranks rule c: two must items carrying the same fact both stay. Dropping
            # one would silently refuse a binding item, which this step must never do.
            if getattr(c.item, "must", False) and getattr(other.item, "must", False):
                continue
            if self._prefer(c, other) is other:
                return other
            kept.remove(other)
            displaced.append((other, f"duplicate-of:{c.item.id}"))
        return None

    def _same_fact(self, a: Candidate, b: Candidate) -> bool:
        """Normalized-line containment or word-shingle overlap on two candidates' text.

        Line containment is exact (after case/space folding) and always allowed. The shingle arm
        fires only when the two texts really share a run of wording: a short index line such as
        ``- note-1: Note 1 [lessons]`` is one shingle, and overlapping one token with another
        short line is not evidence they carry the same fact. ``_MIN_SHARED_SHINGLES`` is the floor:
        below it, two texts are compared by line containment only."""
        la, lb = set(_norm_lines(a.item.text)), set(_norm_lines(b.item.text))
        if la and lb and (la <= lb or lb <= la):
            return True
        sa, sb = _shingles(a.item.text), _shingles(b.item.text)
        # Texts too short to shingle are compared by line containment only: one shared token
        # between two short lines is a coincidence, not the same fact reworded.
        if len(sa) < _MIN_SHARED_SHINGLES or len(sb) < _MIN_SHARED_SHINGLES:
            return False
        return len(sa & sb) >= _MIN_SHARED_SHINGLES and _overlap(sa, sb) >= self.shingle_dup

    @staticmethod
    def _density(item) -> float:
        """Score per token: what a filler pays for what it buys (rule 6)."""
        return float(getattr(item, "score", 0.0) or 0.0) / max(1, estimate(getattr(item, "text", "")))

    @staticmethod
    def _prefer(a: Candidate, b: Candidate) -> Candidate:
        """Must first, then higher trust, then higher score, then longer (more specific), then
        stable key order."""
        def trust_rank(c):
            return 0 if c.trust in (None, "promoted") else 2
        ka = (0 if getattr(a.item, "must", False) else 1, trust_rank(a),
              -float(getattr(a.item, "score", 0.0) or 0.0),
              -len(str(a.item.text)), str(getattr(a.item, "id", "")))
        kb = (0 if getattr(b.item, "must", False) else 1, trust_rank(b),
              -float(getattr(b.item, "score", 0.0) or 0.0),
              -len(str(b.item.text)), str(getattr(b.item, "id", "")))
        return a if ka <= kb else b


def arbitrate(candidates, budget: int = 0, zone_caps: Optional[dict] = None,
              must_reserve: int = 0) -> Verdict:
    """Module-level convenience: one arbiter, one pass."""
    return Arbiter(budget=budget, zone_caps=zone_caps, must_reserve=must_reserve).run(candidates)


def _carried(text: str, brief_norm: str) -> bool:
    """Is this (already normalized) fragment carried by the brief, verbatim modulo case/space?"""
    key = " ".join(str(text).lower().split())
    return bool(key) and key in brief_norm


def reminder_delta(entries: list, brief: str) -> str:
    """The reminder as a delta against the brief, not a repeat of it.

    ``entries`` are ``(title, body)`` pairs for the admitted decisions/procedures. The brief is
    the system prompt and stays in context for the whole task, so re-stating a body it already
    carries verbatim is pure duplication; the reminder keeps the *pointer* (the binding subject)
    and adds the body only when the brief does not carry it (e.g. a decision the brief degraded
    or a procedure that only made the index). Truly identical reminder lines collapse to one.
    """
    brief_norm = "\n".join(_norm_lines(brief))
    out, seen = [], set()
    for title, body in entries:
        line = f"- {title}" + (f": {body}" if body and not _carried(body, brief_norm) else "")
        key = " ".join(line.lower().split())
        if key in seen:
            continue
        seen.add(key)
        out.append(line)
    return "\n".join(out)


_CHANGED_LINE = re.compile(r"^- (?:files changed[^:]*|changed)[:(]", re.I)


def _changed_paths(line: str):
    """The path set a "changed files" line enumerates, or None when the line is not one.

    Three components phrase the same list differently -- ``- files changed so far: a, b``,
    ``- files changed vs base (2): a, b``, ``- changed files: a, b`` -- so the payload is split on
    every ``: `` and ``(`` header and comma-separated on each group; the union is the file set.
    Returns a sorted tuple (so two renderings of the same set compare equal) or None."""
    s = line.strip()
    if not _CHANGED_LINE.match(s):
        return None
    body = re.sub(r"^- [^:(]+(?:\([^)]*\))?\s*[: ]*", "", s)
    found = set()
    for part in re.split(r"\s*[;|]\s*", body):
        for item in part.split(","):
            p = item.strip().strip("`")
            if p and not p.lower().startswith(("(", "none")):
                found.add(p)
    return tuple(sorted(found)) or None


def _value_of(norm: str):
    """The payload of a ``label: value`` line, when it is long enough to be a fact of its own."""
    if ": " not in norm:
        return None
    value = norm.split(": ", 1)[1].strip()
    return value if len(value) >= 20 and len(value.split()) >= 4 else None


def _blank(line: str) -> bool:
    return not str(line).strip()


def join_blocks(parts: list) -> tuple:
    """Join ordered context components, dropping a line an earlier component already carries.

    ``parts`` is ``[(component name, text)]`` in render order. A *later* component's line is a
    restatement when

    * it normalizes equal to a line already kept (case/space folded; ``_norm_lines`` discipline), or
    * it enumerates the same changed-file set as a line already kept (three components phrase
      "files changed" differently but list identical paths), or
    * its whole payload (the text after ``label: ``) is already contained in a kept line -- the
      "current step: X" vs "next step when it stopped: X" shape, where the label differs but the
      fact is one; or, conversely, a kept line's payload is contained in this one, in which case
      this more specific line displaces the earlier one (the arbiter's "more specific wins").

    Only lines from *different* components are compared: repetition *inside* one component is that
    component's own shape (a diff legitimately shows the same ``+`` line twice), and removing it
    would corrupt output the caller owns. When a line is dropped, the blank line that separated
    its paragraph goes with it; every other byte is preserved. With nothing dropped the text is the
    plain ``"\\n\\n".join`` of the non-empty parts, byte for byte.

    Returns ``(text, dropped)``; ``dropped`` rows are ``{component, line, as}``.
    """
    kept: list = []          # [(part index, line index, line)], all from earlier components
    dropped: list = []
    listed = None            # changed-file set attributed to the FIRST component that listed one
    lists_by = None          # the part index that listed it
    kept_idx: set = set()    # (part index, line index) still alive
    for pi, (name, chunk) in enumerate(parts):
        if not chunk:
            continue
        lines = str(chunk).splitlines()
        kept_idx |= {(pi, li) for li, _ in enumerate(lines)}
        # A component's first non-blank line is its structural label (a section header, a
        # ``from: subtask b`` line): it identifies the block and is never a duplicate of another
        # component's label, even when two components share the same heading text.
        label_li = next((li for li, ln in enumerate(lines) if ln.strip()), None)
        for li, line in enumerate(lines):
            if li == label_li:
                # keep the label as context so a later component's body can still be compared
                # against earlier content, but never drop it
                if line.strip():
                    kept.append((pi, li, line))
                continue
            norm = " ".join(line.lower().split())
            paths = _changed_paths(line)
            # Only *earlier components* may shadow a line; repetition inside one component is
            # that component's own shape (a diff shows the same ``+`` line twice).
            others = [(opi, oli, k) for opi, oli, k in kept if opi != pi]
            if paths is not None and listed is not None and paths == listed and pi != lists_by:
                dropped.append({"component": name, "line": line[:80], "as": "changed-files"})
                kept_idx.discard((pi, li))
                continue
            if norm and any(norm == " ".join(k.lower().split()) for _, _, k in others):
                dropped.append({"component": name, "line": line[:80], "as": "line"})
                kept_idx.discard((pi, li))
                continue
            value = _value_of(norm)
            if value is not None and any(value in " ".join(k.lower().split())
                                         for _, _, k in others):
                dropped.append({"component": name, "line": line[:80], "as": "restated"})
                kept_idx.discard((pi, li))
                continue
            # this line may say everything an earlier component's line said, plus more: it
            # displaces it (the arbiter's "more specific wins"), again across components only
            if norm:
                superseded = [i for i, (opi, _, k) in enumerate(kept)
                              if opi != pi and (_value_of(" ".join(k.lower().split())) or "\0") in norm]
                for i in reversed(superseded):
                    opi, oli, ok = kept[i]
                    dropped.append({"component": parts[opi][0], "line": ok[:80], "as": "restated"})
                    kept_idx.discard((opi, oli))
                    kept.pop(i)
            if norm:
                kept.append((pi, li, line))
            if paths is not None and listed is None:
                listed, lists_by = paths, pi
    # With nothing dropped the output is the plain join of the non-empty parts, byte for byte.
    joined = "\n\n".join(p for _, p in parts if p)
    if not dropped:
        return joined, dropped
    # Otherwise assemble in order, trimming blank runs at each component's edge (the "\n\n"
    # between components is the separator) so a removed line never leaves a doubled blank.
    blocks = []
    for pi, (name, chunk) in enumerate(parts):
        if not chunk:
            continue
        lines = str(chunk).splitlines()
        out: list = []
        pending_blank = False
        for li, line in enumerate(lines):
            if (pi, li) not in kept_idx:
                # A dropped content line ends its paragraph: a blank that separated it must not
                # leak into the next surviving line as a doubled blank.
                if not _blank(line) and pending_blank:
                    pending_blank = False
                continue
            if _blank(line):
                pending_blank = True
                continue
            if out and pending_blank:
                out.append("")
            pending_blank = False
            out.append(line)
        while out and not out[-1].strip():
            out.pop()
        blocks.append("\n".join(out))
    return "\n\n".join(b for b in blocks if b.strip()), dropped


__all__ = ["Arbiter", "Candidate", "Decision", "Verdict", "arbitrate", "reminder_delta",
           "join_blocks", "REFUSED_TRUST", "INDEX_NOISE_IDS", "ZONE_ORDER"]
