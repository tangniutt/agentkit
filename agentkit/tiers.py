# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
"""Upgrade queue item 1: deterministic five-tier routing of a task brief.

Tiers (cheapest first): ``direct`` (just do it), ``investigate`` (find the cause first),
``clarify`` (ask the owner before any work), ``plan`` (split into slices), ``design`` (decide an
approach before any plan). The router is a pure function of the brief text: no model call, no
network, no randomness, so the same brief always gets the same tier and ``rule``.

Rules, applied in this order; the first match wins (``RULES_VERSION`` bumps on any change):

  R1 clarify      empty brief, fewer than 4 words, or a vagueness marker ("something like",
                  "not sure", "maybe", "TBD", "或者", "看看", ...) with no concrete anchor
  R2 design       a design marker ("design", "architecture", "redesign", "trade-off",
                  "设计", "架构", "方案", ...)
  R3 plan         a plan marker ("migrate", "roll out", "phases", "end-to-end", "分片", ...),
                  3+ list items, 4+ distinct path anchors, or a brief longer than 1200 chars
  R4 investigate  an investigation marker ("why", "flaky", "root cause", "intermittent",
                  "reproduce", "排查", "为什么", ...)
  R5 direct       a concrete anchor (a file path or a code identifier) and nothing above
  R6 investigate  fallback: actionable but no anchor, so the code must be found first

A concrete anchor is a repo-style path (``src/app.py``, ``docs/x.md``) or a code identifier
(``snake_case``, ``CamelCase``, ``name()``, a backticked token). Markers are matched as whole
words for ASCII and as substrings for CJK.

Off by default: ``[routing] enabled = false``. With it off nothing is computed on
``task create`` and every record/output is byte-identical to before. ``agentkit route`` is a
read-only preview and works either way. Records only: a tier never changes dispatch, model,
budget or acceptance. The decision is local telemetry (task record + event log), never sent
anywhere. The route step makes no model call, so it records ``model_call: false`` and no token
count; task tokens are reported only when measured, never as an estimated 0.
"""

from __future__ import annotations

import re

TIERS = ("direct", "investigate", "clarify", "plan", "design")
RULES_VERSION = 1

_CLARIFY = ("something like", "not sure", "maybe", "somehow", "whatever", "tbd", "some kind of",
            "or something", "any ideas", "what do you think", "或者", "看看", "大概", "随便", "不确定",
            "之类")
_DESIGN = ("design", "architecture", "architect", "redesign", "rearchitect", "trade-off",
           "tradeoff", "trade-offs", "approach options", "设计", "架构", "方案", "选型")
_PLAN = ("migrate", "migration", "roll out", "rollout", "phases", "phased", "end-to-end",
         "across the codebase", "step by step", "multi-step", "分片", "迁移", "分阶段", "多步")
_INVESTIGATE = ("why", "investigate", "flaky", "root cause", "intermittent", "intermittently",
                "reproduce", "diagnose", "figure out", "sometimes fails", "排查", "为什么", "定位",
                "偶发", "复现")

_PATH = re.compile(r"(?<![\w/.-])(?:[\w.-]+/)*[\w.-]+\.[A-Za-z]{1,6}\b|(?<![\w/.-])(?:[\w.-]+/){1,}[\w.-]+")
_IDENT = re.compile(r"`[^`\s]+`|\b[a-z]+_[a-z0-9_]+\b|\b[A-Z][a-z0-9]+[A-Z]\w*\b|\b\w+\(\)")
_ITEM = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+\S", re.M)
_CJK = re.compile(r"[\u3400-\u9fff]")
_URL = re.compile(r"https?://\S+")


def _has(text: str, markers) -> str:
    """The first marker present in ``text`` (lowercased): whole words for ASCII, substring for CJK."""
    for m in markers:
        if _CJK.search(m):
            if m in text:
                return m
        elif re.search(r"(?<![\w-])" + re.escape(m) + r"(?![\w-])", text):
            return m
    return ""


def signals(brief: str) -> dict:
    text = str(brief or "").strip()
    low = text.lower()
    bare = _URL.sub(" ", text)
    paths = sorted({p for p in _PATH.findall(bare)
                    if not re.fullmatch(r"[\d.]+|(?:[a-z]\.)+[a-z]?|and/or", p.lower())})
    idents = sorted(set(_IDENT.findall(bare)))
    words = len(re.findall(r"\w+", text)) + len(_CJK.findall(text)) // 2
    return {"chars": len(text), "words": words, "paths": len(paths), "identifiers": len(idents),
            "items": len(_ITEM.findall(text)),
            "anchor": bool(paths or idents),
            "clarify": _has(low, _CLARIFY), "design": _has(low, _DESIGN),
            "plan": _has(low, _PLAN), "investigate": _has(low, _INVESTIGATE)}


def route(brief: str) -> dict:
    """Classify one brief. Pure and deterministic; returns tier, rule, reason and signals."""
    s = signals(brief)

    def out(tier, rule, reason):
        return {"tier": tier, "rule": rule, "reason": reason, "rules_version": RULES_VERSION,
                "signals": s}

    if s["chars"] == 0 or s["words"] < 4:
        return out("clarify", "R1", "brief too short to act on")
    if s["clarify"] and not s["anchor"]:
        return out("clarify", "R1", f"vague ({s['clarify']!r}) and no concrete anchor")
    if s["design"]:
        return out("design", "R2", f"design marker {s['design']!r}")
    if s["plan"]:
        return out("plan", "R3", f"plan marker {s['plan']!r}")
    if s["items"] >= 3:
        return out("plan", "R3", f"{s['items']} list items")
    if s["paths"] >= 4:
        return out("plan", "R3", f"{s['paths']} path anchors")
    if s["chars"] > 1200:
        return out("plan", "R3", f"long brief ({s['chars']} chars)")
    if s["investigate"]:
        return out("investigate", "R4", f"investigation marker {s['investigate']!r}")
    if s["anchor"]:
        return out("direct", "R5", "concrete anchor, no escalation marker")
    return out("investigate", "R6", "actionable but no anchor: locate the code first")


def record(brief: str) -> dict:
    """The task-record form (local telemetry): no signals blob, no model call, no tokens."""
    r = route(brief)
    return {"tier": r["tier"], "rule": r["rule"], "reason": r["reason"],
            "rules_version": r["rules_version"], "model_call": False}


def routing_enabled(cfg: dict) -> bool:
    raw = (cfg or {}).get("routing")
    return isinstance(raw, dict) and raw.get("enabled") is True


def cmd_route(ctx, a):
    from .core import AKError, Result

    brief = " ".join(getattr(a, "brief", None) or []).strip()
    if not brief:
        raise AKError("route needs a brief", "pass the task brief text", "agentkit route 'fix typo in a.py'",
                      code="AK-USAGE")
    r = route(brief)
    r["recorded_on_create"] = routing_enabled(ctx.config)
    return Result(r)
